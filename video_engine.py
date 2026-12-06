import re
import json
import math
import asyncio
import subprocess
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont
import edge_tts

from expression_gen import generate_expression_image_sync
from motion_director import (
    plan_scene_directives_sync,
    sanitize_burmese_text,
    split_story_segments,
)

FONT_PATH = Path("fonts/NotoSansMyanmar-Regular.ttf")


def get_audio_duration(audio_mp3: Path) -> float:
    cmd = [
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration",
        "-of", "json",
        str(audio_mp3),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
    if res.returncode == 0:
        data = json.loads(res.stdout or "{}")
        dur = float(data.get("format", {}).get("duration") or 0.0)
        if dur > 0:
            return dur
    return 10.0


def _format_tts_rate(pct: int) -> str:
    clamped = max(-35, min(25, int(pct)))
    return f"{clamped:+d}%"


async def make_voice(
    text: str,
    out_mp3: Path,
    voice: str = "my-MM-NilarNeural",
    eerie: bool = False,
    target_min_sec: float = 20.0,
) -> float:
    out_mp3.parent.mkdir(parents=True, exist_ok=True)
    spoken = sanitize_burmese_text(text)
    if not spoken:
        return 0.0

    base_pct = -4 if eerie else 2
    pitch = "-1Hz" if eerie else "+2Hz"
    rate = _format_tts_rate(base_pct)

    await asyncio.wait_for(
        edge_tts.Communicate(
            text=spoken,
            voice=voice,
            rate=rate,
            pitch=pitch,
        ).save(str(out_mp3)),
        timeout=45,
    )

    cur_dur = await asyncio.to_thread(get_audio_duration, out_mp3)
    if target_min_sec > 0 and 0.5 < cur_dur < target_min_sec:
        ratio = cur_dur / target_min_sec
        adj_pct = max(-30, int(round((ratio - 1.0) * 100)))
        if adj_pct < base_pct:
            adj_rate = _format_tts_rate(adj_pct)
            print(f"[TTS SYNC] cur={cur_dur:.2f}s target={target_min_sec:.2f}s rate={adj_rate}", flush=True)
            await asyncio.wait_for(
                edge_tts.Communicate(
                    text=spoken,
                    voice=voice,
                    rate=adj_rate,
                    pitch=pitch,
                ).save(str(out_mp3)),
                timeout=45,
            )
            cur_dur = await asyncio.to_thread(get_audio_duration, out_mp3)

    return cur_dur


def _fallback_solid_image(out_png: Path, eerie: bool = False) -> None:
    out_png.parent.mkdir(parents=True, exist_ok=True)
    bg_hex = "#160A18" if eerie else "#14365D"
    cmd = [
        "ffmpeg", "-y",
        "-f", "lavfi",
        "-i", f"color=c={bg_hex}:s=720x1280:d=1",
        "-frames:v", "1",
        str(out_png),
    ]
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _fit_aspect_9_16(rgb: Image.Image, target_w: int = 720, target_h: int = 1280, bg_color=(18, 28, 46)) -> Image.Image:
    w, h = rgb.size
    scale = min(target_w / max(1, w), target_h / max(1, h))
    nw = max(1, int(round(w * scale)))
    nh = max(1, int(round(h * scale)))
    resized = rgb.resize((nw, nh), Image.Resampling.BILINEAR)
    canvas = Image.new("RGB", (target_w, target_h), bg_color)
    canvas.paste(resized, ((target_w - nw) // 2, (target_h - nh) // 2))
    return canvas


def _normalize_bg_to_720x1280(src_path: Path, out_png: Path, eerie: bool = False) -> None:
    out_png.parent.mkdir(parents=True, exist_ok=True)
    with Image.open(src_path) as im:
        rgb = im.convert("RGB")
        bg_col = (18, 10, 28) if eerie else (20, 54, 93)
        fitted = _fit_aspect_9_16(rgb, 720, 1280, bg_color=bg_col)
        if eerie:
            dark_overlay = Image.new("RGB", fitted.size, (18, 10, 28))
            fitted = Image.blend(fitted, dark_overlay, alpha=0.22)
        fitted.save(out_png, format="PNG")


def _make_2d_character_animation_clip(
    bg_png: Path,
    char_pngs: list[Path],
    out_clip: Path,
    seg_dur: float,
    scene_idx: int,
    motion_style: str = "cheerful_bounce",
    overlay_badge_png: Path | None = None,
) -> None:
    dur = max(5.0, round(seg_dur, 2))
    fps = 10
    total_frames = max(10, int(round(dur * fps)))

    with Image.open(bg_png) as bg_im:
        bg_base = _fit_aspect_9_16(bg_im.convert("RGB"), 720, 1280)

    chars: list[Image.Image] = []
    for cp in char_pngs[:3]:
        if cp.exists():
            chars.append(Image.open(cp).convert("RGBA"))

    badge_im: Image.Image | None = None
    if overlay_badge_png and overlay_badge_png.exists():
        badge_im = Image.open(overlay_badge_png).convert("RGBA")

    num_c = len(chars)
    if num_c == 1:
        base_xs = [360]
    elif num_c == 2:
        base_xs = [205, 515]
    else:
        base_xs = [160, 360, 560]

    base_y = 650

    raw_rgb_path = out_clip.parent / f"_anim_raw_{scene_idx}.rgb"
    try:
        with open(raw_rgb_path, "wb") as raw_f:
            for f_i in range(total_frames):
                t = f_i / float(fps)
                frame = bg_base.copy()

                if badge_im is not None:
                    bx = (720 - badge_im.width) // 2
                    by = 120 + int(round(8 * math.sin(t * 1.4 + scene_idx)))
                    frame.paste(badge_im, (bx, by), badge_im)

                for c_idx, ch in enumerate(chars):
                    phase = t * (4.0 + c_idx * 0.65) + (c_idx * 1.5) + (scene_idx * 0.8)

                    if motion_style == "clash_shake":
                        side = -1.0 if c_idx == 0 else (1.0 if c_idx == 1 else 0.0)
                        hop_y = -abs(math.sin(phase * 1.4)) * 28.0
                        sway_x = side * (22.0 + 18.0 * math.sin(phase * 1.8))
                        tilt_deg = side * (12.0 * math.sin(phase * 1.6))
                        scale_mul = 1.0 + 0.06 * abs(math.sin(phase * 1.3))
                    elif motion_style == "sad_sway":
                        hop_y = 10.0 + abs(math.sin(phase * 0.6)) * 10.0
                        sway_x = math.sin(phase * 0.5) * 9.0
                        tilt_deg = (-8.0 if c_idx == 0 else 8.0) + math.sin(phase * 0.6) * 4.0
                        scale_mul = 0.97 + 0.02 * math.cos(phase * 0.6)
                    elif motion_style == "reconcile_hop":
                        to_center = (360.0 - base_xs[c_idx]) * 0.25
                        hop_y = -abs(math.sin(phase * 0.9)) * 18.0
                        sway_x = to_center + math.sin(phase * 0.7) * 10.0
                        tilt_deg = math.sin(phase * 0.8) * 6.0
                        scale_mul = 1.0 + 0.035 * math.sin(phase * 0.9)
                    else:
                        hop_y = -abs(math.sin(phase)) * 22.0
                        sway_x = math.sin(phase * 0.7) * 14.0
                        tilt_deg = math.sin(phase * 0.85) * 7.5
                        scale_mul = 1.0 + 0.03 * math.sin(phase)

                    cw, ch_h = ch.size
                    nw = max(24, int(round(cw * scale_mul)))
                    nh = max(24, int(round(ch_h * scale_mul)))
                    ch_scaled = ch.resize((nw, nh), Image.Resampling.BILINEAR)
                    ch_rot = ch_scaled.rotate(tilt_deg, resample=Image.Resampling.BILINEAR, expand=True)

                    cx = int(round(base_xs[c_idx] + sway_x - (ch_rot.width / 2.0)))
                    cy = int(round(base_y + hop_y - (ch_rot.height / 2.0)))
                    frame.paste(ch_rot, (cx, cy), ch_rot)

                raw_f.write(frame.tobytes())

        cmd = [
            "ffmpeg", "-y",
            "-threads", "1",
            "-f", "rawvideo",
            "-pix_fmt", "rgb24",
            "-s", "720x1280",
            "-r", str(fps),
            "-i", str(raw_rgb_path),
            "-an",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "30",
            "-pix_fmt", "yuv420p",
            "-threads", "1",
            str(out_clip),
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        if res.returncode != 0:
            print(f"[2D ANIM STDERR] scene={scene_idx}: {res.stderr[-400:]}", flush=True)
            raise RuntimeError(f"2d animation clip failed ({res.returncode}): {res.stderr[-200:]}")
    finally:
        for im in chars:
            try:
                im.close()
            except Exception:
                pass
        if badge_im is not None:
            try:
                badge_im.close()
            except Exception:
                pass
        raw_rgb_path.unlink(missing_ok=True)


def _wrap_pil_lines(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.FreeTypeFont,
    max_width: int,
    max_lines: int = 3,
) -> list[str]:
    clean = sanitize_burmese_text(text)
    if not clean:
        return []
    words = clean.split(" ")
    lines: list[str] = []
    current = ""

    for w in words:
        trial = f"{current} {w}".strip() if current else w
        bbox = draw.textbbox((0, 0), trial, font=font)
        if (bbox[2] - bbox[0]) <= max_width or not current:
            current = trial
        else:
            lines.append(current)
            current = w
            if len(lines) >= max_lines:
                break

    if current and len(lines) < max_lines:
        lines.append(current)
    return lines


def split_subtitle_chunks(text: str, chunks: int = 3) -> list[str]:
    clean = sanitize_burmese_text(text)
    parts = [p.strip() for p in re.split(r"(?<=[။\.\!\?])\s*", clean) if p.strip()]
    if not parts:
        return [clean]
    if len(parts) <= chunks:
        return parts
    grouped: list[str] = []
    step = max(1, (len(parts) + chunks - 1) // chunks)
    for i in range(0, len(parts), step):
        merged = " ".join(parts[i:i + step]).strip()
        if merged:
            grouped.append(merged)
    return grouped[:chunks]


def _make_subtitle_card_png(chunk_text: str, font_path: Path, out_card_png: Path) -> None:
    card_w, card_h = 640, 220
    img = Image.new("RGBA", (card_w, card_h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    font = ImageFont.truetype(str(font_path), size=30)

    lines = _wrap_pil_lines(draw, chunk_text, font=font, max_width=580, max_lines=3)
    line_h = 44
    total_h = len(lines) * line_h
    pad_x, pad_y = 24, 18

    box_w = min(
        card_w - 20,
        max(
            [draw.textbbox((0, 0), ln, font=font)[2] - draw.textbbox((0, 0), ln, font=font)[0] for ln in lines]
            or [200]
        )
        + pad_x * 2,
    )
    box_h = total_h + pad_y * 2
    x0 = (card_w - box_w) // 2
    y0 = max(10, (card_h - box_h) // 2)

    draw.rounded_rectangle(
        [x0, y0, x0 + box_w, y0 + box_h],
        radius=16,
        fill=(10, 15, 25, 205),
    )

    y_cursor = y0 + pad_y
    for ln in lines:
        bbox = draw.textbbox((0, 0), ln, font=font)
        lw = bbox[2] - bbox[0]
        lx = (card_w - lw) // 2
        draw.text((lx, y_cursor), ln, font=font, fill=(255, 255, 255, 255))
        y_cursor += line_h

    img.save(out_card_png)


def _make_scene_card_badge(scene_img_path: Path, out_badge_png: Path) -> Path:
    with Image.open(scene_img_path) as im:
        rgb = im.convert("RGB")
        max_w, max_h = 340, 260
        w, h = rgb.size
        scale = min(max_w / max(1, w), max_h / max(1, h))
        nw = max(40, int(round(w * scale)))
        nh = max(40, int(round(h * scale)))
        resized = rgb.resize((nw, nh), Image.Resampling.BILINEAR)
        card = Image.new("RGBA", (nw + 16, nh + 16), (255, 255, 255, 235))
        card.paste(resized.convert("RGBA"), (8, 8))
        card.save(out_badge_png, format="PNG")
    return out_badge_png


def render_scene_aware_2d_mp4(
    bg_source: Path | None,
    char_sources: list[Path],
    scene_overrides: dict[int, Path],
    audio_mp3: Path,
    out_mp4: Path,
    subtitle_text: str = "",
    topic: str = "",
    eerie: bool = False,
    min_video_duration: float = 20.0,
) -> None:
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    font_exists = FONT_PATH.exists()

    fallback_bg = out_mp4.parent / "bg_norm.png"
    if bg_source and bg_source.exists():
        _normalize_bg_to_720x1280(bg_source, fallback_bg, eerie=eerie)
    elif char_sources and char_sources[0].exists():
        _normalize_bg_to_720x1280(char_sources[0], fallback_bg, eerie=eerie)
    else:
        _fallback_solid_image(fallback_bg, eerie=eerie)
        _normalize_bg_to_720x1280(fallback_bg, fallback_bg, eerie=eerie)

    scene_count = 3
    audio_dur = get_audio_duration(audio_mp3)
    duration = max(min_video_duration, audio_dur)
    scene_segments = split_story_segments(subtitle_text or topic, parts_count=scene_count)
    directives = plan_scene_directives_sync(scene_segments)
    print(f"[SCENE PLAN] {directives}", flush=True)

    valid_char_sources = [c for c in char_sources[:3] if c.exists()]
    scene_char_frames: list[list[Path]] = []
    created_files: list[Path] = [fallback_bg]

    for s_idx in range(scene_count):
        expr = directives[s_idx]["expression"]
        seg_txt = scene_segments[s_idx]
        per_scene_chars: list[Path] = []
        for c_idx, c_src in enumerate(valid_char_sources):
            expr_img = generate_expression_image_sync(
                base_char_src=c_src,
                expression=expr,
                story_hint=seg_txt,
                job_dir=out_mp4.parent,
                slot_tag=f"s{s_idx}_c{c_idx}",
            )
            per_scene_chars.append(expr_img)
            created_files.append(expr_img)
        scene_char_frames.append(per_scene_chars)

    sub_chunks = split_subtitle_chunks(subtitle_text, chunks=3) if subtitle_text else ["", "", ""]

    weights = [max(4, len(re.sub(r"\s+", "", c))) + 3 for c in scene_segments]
    total_weight = float(sum(weights))
    seg_durations: list[float] = []
    for i in range(scene_count):
        seg_dur = max(6.0, duration * (weights[i] / total_weight))
        seg_durations.append(seg_dur)
    scale_factor = duration / max(0.1, sum(seg_durations))
    seg_durations = [max(6.0, round(d * scale_factor, 2)) for d in seg_durations]
    total_clip_dur = round(sum(seg_durations), 2)

    sub_weights = [max(4, len(re.sub(r"\s+", "", c))) + 3 for c in sub_chunks]
    sub_total = float(sum(sub_weights))
    windows: list[tuple[float, float]] = []
    sub_cursor = 0.0
    for i in range(3):
        sd = total_clip_dur * (sub_weights[i] / sub_total)
        st = round(sub_cursor, 2)
        sub_cursor += sd
        et = round(total_clip_dur if i == 2 else sub_cursor, 2)
        windows.append((st, et))

    clip_paths: list[Path] = []

    for i in range(scene_count):
        clip_path = out_mp4.parent / f"clip_{i}.mp4"
        created_files.append(clip_path)

        badge_path: Path | None = None
        s_img = scene_overrides.get(i)
        if s_img and s_img.exists():
            badge_path = out_mp4.parent / f"scene_badge_{i}.png"
            _make_scene_card_badge(s_img, badge_path)
            created_files.append(badge_path)

        _make_2d_character_animation_clip(
            bg_png=fallback_bg,
            char_pngs=scene_char_frames[i],
            out_clip=clip_path,
            seg_dur=seg_durations[i],
            scene_idx=i,
            motion_style=directives[i]["motion"],
            overlay_badge_png=badge_path,
        )
        clip_paths.append(clip_path)

    concat_list_path = out_mp4.parent / "clips.txt"
    merged_video_path = out_mp4.parent / "merged_raw.mp4"
    created_files.extend([concat_list_path, merged_video_path])
    concat_list_path.write_text(
        "\n".join(f"file '{p.resolve().as_posix()}'" for p in clip_paths),
        encoding="utf-8",
    )

    concat_cmd = [
        "ffmpeg", "-y",
        "-threads", "1",
        "-f", "concat", "-safe", "0", "-i", str(concat_list_path),
        "-c:v", "copy",
        str(merged_video_path),
    ]
    res_c = subprocess.run(concat_cmd, capture_output=True, text=True, timeout=90)
    if res_c.returncode != 0:
        raise RuntimeError(f"ffmpeg concat failed: {res_c.stderr[-200:]}")

    inputs: list[str] = [
        "-i", str(merged_video_path),
        "-i", str(audio_mp3),
    ]
    filter_lines: list[str] = []
    prev_label = "[0:v]"

    if subtitle_text and font_exists:
        for idx, chunk in enumerate(sub_chunks):
            card_path = out_mp4.parent / f"sub_card_{idx}.png"
            _make_subtitle_card_png(chunk, FONT_PATH, card_path)
            created_files.append(card_path)

            inputs.extend(["-loop", "1", "-r", "10", "-i", str(card_path)])
            card_in_idx = 2 + idx
            st, et = windows[idx]
            next_label = f"[subv{idx}]"
            filter_lines.append(
                f"{prev_label}[{card_in_idx}:v]overlay=x=(W-w)/2:y=H*0.74:"
                f"enable='between(t,{st},{et})'{next_label}"
            )
            prev_label = next_label

    pad_dur = max(0.0, round(total_clip_dur - audio_dur, 2))
    audio_filter = f"[1:a]apad=pad_dur={pad_dur}[aout]" if pad_dur > 0.1 else "[1:a]anull[aout]"

    if filter_lines:
        full_filter = ";".join(filter_lines + [audio_filter])
        cmd = [
            "ffmpeg", "-y",
            "-threads", "1",
            *inputs,
            "-filter_complex", full_filter,
            "-map", prev_label,
            "-map", "[aout]",
            "-t", f"{total_clip_dur:.2f}",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "30",
            "-threads", "1",
            "-c:a", "aac", "-b:a", "96k",
            str(out_mp4),
        ]
    else:
        cmd = [
            "ffmpeg", "-y",
            "-threads", "1",
            *inputs,
            "-filter_complex", audio_filter,
            "-map", "0:v",
            "-map", "[aout]",
            "-t", f"{total_clip_dur:.2f}",
            "-c:v", "copy",
            "-c:a", "aac", "-b:a", "96k",
            str(out_mp4),
        ]

    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        if res.returncode != 0:
            print("FFMPEG STDERR:", res.stderr[-600:], flush=True)
            raise RuntimeError(f"ffmpeg failed ({res.returncode}): {res.stderr[-200:]}")
    finally:
        for f in created_files:
            f.unlink(missing_ok=True)
