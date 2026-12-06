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


def prepare_character_rgba(src_path: Path, out_png: Path, max_w: int = 290, max_h: int = 360) -> Path:
    out_png.parent.mkdir(parents=True, exist_ok=True)
    with Image.open(src_path) as im:
        rgba = im.convert("RGBA")
        alpha = rgba.getchannel("A")
        extrema = alpha.getextrema()
        has_alpha = extrema[0] < 250

        if not has_alpha:
            rgb = rgba.convert("RGB")
            w0, h0 = rgb.size
            px = rgb.load()
            corners = [px[0, 0], px[w0 - 1, 0], px[0, h0 - 1], px[w0 - 1, h0 - 1]]
            bg_rgb = max(corners, key=lambda c: corners.count(c))
            stat = ImageStat.Stat(rgb)
            if sum(bg_rgb) > 650 or max(stat.stddev) < 48:
                bg_img = Image.new("RGB", rgb.size, bg_rgb)
                diff = ImageChops.difference(rgb, bg_img).convert("L")
                mask = diff.point(lambda p: 0 if p < 30 else (255 if p > 62 else int((p - 30) * 255 / 32)))
                seed_mask = mask.copy()
                for sx, sy in [(0, 0), (w0 - 1, 0), (0, h0 - 1), (w0 - 1, h0 - 1)]:
                    ImageDraw.floodfill(seed_mask, (sx, sy), 128, thresh=12)
                final_alpha = seed_mask.point(lambda p: 0 if p == 128 else 255)
                rgba.putalpha(final_alpha)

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
    out = base_rgba.copy()
    w, h = out.size

    if expression == "angry":
        tint = Image.new("RGBA", (w, h), (220, 45, 35, 42))
        out = Image.alpha_composite(out, tint)
    elif expression == "crying_sad":
        tint = Image.new("RGBA", (w, h), (55, 110, 195, 45))
        out = Image.alpha_composite(out, tint)
        tdraw = ImageDraw.Draw(out)
        tear_y = int(h * 0.42)
        for tx in (int(w * 0.36), int(w * 0.62)):
            tdraw.ellipse([tx - 5, tear_y, tx + 5, tear_y + 16], fill=(120, 205, 255, 220))
            tdraw.ellipse([tx - 4, tear_y + 18, tx + 4, tear_y + 28], fill=(120, 205, 255, 185))
    elif expression == "reconcile":
        tint = Image.new("RGBA", (w, h), (255, 195, 75, 35))
        out = Image.alpha_composite(out, tint)

    return out


def _call_external_expression_api(expression: str, story_hint: str, out_png: Path) -> bool:
    if not EXPR_GEN_API_URL:
        return False

    prompt = (
        f"2D cartoon character illustration, expression={expression}, "
        f"keep exact same character design and colors, clean white or transparent background, "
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
