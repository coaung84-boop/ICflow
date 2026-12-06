import os
import json
import uuid
from pathlib import Path
from urllib import request as urlrequest
from PIL import Image, ImageChops, ImageDraw, ImageStat

from asset_storage import (
    EXPR_CACHE_DIR,
    download_from_storage,
    file_sha256_prefix,
    upload_to_storage,
)
from motion_director import ALLOWED_EXPRESSIONS

EXPR_GEN_API_URL = os.getenv("EXPR_GEN_API_URL", "").strip()
EXPR_GEN_API_KEY = os.getenv("EXPR_GEN_API_KEY", "").strip() or os.getenv("POLLINATIONS_API_KEY", "").strip()


def _color_dist(c1: tuple[int, int, int], c2: tuple[int, int, int]) -> float:
    return ((c1[0] - c2[0]) ** 2 + (c1[1] - c2[1]) ** 2 + (c1[2] - c2[2]) ** 2) ** 0.5


def prepare_character_rgba(src_path: Path, out_png: Path, max_w: int = 290, max_h: int = 360) -> Path:
    out_png.parent.mkdir(parents=True, exist_ok=True)
    with Image.open(src_path) as im:
        rgba = im.convert("RGBA")
        alpha = rgba.getchannel("A")
        extrema = alpha.getextrema()
        has_alpha = extrema[0] < 245

        if not has_alpha:
            rgb = rgba.convert("RGB")
            w0, h0 = rgb.size
            px = rgb.load()

            # Sample border pixels to detect background color (white, black, or solid border)
            border_samples: list[tuple[int, int, int]] = []
            for x in range(0, w0, max(1, w0 // 24)):
                border_samples.append(px[x, 0])
                border_samples.append(px[x, h0 - 1])
            for y in range(0, h0, max(1, h0 // 24)):
                border_samples.append(px[0, y])
                border_samples.append(px[w0 - 1, y])

            bg_rgb = max(set(border_samples), key=border_samples.count) if border_samples else (255, 255, 255)
            stat = ImageStat.Stat(rgb)
            if max(stat.stddev) > 12:
                # Build alpha mask where pixels similar to border background become transparent
                mask_l = Image.new("L", (w0, h0), 255)
                m_px = mask_l.load()
                tol = 42.0
                for y in range(h0):
                    for x in range(w0):
                        dist = _color_dist(px[x, y], bg_rgb)
                        if dist < tol:
                            m_px[x, y] = 0
                        elif dist < tol + 28.0:
                            m_px[x, y] = int(((dist - tol) / 28.0) * 255)

                # Floodfill from borders on an inverted/bg mask so interior colors stay safe
                bg_seed_mask = Image.new("L", (w0, h0), 0)
                s_px = bg_seed_mask.load()
                for y in range(h0):
                    for x in range(w0):
                        if _color_dist(px[x, y], bg_rgb) < tol + 10.0:
                            s_px[x, y] = 255

                flood = bg_seed_mask.copy()
                for sx in (0, w0 - 1):
                    for sy in range(0, h0, max(1, h0 // 16)):
                        if flood.getpixel((sx, sy)) == 255:
                            ImageDraw.floodfill(flood, (sx, sy), 128, thresh=15)
                for sy in (0, h0 - 1):
                    for sx in range(0, w0, max(1, w0 // 16)):
                        if flood.getpixel((sx, sy)) == 255:
                            ImageDraw.floodfill(flood, (sx, sy), 128, thresh=15)

                f_px = flood.load()
                out_a = Image.new("L", (w0, h0), 255)
                oa_px = out_a.load()
                for y in range(h0):
                    for x in range(w0):
                        if f_px[x, y] == 128:
                            dist = _color_dist(px[x, y], bg_rgb)
                            if dist < tol:
                                oa_px[x, y] = 0
                            else:
                                oa_px[x, y] = min(255, max(0, int(((dist - tol) / 28.0) * 255)))
                        else:
                            oa_px[x, y] = max(out_a.getpixel((x, y)), mask_l.getpixel((x, y)))

                rgba.putalpha(out_a)

        bbox = rgba.getchannel("A").getbbox()
        if bbox:
            cropped = rgba.crop(bbox)
            if cropped.width >= 20 and cropped.height >= 20:
                rgba = cropped

        w, h = rgba.size
        scale = min(max_w / max(1, w), max_h / max(1, h))
        nw = max(32, int(round(w * scale)))
        nh = max(32, int(round(h * scale)))
        resized = rgba.resize((nw, nh), Image.Resampling.BILINEAR)
        resized.save(out_png, format="PNG")
    return out_png


def _apply_expression_visual_treatment(base_rgba: Image.Image, expression: str) -> Image.Image:
    """
    Applies expression styling strictly on non-transparent character pixels.
    """
    out = base_rgba.copy()
    w, h = out.size
    orig_alpha = out.getchannel("A")

    if expression == "angry":
        overlay = Image.new("RGBA", (w, h), (225, 40, 30, 65))
        overlay.putalpha(ImageChops.multiply(orig_alpha, Image.new("L", (w, h), 65)))
        out = Image.alpha_composite(out, overlay)
    elif expression == "crying_sad":
        overlay = Image.new("RGBA", (w, h), (60, 120, 210, 60))
        overlay.putalpha(ImageChops.multiply(orig_alpha, Image.new("L", (w, h), 60)))
        out = Image.alpha_composite(out, overlay)
        tdraw = ImageDraw.Draw(out)
        tear_y = int(h * 0.36)
        for tx in (int(w * 0.38), int(w * 0.62)):
            tdraw.ellipse([tx - 4, tear_y, tx + 4, tear_y + 14], fill=(135, 215, 255, 235))
            tdraw.ellipse([tx - 3, tear_y + 16, tx + 3, tear_y + 24], fill=(135, 215, 255, 195))
    elif expression == "reconcile":
        overlay = Image.new("RGBA", (w, h), (255, 200, 75, 50))
        overlay.putalpha(ImageChops.multiply(orig_alpha, Image.new("L", (w, h), 50)))
        out = Image.alpha_composite(out, overlay)

    out.putalpha(orig_alpha)
    return out


def _call_external_expression_api(expression: str, story_hint: str, out_png: Path) -> bool:
    if not EXPR_GEN_API_URL:
        return False

    prompt = (
        f"2D cartoon character illustration, expression={expression}, "
        f"keep exact same character design and colors, plain white background, "
        f"story context: {story_hint[:100]}"
    )
    payload = {
        "prompt": prompt,
        "expression": expression,
        "width": 512,
        "height": 512,
    }
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "ICflowBot/1.0",
    }
    if EXPR_GEN_API_KEY:
        headers["Authorization"] = f"Bearer {EXPR_GEN_API_KEY}"

    try:
        req = urlrequest.Request(
            EXPR_GEN_API_URL,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        with urlrequest.urlopen(req, timeout=30) as resp:
            ctype = (resp.headers.get("Content-Type") or "").lower()
            body = resp.read()

        if "image/" in ctype and len(body) > 500:
            tmp_raw = out_png.parent / f"_raw_expr_{uuid.uuid4().hex[:6]}.img"
            tmp_raw.write_bytes(body)
            prepare_character_rgba(tmp_raw, out_png, max_w=290, max_h=360)
            tmp_raw.unlink(missing_ok=True)
            return out_png.exists()

        parsed = json.loads(body.decode("utf-8"))
        img_url = str(parsed.get("image_url") or parsed.get("url") or "").strip()
        if img_url.startswith("http"):
            with urlrequest.urlopen(img_url, timeout=30) as img_resp:
                img_bytes = img_resp.read()
            tmp_raw = out_png.parent / f"_raw_expr_{uuid.uuid4().hex[:6]}.img"
            tmp_raw.write_bytes(img_bytes)
            prepare_character_rgba(tmp_raw, out_png, max_w=290, max_h=360)
            tmp_raw.unlink(missing_ok=True)
            return out_png.exists()
    except Exception as e:
        print(f"[EXPR API SKIP] expr={expression} err={type(e).__name__}: {e}", flush=True)
    return False


def generate_expression_image_sync(
    base_char_src: Path,
    expression: str,
    story_hint: str,
    job_dir: Path,
    slot_tag: str,
) -> Path:
    expr = expression if expression in ALLOWED_EXPRESSIONS else "happy"
    EXPR_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    job_dir.mkdir(parents=True, exist_ok=True)

    base_rgba_path = job_dir / f"base_{slot_tag}.png"
    prepare_character_rgba(base_char_src, base_rgba_path, max_w=290, max_h=360)

    char_hash = file_sha256_prefix(base_rgba_path)
    fname = f"expr_{char_hash}_{expr}.png"
    cache_file = EXPR_CACHE_DIR / fname
    remote_obj_path = f"expressions/{char_hash}/{fname}"
    out_file = job_dir / f"expr_{slot_tag}_{expr}.png"

    if not cache_file.exists():
        download_from_storage(remote_obj_path, cache_file)

    if not cache_file.exists():
        api_ok = _call_external_expression_api(expr, story_hint, cache_file)
        if not api_ok:
            with Image.open(base_rgba_path) as bim:
                styled = _apply_expression_visual_treatment(bim.convert("RGBA"), expr)
                styled.save(cache_file, format="PNG")
        upload_to_storage(remote_obj_path, cache_file, content_type="image/png")

    with Image.open(cache_file) as cim:
        cim.convert("RGBA").save(out_file, format="PNG")
    return out_file
