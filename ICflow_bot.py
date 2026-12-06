import os
import re
import json
import math
import uuid
import time
import asyncio
import subprocess
import threading
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from urllib import request as urlrequest
from urllib.error import URLError, HTTPError
from PIL import Image, ImageChops, ImageDraw, ImageFont, ImageStat
import edge_tts
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import Conflict
from telegram.ext import (
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from github_ops import (
    _deploy_watchdog_loop,
    getfile_command,
    handle_getfile_callback,
    handle_patch_callback,
    handle_patch_command,
    handle_py_file_upload,
    notify_render_deploy_if_pending,
)

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()

GROQ_API_KEY = os.getenv("GROQ_API_KEY", "").strip()
GROQ_BASE_URL = os.getenv("GROQ_BASE_URL", "https://api.groq.com/openai/v1/chat/completions").strip()
GROQ_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b").strip()

LLM_API_KEY = os.getenv("LLM_API_KEY", "").strip()
LLM_BASE_URL = os.getenv("LLM_BASE_URL", "https://openrouter.ai/api/v1/chat/completions").strip()
LLM_MODEL = os.getenv("LLM_MODEL", "openrouter/free").strip()

POLLINATIONS_API_KEY = os.getenv("POLLINATIONS_API_KEY", "").strip()
VIDEO_API_URL = os.getenv("VIDEO_API_URL", "").strip()
VIDEO_API_KEY = os.getenv("VIDEO_API_KEY", "").strip()
VIDEO_API_URLS = [u.strip() for u in os.getenv("VIDEO_API_URLS", "").split(",") if u.strip()]
VIDEO_API_KEYS = [k.strip() for k in os.getenv("VIDEO_API_KEYS", "").split(",") if k.strip()]

WORK_DIR = Path("tmp_shorts")
FONT_PATH = Path("fonts/NotoSansMyanmar-Regular.ttf")
PENDING_STORIES_FILE = Path("/tmp/icflow_pending_stories.json")
VIDEO_ROTATION_FILE = Path("/tmp/icflow_video_rotation.json")
REF_PHOTOS_DIR = Path("/tmp/icflow_ref_photos")
LAYERS_DIR = Path("/tmp/icflow_layers")

_PENDING_EDITS: dict[int, str] = {}
_PENDING_IMAGE_JOBS: dict[str, dict] = {}
_PHOTO_UPLOAD_MODE: dict[int, str] = {}  # "bg", "char", "scene1", "scene2", or "scene3"
_USER_LAYER_SETS: dict[int, dict] = {}  # user_id -> {"bg": str, "chars": list[str], "scenes": {int: str}}


class _HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"OK")

    def log_message(self, format, *args):
        return


def _start_health_server() -> None:
    port = int(os.environ.get("PORT", "10000"))
    server = ThreadingHTTPServer(("0.0.0.0", port), _HealthHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()


def sanitize_burmese_text(text: str) -> str:
    t = re.sub(r"\s+", " ", text or "").strip()
    t = t.replace("“", "").replace("”", "").replace('"', "")
    t = t.replace("ခင်ဗျာ", "နော်")
    t = re.sub(r"\s+([။၊,.!?])", r"\1", t)
    t = re.sub(r"([။!?])([^\s])", r"\1 \2", t)
    return t.strip()


def _is_eerie_topic(topic: str) -> bool:
    keywords = [
        "ခြောက်ခြား",
        "ကြောက်စရာ",
        "ည",
        "သရဲ",
        "တစ္ဆေ",
        "လျှို့ဝှက်",
        "ဆန်းကြယ်",
        "ထိတ်လန့်",
        "အမှောင်",
    ]
    return any(k in topic for k in keywords)


def build_fallback_script(topic: str) -> dict:
    clean = sanitize_burmese_text(topic) or "စကားထာတစ်ပုဒ်"
    if _is_eerie_topic(clean):
        narration = (
            f"{clean} ဆိုတဲ့ အချိန်ရောက်လာပြီဆိုရင် ပတ်ဝန်းကျင်က အသံတိတ်သွားသလို ခံစားရတယ်နော်။ "
            "မီးရောင်မှိန်မှိန်အောက်မှာ ထင်ထားတာထက် ပိုပြီး ထူးဆန်းတဲ့ အဖြစ်လေးတွေ ဖြစ်လာတတ်တယ်ရှင့်။ "
            "ဒီလိုအချိန်မျိုးမှာ သင်ရော ဘယ်လို ခံစားရလဲ၊ Comment မှာ ပြောပြပေးသွားပါဦးနော်။"
        )
    else:
        narration = (
            f"ဒီနေ့ {clean} ဆိုတဲ့အကြောင်းလေးကို ချစ်စရာကောင်းအောင် ပြောပြပေးမယ်နော်။ "
            "တကယ်တော့ ဒီအကြောင်းလေးက ကိုယ့်နေ့စဉ်ဘဝမှာ ထင်ထားတာထက် ပိုပြီး အဓိပ္ပာယ်ရှိတယ်ရှင့်။ "
            "သင်ရော ဘယ်လို ခံစားရလဲ၊ Comment မှာ ပြောပြပေးသွားပါဦးနော်။"
        )
    return {
        "title": f"{clean} | Short",
        "narration": sanitize_burmese_text(narration),
        "caption": f"{clean} — ဗီဒီယိုတိုလေး။ #Shorts #Myanmar",
    }


def _post_chat_completion(
    base_url: str,
    api_key: str,
    model_name: str,
    topic: str,
    extra_headers: dict[str, str] | None = None,
) -> dict | None:
    prompt = (
        "ပေးထားတဲ့ Topic ရဲ့ အဓိပ္ပာယ်နဲ့ mood (ဥပမာ - ခြောက်ခြားစရာ၊ ရင်ခုန်စရာ၊ ဟာသ၊ ဗဟုသုတ၊ "
        "စိတ်ခံစားချက်၊ နေ့စဉ်ဘဝ) ကို ကိုယ်တိုင် သဘာဝကျကျ ခွဲခြားပြီး "
        "အဲ့ဒီ topic ပုံစံနဲ့ အကိုက်ညီဆုံး မိန်းခလေးပြောဟန် short-form story script တစ်ခု ရေးပေးပါ။\n"
        "စည်းမျဉ်းများ:\n"
        "1) Topic နဲ့ တိုက်ရိုက်သက်ဆိုင်ပြီး စာကြောင်း ၃ ကြောင်းလုံး ဇာတ်လမ်းဆက်/အဓိပ္ပာယ် ရှေ့နောက်ညီပါစေ "
        "(အဓိပ္ပာယ်မပြည့်စုံတဲ့ စကားစုများ သို့မဟုတ် အဓိပ္ပာယ်လွဲ စကားလုံးများ မသုံးပါနှင့်)။\n"
        "2) Topic mood နဲ့ ကိုက်ညီတဲ့ လေသံကို သုံးပါ (ခြောက်ခြားစရာဆို ခပ်တိုးတိုး ရင်ခုန်ခြောက်ခြားဟန်၊ "
        "ပျော်စရာ/ဟာသဆို ပေါ့ပါးသွက်လက်ဟန်၊ အတွေး/ဘဝဆို နွေးထွေးထိမိဟန်)။\n"
        "3) မိန်းခလေး ပြောဟန်အတိုင်း 'နော်'၊ 'ရှင့်'၊ 'ပါတယ်' တို့ကို သဘာဝကျကျ သုံးပြီး 'ခင်ဗျာ' မသုံးပါနှင့်။\n"
        "4) စုစုပေါင်း ၃ ကြောင်းသာ ရေးပါ (တစ်ကြောင်းချင်းစီကို '။' ဖြင့် အဆုံးသတ်ပါ)။\n"
        "   - ပထမစာကြောင်း: ချက်ချင်း ဆွဲခေါ်နိုင်မယ့် အစချက် (Hook)\n"
        "   - ဒုတိယစာကြောင်း: Topic ရဲ့ အနှစ်သာရ / ဇာတ်လမ်းအလယ်ပိုင်း / အတွေးအခေါ်\n"
        "   - တတိယစာကြောင်း: Comment မှာ ပြောချင်စိတ်ဖြစ်စေမယ့် ထိမိတဲ့ အဆုံးသတ်\n"
        "5) JSON format ဖြင့်သာ ပြန်ပါ (keys: title, narration, caption)။\n"
        f"Topic: {topic}"
    )
    payload = {
        "model": model_name,
        "messages": [
            {
                "role": "system",
                "content": "You write warm, natural female-voiced Burmese short-video scripts with accurate meaning. Output ONLY valid JSON.",
            },
            {"role": "user", "content": prompt},
        ],
        "temperature": 0.55,
    }
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "User-Agent": "ICflowBot/1.0",
    }
    if extra_headers:
        headers.update(extra_headers)

    req = urlrequest.Request(
        base_url,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    with urlrequest.urlopen(req, timeout=25) as resp:
        raw = resp.read().decode("utf-8")
    parsed = json.loads(raw)
    content = parsed["choices"][0]["message"]["content"].strip()
    content = re.sub(r"^```(?:json)?\s*|\s*```$", "", content, flags=re.IGNORECASE).strip()
    data = json.loads(content)
    narration = sanitize_burmese_text(str(data.get("narration", "")))
    if not narration:
        return None
    return {
        "title": sanitize_burmese_text(str(data.get("title") or f"{topic} | Short")),
        "narration": narration,
        "caption": sanitize_burmese_text(str(data.get("caption") or f"{topic} — ဗီဒီယိုတိုလေး။ #Shorts")),
    }


def _call_external_llm_sync(topic: str) -> dict | None:
    if GROQ_API_KEY:
        groq_candidates: list[str] = []
        for m in [GROQ_MODEL, "qwen/qwen3.8-27b", "openai/gpt-oss-120b", "openai/gpt-oss-20b"]:
            if m and m not in groq_candidates:
                groq_candidates.append(m)

        for model_name in groq_candidates:
            try:
                result = _post_chat_completion(GROQ_BASE_URL, GROQ_API_KEY, model_name, topic)
                if result:
                    print(f"[LLM SUCCESS] provider=groq model={model_name}", flush=True)
                    return result
            except (HTTPError, URLError, TimeoutError, json.JSONDecodeError, KeyError, IndexError, ValueError) as e:
                print(f"[LLM TRY FAILED] provider=groq model={model_name} err={type(e).__name__}: {e}", flush=True)
            except Exception as e:
                print(f"[LLM TRY FAILED] provider=groq model={model_name} err={type(e).__name__}: {e}", flush=True)

    if LLM_API_KEY:
        or_candidates: list[str] = []
        for m in [LLM_MODEL, "openrouter/free"]:
            if m and m not in or_candidates:
                or_candidates.append(m)

        or_headers = {
            "HTTP-Referer": "https://icflow.onrender.com",
            "X-Title": "ICflow",
        }
        for model_name in or_candidates:
            try:
                result = _post_chat_completion(
                    LLM_BASE_URL,
                    LLM_API_KEY,
                    model_name,
                    topic,
                    extra_headers=or_headers,
                )
                if result:
                    print(f"[LLM SUCCESS] provider=openrouter model={model_name}", flush=True)
                    return result
            except (HTTPError, URLError, TimeoutError, json.JSONDecodeError, KeyError, IndexError, ValueError) as e:
                print(f"[LLM TRY FAILED] provider=openrouter model={model_name} err={type(e).__name__}: {e}", flush=True)
            except Exception as e:
                print(f"[LLM TRY FAILED] provider=openrouter model={model_name} err={type(e).__name__}: {e}", flush=True)

    return None


async def build_short_script(topic: str) -> dict:
    clean = sanitize_burmese_text(topic) or "စကားထာတစ်ပုဒ်"
    if GROQ_API_KEY or LLM_API_KEY:
        try:
            ai_script = await asyncio.to_thread(_call_external_llm_sync, clean)
            if ai_script:
                return ai_script
        except Exception as e:
            print(f"[LLM FALLBACK] {type(e).__name__}: {e}", flush=True)
    print("[LLM FALLBACK] Using built-in script.", flush=True)
    return build_fallback_script(clean)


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

    base_pct = -4 if eerie else 3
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


def _split_story_segments(text: str, parts_count: int = 3) -> list[str]:
    clean = sanitize_burmese_text(text)
    if not clean:
        return [""] * parts_count
    raw_parts = [p.strip() for p in re.split(r"(?<=[။\.\!\?])\s*", clean) if p.strip()]
    if len(raw_parts) >= parts_count:
        grouped: list[str] = []
        step = max(1, (len(raw_parts) + parts_count - 1) // parts_count)
        for i in range(0, len(raw_parts), step):
            merged = " ".join(raw_parts[i:i + step]).strip()
            if merged:
                grouped.append(merged)
        while len(grouped) < parts_count:
            grouped.append(grouped[-1])
        return grouped[:parts_count]

    words = clean.split(" ")
    if len(words) <= parts_count:
        res = list(words)
        while len(res) < parts_count:
            res.append(clean)
        return res[:parts_count]

    segments: list[str] = []
    total_w = len(words)
    start_i = 0
    for idx in range(parts_count):
        rem_parts = parts_count - idx
        take = max(1, (total_w - start_i + rem_parts - 1) // rem_parts)
        seg = " ".join(words[start_i:start_i + take]).strip()
        segments.append(seg or clean)
        start_i += take
    return segments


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
    """Fits image inside 9:16 (720x1280) without stretching or distorting original aspect ratio."""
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


def _prepare_character_rgba(src_path: Path, out_png: Path, max_w: int = 300, max_h: int = 380) -> Path:
    """
    Prepares a character layer as RGBA PNG while preserving original aspect ratio.
    Uses fast floodfill/channel mask instead of slow Python pixel loops.
    """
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
            if sum(bg_rgb) > 660 or max(stat.stddev) < 45:
                bg_img = Image.new("RGB", rgb.size, bg_rgb)
                diff = ImageChops.difference(rgb, bg_img).convert("L")
                mask = diff.point(lambda p: 0 if p < 28 else (255 if p > 55 else int((p - 28) * 255 / 27)))
                seed_mask = mask.copy()
                ImageDraw.floodfill(seed_mask, (0, 0), 128, thresh=10)
                ImageDraw.floodfill(seed_mask, (w0 - 1, 0), 128, thresh=10)
                ImageDraw.floodfill(seed_mask, (0, h0 - 1), 128, thresh=10)
                ImageDraw.floodfill(seed_mask, (w0 - 1, h0 - 1), 128, thresh=10)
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


def _make_2d_character_animation_clip(
    bg_png: Path,
    char_pngs: list[Path],
    out_clip: Path,
    seg_dur: float,
    scene_idx: int,
    eerie: bool = False,
) -> None:
    """
    Builds a lively 2D character animation clip (12 fps, 720x1280) where each character layer
    has distinct 2D cartoon motion (bounce, tilt/sway, position shift/reaction) over the background.
    """
    dur = max(5.0, round(seg_dur, 2))
    fps = 12
    total_frames = max(12, int(round(dur * fps)))

    with Image.open(bg_png) as bg_im:
        bg_base = _fit_aspect_9_16(bg_im.convert("RGB"), 720, 1280)

    chars: list[Image.Image] = []
    for cp in char_pngs[:3]:
        if cp.exists():
            chars.append(Image.open(cp).convert("RGBA"))

    num_c = len(chars)
    if num_c == 1:
        base_xs = [360]
    elif num_c == 2:
        base_xs = [210, 510]
    else:
        base_xs = [160, 360, 560]

    base_y = 660

    raw_rgb_path = out_clip.parent / f"_anim_raw_{scene_idx}.rgb"
    try:
        with open(raw_rgb_path, "wb") as raw_f:
            for f_i in range(total_frames):
                t = f_i / float(fps)
                frame = bg_base.copy()

                for c_idx, ch in enumerate(chars):
                    phase = t * (4.0 + c_idx * 0.6) + (c_idx * 1.4) + (scene_idx * 0.9)

                    if scene_idx % 3 == 0:
                        hop_y = -abs(math.sin(phase)) * 20.0
                        sway_x = math.sin(phase * 0.65) * 12.0
                        tilt_deg = math.sin(phase * 0.8) * 7.0
                        scale_mul = 1.0 + 0.03 * math.sin(phase)
                    elif scene_idx % 3 == 1:
                        dir_sign = -1.0 if c_idx == 0 else (1.0 if c_idx == 1 else 0.5)
                        hop_y = -abs(math.sin(phase * 1.3)) * 26.0
                        sway_x = dir_sign * (16.0 + 14.0 * math.sin(phase * 1.4))
                        tilt_deg = dir_sign * (9.5 * math.sin(phase * 1.3))
                        scale_mul = 1.0 + 0.05 * abs(math.sin(phase * 1.1))
                    else:
                        hop_y = -abs(math.sin(phase * 0.85)) * 14.0
                        sway_x = math.cos(phase * 0.55) * 10.0
                        tilt_deg = math.cos(phase * 0.7) * 5.0
                        scale_mul = 1.0 + 0.025 * math.cos(phase * 0.8)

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
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "29",
            "-pix_fmt", "yuv420p",
            "-threads", "1",
            str(out_clip),
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=240)
        if res.returncode != 0:
            print(f"[2D ANIM STDERR] scene={scene_idx}: {res.stderr[-400:]}", flush=True)
            raise RuntimeError(f"2d animation clip failed ({res.returncode}): {res.stderr[-200:]}")
    finally:
        for im in chars:
            try:
                im.close()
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


def _render_scene_aware_2d_mp4(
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
    print(
        f"[2D SCENE RENDER] bg={bg_source} chars={len(char_sources)} scene_overrides={sorted(scene_overrides.keys())}",
        flush=True,
    )

    fallback_bg = out_mp4.parent / "bg_norm.png"
    if bg_source and bg_source.exists():
        _normalize_bg_to_720x1280(bg_source, fallback_bg, eerie=eerie)
    elif char_sources and char_sources[0].exists():
        _normalize_bg_to_720x1280(char_sources[0], fallback_bg, eerie=eerie)
    else:
        _fallback_solid_image(fallback_bg, eerie=eerie)
        _normalize_bg_to_720x1280(fallback_bg, fallback_bg, eerie=eerie)

    char_rgba_paths: list[Path] = []
    for idx, c_src in enumerate(char_sources[:3]):
        if c_src.exists():
            c_out = out_mp4.parent / f"char_rgba_{idx}.png"
            _prepare_character_rgba(c_src, c_out, max_w=300, max_h=380)
            char_rgba_paths.append(c_out)

    scene_count = 3
    audio_dur = get_audio_duration(audio_mp3)
    duration = max(min_video_duration, audio_dur)
    scene_segments = _split_story_segments(subtitle_text or topic, parts_count=scene_count)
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

    created_files: list[Path] = [fallback_bg] + char_rgba_paths
    clip_paths: list[Path] = []

    for i in range(scene_count):
        clip_path = out_mp4.parent / f"clip_{i}.mp4"
        created_files.append(clip_path)
        s_img = scene_overrides.get(i)
        if s_img and s_img.exists():
            s_bg = out_mp4.parent / f"scene_bg_{i}.png"
            _normalize_bg_to_720x1280(s_img, s_bg, eerie=eerie)
            created_files.append(s_bg)
            _make_2d_character_animation_clip(
                bg_png=s_bg,
                char_pngs=char_rgba_paths,
                out_clip=clip_path,
                seg_dur=seg_durations[i],
                scene_idx=i,
                eerie=eerie,
            )
        else:
            _make_2d_character_animation_clip(
                bg_png=fallback_bg,
                char_pngs=char_rgba_paths,
                out_clip=clip_path,
                seg_dur=seg_durations[i],
                scene_idx=i,
                eerie=eerie,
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
    res_c = subprocess.run(concat_cmd, capture_output=True, text=True, timeout=60)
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

            inputs.extend(["-loop", "1", "-r", "12", "-i", str(card_path)])
            card_in_idx = 2 + idx
            st, et = windows[idx]
            next_label = f"[subv{idx}]"
            filter_lines.append(
                f"{prev_label}[{card_in_idx}:v]overlay=x=(W-w)/2:y=H*0.72:"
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
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "29",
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
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=240)
        if res.returncode != 0:
            print("FFMPEG STDERR:", res.stderr[-600:], flush=True)
            raise RuntimeError(f"ffmpeg failed ({res.returncode}): {res.stderr[-200:]}")
    finally:
        for f in created_files:
            f.unlink(missing_ok=True)


def _cleanup_job_dir(job_dir: Path, extra_files: list[Path] | None = None) -> None:
    for p in (extra_files or []):
        if p and p.exists():
            p.unlink(missing_ok=True)
    if job_dir.exists():
        for child in job_dir.iterdir():
            if child.exists():
                child.unlink(missing_ok=True)
        try:
            job_dir.rmdir()
        except OSError:
            pass


def _load_pending_stories() -> dict:
    if not PENDING_STORIES_FILE.exists():
        return {}
    try:
        data = json.loads(PENDING_STORIES_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_pending_stories(data: dict) -> None:
    try:
        PENDING_STORIES_FILE.parent.mkdir(parents=True, exist_ok=True)
        PENDING_STORIES_FILE.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    except Exception as e:
        print(f"[STORY STORE ERROR] {e}", flush=True)


def _get_user_layers(user_id: int) -> dict:
    entry = _USER_LAYER_SETS.setdefault(user_id, {"bg": "", "chars": [], "scenes": {}})
    if "scenes" not in entry or not isinstance(entry["scenes"], dict):
        entry["scenes"] = {}
    return entry


def _format_story_preview(story_id: str, entry: dict) -> tuple[str, InlineKeyboardMarkup]:
    script = entry.get("script") or {}
    topic = entry.get("topic") or ""
    bg_p = str(entry.get("bg_path") or "")
    c_list = list(entry.get("char_paths") or [])
    s_map = dict(entry.get("scene_paths_map") or {})
    layer_info = (
        f"🎨 *Layers:* BG={'✅' if bg_p else 'Auto'} | Chars={len(c_list)} (max 3) | Scenes={len(s_map)}/3\n\n"
    )
    text = (
        f"📝 *Story Draft* (`{topic}`)\n\n"
        f"{layer_info}"
        f"*Title:* {script.get('title', '')}\n\n"
        f"*Narration:*\n{script.get('narration', '')}\n\n"
        f"*Caption:* {script.get('caption', '')}\n\n"
        "ဒီ 2D story draft နဲ့ ဗီဒီယို တန်းထုတ်မလားရှင်?"
    )
    kb = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("✅ Confirm & Make 2D Video", callback_data=f"storygo:{story_id}"),
            InlineKeyboardButton("🔄 Regenerate", callback_data=f"storyre:{story_id}"),
        ],
        [
            InlineKeyboardButton("✏️ Edit Script", callback_data=f"storyed:{story_id}"),
            InlineKeyboardButton("❌ Cancel", callback_data=f"storyno:{story_id}"),
        ],
    ])
    return text, kb


async def _create_story_draft_entry(
    user_id: int,
    topic: str,
    bg_path: str = "",
    char_paths: list[str] | None = None,
    scene_paths_map: dict[int, str] | None = None,
) -> tuple[str, dict]:
    script = await build_short_script(topic)
    story_id = uuid.uuid4().hex[:10]
    store = _load_pending_stories()
    now_ts = time.time()
    store = {k: v for k, v in store.items() if (now_ts - float(v.get("created_ts") or 0)) < 7200}
    entry = {
        "user_id": user_id,
        "topic": topic,
        "script": script,
        "bg_path": bg_path,
        "char_paths": list(char_paths or [])[:3],
        "scene_paths_map": dict(scene_paths_map or {}),
        "created_ts": now_ts,
    }
    store[story_id] = entry
    _save_pending_stories(store)
    return story_id, entry


async def _render_and_send_2d_video(
    chat_id: int,
    user_id: int,
    message_id: int,
    topic: str,
    script: dict,
    context: ContextTypes.DEFAULT_TYPE,
    bg_path_str: str = "",
    char_paths_str: list[str] | None = None,
    scene_paths_map: dict[int, str] | None = None,
) -> None:
    job_id = f"2d_{user_id}_{message_id}_{uuid.uuid4().hex[:6]}"
    job_dir = WORK_DIR / job_id
    mp3_path = job_dir / "voice.mp3"
    mp4_path = job_dir / "out.mp4"
    status_msg = await context.bot.send_message(
        chat_id=chat_id,
        text="🎬 2D Scene Animation (20s+) ဖန်တီးနေပါတယ်...",
    )

    try:
        narration = sanitize_burmese_text(script.get("narration", ""))
        title = sanitize_burmese_text(script.get("title") or f"{topic} | Short")
        caption = sanitize_burmese_text(script.get("caption") or f"{topic} — ဗီဒီယိုတိုလေး။ #Shorts")
        is_eerie = _is_eerie_topic(topic)

        await make_voice(narration, mp3_path, eerie=is_eerie, target_min_sec=20.0)
        bg_p = Path(bg_path_str) if bg_path_str else None
        c_ps = [Path(p) for p in (char_paths_str or []) if p]
        s_map: dict[int, Path] = {}
        for k, v in (scene_paths_map or {}).items():
            try:
                s_map[int(k)] = Path(v)
            except Exception:
                pass

        await asyncio.to_thread(
            _render_scene_aware_2d_mp4,
            bg_p,
            c_ps,
            s_map,
            mp3_path,
            mp4_path,
            narration,
            topic,
            is_eerie,
            20.0,
        )

        with open(mp4_path, "rb") as vid:
            await context.bot.send_video(
                chat_id=chat_id,
                video=vid,
                caption=f"{title}\n\n{caption}",
            )
        try:
            await status_msg.delete()
        except Exception:
            pass
    except Exception as e:
        print(f"[2D JOB ERROR] {type(e).__name__}: {e}", flush=True)
        try:
            await status_msg.edit_text(f"❌ Error ဖြစ်သွားပါတယ်: {type(e).__name__}: {str(e)[:150]}")
        except Exception:
            pass
    finally:
        _cleanup_job_dir(job_dir, [mp3_path, mp4_path])


def _layer_menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🎬 Scene 1", callback_data="lcmd:scene1"),
            InlineKeyboardButton("⚡ Scene 2", callback_data="lcmd:scene2"),
            InlineKeyboardButton("💛 Scene 3", callback_data="lcmd:scene3"),
        ],
        [
            InlineKeyboardButton("🖼️ BG", callback_data="lcmd:bg"),
            InlineKeyboardButton("🎭 Char", callback_data="lcmd:char"),
            InlineKeyboardButton("🧹 Clear", callback_data="lcmd:clear"),
        ],
    ])


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.message:
        await update.message.reply_text(
            "2D Scene Animation Bot မှ ကြိုဆိုပါတယ်!\n"
            "• `/scene1`, `/scene2`, `/scene3` — Scene ၁ / ၂ / ၃ ပုံများ ခွဲတင်ရန်\n"
            "• `/bg`, `/char`, `/clearscenes` — နောက်ခံ/ဇာတ်ကောင်/ရှင်းရန်\n"
            "ပုံတင်ပြီးရင် Story/Topic စာသား ပို့လိုက်ပါ။",
            reply_markup=_layer_menu_keyboard(),
        )


async def menu_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.message:
        await update.message.reply_text(
            "Scene & Layer ခလုတ်များ:",
            reply_markup=_layer_menu_keyboard(),
        )


async def scene1_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.message and update.effective_user:
        _PHOTO_UPLOAD_MODE[update.effective_user.id] = "scene1"
        await update.message.reply_text("🎬 **Scene 1** (အစ / ပျော်ရွှင်) အတွက် ပုံတစ်ပုံ ပို့ပေးပါ။", parse_mode="Markdown")


async def scene2_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.message and update.effective_user:
        _PHOTO_UPLOAD_MODE[update.effective_user.id] = "scene2"
        await update.message.reply_text("⚡ **Scene 2** (အလယ် / ရန်ဖြစ်-ဒေါသ) အတွက် ပုံတစ်ပုံ ပို့ပေးပါ။", parse_mode="Markdown")


async def scene3_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.message and update.effective_user:
        _PHOTO_UPLOAD_MODE[update.effective_user.id] = "scene3"
        await update.message.reply_text("💛 **Scene 3** (အဆုံး / နာကျင်-ပြန်တည့်) အတွက် ပုံတစ်ပုံ ပို့ပေးပါ။", parse_mode="Markdown")


async def clear_scenes_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.message and update.effective_user:
        uid = update.effective_user.id
        _PHOTO_UPLOAD_MODE.pop(uid, None)
        layers = _USER_LAYER_SETS.pop(uid, None) or {}
        if layers.get("bg"):
            Path(layers["bg"]).unlink(missing_ok=True)
        for cp in (layers.get("chars") or []):
            Path(cp).unlink(missing_ok=True)
        for sp in (layers.get("scenes") or {}).values():
            Path(sp).unlink(missing_ok=True)
        await update.message.reply_text("🧹 သိမ်းထားတဲ့ Scene 1/2/3 နဲ့ Layer ပုံများကို ရှင်းလင်းလိုက်ပါပြီ။")


async def bg_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.message and update.effective_user:
        _PHOTO_UPLOAD_MODE[update.effective_user.id] = "bg"
        await update.message.reply_text("🖼️ နောက်ခံပုံ (Background) တစ်ပုံ ပို့ပေးပါ။")


async def char_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.message and update.effective_user:
        uid = update.effective_user.id
        _PHOTO_UPLOAD_MODE[uid] = "char"
        cur_c = len(_get_user_layers(uid).get("chars") or [])
        await update.message.reply_text(
            f"🎭 ဇာတ်ကောင်ပုံ ပို့ပေးပါ (လက်ရှိ {cur_c}/3 ကောင် သိမ်းထားသည်)။ "
            "ဇာတ်ကောင် ၂/၃ ကောင်အတွက် တစ်ပုံချင်း ဆက်ပို့နိုင်ပြီး ပြီးရင် Topic စာသား ပို့လိုက်ပါ။"
        )


async def clear_layers_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await clear_scenes_cmd(update, context)


async def handle_layer_cmd_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.from_user or not query.message:
        return
    await query.answer()
    uid = query.from_user.id
    action = (query.data or "").split(":", 1)[-1]

    if action == "scene1":
        _PHOTO_UPLOAD_MODE[uid] = "scene1"
        await query.message.reply_text("🎬 **Scene 1** အတွက် ပုံတစ်ပုံ ပို့ပေးပါ။", parse_mode="Markdown")
    elif action == "scene2":
        _PHOTO_UPLOAD_MODE[uid] = "scene2"
        await query.message.reply_text("⚡ **Scene 2** အတွက် ပုံတစ်ပုံ ပို့ပေးပါ။", parse_mode="Markdown")
    elif action == "scene3":
        _PHOTO_UPLOAD_MODE[uid] = "scene3"
        await query.message.reply_text("💛 **Scene 3** အတွက် ပုံတစ်ပုံ ပို့ပေးပါ။", parse_mode="Markdown")
    elif action == "bg":
        _PHOTO_UPLOAD_MODE[uid] = "bg"
        await query.message.reply_text("🖼️ နောက်ခံပုံ (Background) တစ်ပုံ ပို့ပေးပါ။")
    elif action == "char":
        _PHOTO_UPLOAD_MODE[uid] = "char"
        cur_c = len(_get_user_layers(uid).get("chars") or [])
        await query.message.reply_text(
            f"🎭 ဇာတ်ကောင်ပုံ ပို့ပေးပါ (လက်ရှိ {cur_c}/3 ကောင် သိမ်းထားသည်)။"
        )
    elif action == "clear":
        _PHOTO_UPLOAD_MODE.pop(uid, None)
        layers = _USER_LAYER_SETS.pop(uid, None) or {}
        if layers.get("bg"):
            Path(layers["bg"]).unlink(missing_ok=True)
        for cp in (layers.get("chars") or []):
            Path(cp).unlink(missing_ok=True)
        for sp in (layers.get("scenes") or {}).values():
            Path(sp).unlink(missing_ok=True)
        await query.message.reply_text("🧹 သိမ်းထားတဲ့ Scene 1/2/3 နဲ့ Layer ပုံများကို ရှင်းလင်းလိုက်ပါပြီ။")


async def on_document_upload(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.message and update.message.document and update.effective_user:
        doc = update.message.document
        fname = (doc.file_name or "").lower()
        if fname.endswith(".png"):
            uid = update.effective_user.id
            mode = _PHOTO_UPLOAD_MODE.get(uid) or "char"
            LAYERS_DIR.mkdir(parents=True, exist_ok=True)
            tg_file = await doc.get_file()
            layers = _get_user_layers(uid)
            if mode in ("scene1", "scene2", "scene3"):
                s_idx = int(mode[-1]) - 1
                p = LAYERS_DIR / f"scene{s_idx + 1}_{uid}_{uuid.uuid4().hex[:6]}.png"
                await tg_file.download_to_drive(custom_path=str(p))
                layers["scenes"][s_idx] = str(p)
                _PHOTO_UPLOAD_MODE.pop(uid, None)
                await update.message.reply_text(f"✅ **Scene {s_idx + 1}** (PNG) သိမ်းပြီးပါပြီ။", parse_mode="Markdown")
                return
            if mode == "bg":
                p = LAYERS_DIR / f"bg_{uid}_{uuid.uuid4().hex[:6]}.png"
                await tg_file.download_to_drive(custom_path=str(p))
                layers["bg"] = str(p)
                _PHOTO_UPLOAD_MODE.pop(uid, None)
                await update.message.reply_text("✅ Transparent/PNG Background ပုံ သိမ်းပြီးပါပြီ။")
                return
            if len(layers["chars"]) >= 3:
                await update.message.reply_text("⚠️ ဇာတ်ကောင် ၃ ကောင် ပြည့်ပြီးပါပြီ။ `/clearscenes` နဲ့ အသစ်စနိုင်ပါတယ်။")
                return
            p = LAYERS_DIR / f"char_{uid}_{len(layers['chars'])}_{uuid.uuid4().hex[:6]}.png"
            await tg_file.download_to_drive(custom_path=str(p))
            layers["chars"].append(str(p))
            await update.message.reply_text(
                f"✅ Character #{len(layers['chars'])} (PNG) သိမ်းပြီးပါပြီ။ နောက်ထပ် ဇာတ်ကောင်ပို့နိုင်သလို Topic စာသားလည်း ပို့နိုင်ပါတယ်။"
            )
            return

    handled = await handle_py_file_upload(update, context)
    if not handled and update.message:
        await update.message.reply_text("Topic စာသား၊ ပုံ (Photo/PNG) သို့မဟုတ် `.py` admin ဖိုင်ကိုသာ လက်ခံပါတယ်။")


async def on_photo_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.message.photo or not update.effective_user:
        return
    user_id = update.effective_user.id
    mode = _PHOTO_UPLOAD_MODE.get(user_id)
    photo_obj = update.message.photo[-1]
    tg_file = await photo_obj.get_file()

    if mode in ("scene1", "scene2", "scene3"):
        s_idx = int(mode[-1]) - 1
        LAYERS_DIR.mkdir(parents=True, exist_ok=True)
        p = LAYERS_DIR / f"scene{s_idx + 1}_{user_id}_{uuid.uuid4().hex[:6]}.jpg"
        await tg_file.download_to_drive(custom_path=str(p))
        _get_user_layers(user_id)["scenes"][s_idx] = str(p)
        _PHOTO_UPLOAD_MODE.pop(user_id, None)
        await update.message.reply_text(f"✅ **Scene {s_idx + 1}** ပုံ သိမ်းပြီးပါပြီ။", parse_mode="Markdown")
        return

    if mode == "bg":
        LAYERS_DIR.mkdir(parents=True, exist_ok=True)
        p = LAYERS_DIR / f"bg_{user_id}_{uuid.uuid4().hex[:6]}.jpg"
        await tg_file.download_to_drive(custom_path=str(p))
        _get_user_layers(user_id)["bg"] = str(p)
        _PHOTO_UPLOAD_MODE.pop(user_id, None)
        await update.message.reply_text("✅ နောက်ခံပုံ (Background) သိမ်းပြီးပါပြီ။")
        return

    if mode == "char":
        layers = _get_user_layers(user_id)
        if len(layers["chars"]) >= 3:
            await update.message.reply_text("⚠️ ဇာတ်ကောင် ၃ ကောင် အများဆုံး သိမ်းပြီးပါပြီ။ Topic စာသား ပို့ပြီး စမ်းကြည့်ပါ။")
            return
        LAYERS_DIR.mkdir(parents=True, exist_ok=True)
        p = LAYERS_DIR / f"char_{user_id}_{len(layers['chars'])}_{uuid.uuid4().hex[:6]}.jpg"
        await tg_file.download_to_drive(custom_path=str(p))
        layers["chars"].append(str(p))
        await update.message.reply_text(
            f"✅ ဇာတ်ကောင် #{len(layers['chars'])} သိမ်းပြီးပါပြီ။ နောက်တစ်ကောင် ဆက်ပို့နိုင်သလို Topic စာသားလည်း ပို့နိုင်ပါတယ်။"
        )
        return

    raw_caption = (update.message.caption or "").strip()
    topic = sanitize_burmese_text(raw_caption) or "ပုံထဲက ဇာတ်လမ်း"
    REF_PHOTOS_DIR.mkdir(parents=True, exist_ok=True)
    ref_path = REF_PHOTOS_DIR / f"ref_{user_id}_{uuid.uuid4().hex[:8]}.jpg"
    await tg_file.download_to_drive(custom_path=str(ref_path))

    layers = _get_user_layers(user_id)
    bg_p = layers.get("bg") or str(ref_path)
    c_ps = list(layers.get("chars") or [])
    s_map = dict(layers.get("scenes") or {})

    wait_msg = await update.message.reply_text("🖼️ ပုံနဲ့ Topic အတွက် 2D Story draft စဉ်းစားနေပါတယ်...")
    story_id, entry = await _create_story_draft_entry(
        user_id=user_id,
        topic=topic,
        bg_path=bg_p,
        char_paths=c_ps,
        scene_paths_map=s_map,
    )
    try:
        await wait_msg.delete()
    except Exception:
        pass
    preview_txt, kb = _format_story_preview(story_id, entry)
    await update.message.reply_text(preview_txt, reply_markup=kb, parse_mode="Markdown")


async def on_topic_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.message.text or not update.effective_user:
        return
    user_id = update.effective_user.id
    raw_text = update.message.text.strip()

    editing_story_id = _PENDING_EDITS.pop(user_id, None)
    if editing_story_id:
        store = _load_pending_stories()
        entry = store.get(editing_story_id)
        if entry:
            entry["script"]["narration"] = sanitize_burmese_text(raw_text)
            entry["created_ts"] = time.time()
            store[editing_story_id] = entry
            _save_pending_stories(store)
            preview_txt, kb = _format_story_preview(editing_story_id, entry)
            await update.message.reply_text(preview_txt, reply_markup=kb, parse_mode="Markdown")
            return

    _PHOTO_UPLOAD_MODE.pop(user_id, None)
    layers = _get_user_layers(user_id)
    topic = sanitize_burmese_text(raw_text)
    wait_msg = await update.message.reply_text("✍️ 2D Story draft စဉ်းစားနေပါတယ်...")
    story_id, entry = await _create_story_draft_entry(
        user_id=user_id,
        topic=topic,
        bg_path=str(layers.get("bg") or ""),
        char_paths=list(layers.get("chars") or []),
        scene_paths_map=dict(layers.get("scenes") or {}),
    )
    try:
        await wait_msg.delete()
    except Exception:
        pass
    preview_txt, kb = _format_story_preview(story_id, entry)
    await update.message.reply_text(preview_txt, reply_markup=kb, parse_mode="Markdown")


async def handle_story_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.from_user or not query.message:
        return
    await query.answer()

    data = query.data or ""
    if ":" not in data:
        return
    action, story_id = data.split(":", 1)

    store = _load_pending_stories()
    entry = store.get(story_id)

    try:
        await query.edit_message_reply_markup(reply_markup=None)
    except Exception:
        pass

    if not entry:
        await query.message.reply_text("ဒီ Story draft က သက်တမ်းကုန်သွားပါပြီ။ Topic အသစ် ပြန်ပို့ပေးပါ။")
        return

    if action == "storyno":
        store.pop(story_id, None)
        _save_pending_stories(store)
        await query.message.reply_text("❌ Story draft ကို ပယ်ဖျက်လိုက်ပါပြီ။")
        return

    if action == "storyed":
        _PENDING_EDITS[query.from_user.id] = story_id
        await query.message.reply_text(
            "✏️ ပြင်လိုတဲ့ narration စာသားအသစ်ကို ရိုက်ပို့ပေးပါ (ပို့ပြီးတာနဲ့ Preview ပြန်ပြပေးပါမယ်)။"
        )
        return

    if action == "storyre":
        regen_msg = await query.message.reply_text("🔄 Story အသစ် ပြန်ရေးနေပါတယ်...")
        new_script = await build_short_script(entry.get("topic") or "စကားထာတစ်ပုဒ်")
        entry["script"] = new_script
        entry["created_ts"] = time.time()
        store[story_id] = entry
        _save_pending_stories(store)
        try:
            await regen_msg.delete()
        except Exception:
            pass
        preview_txt, kb = _format_story_preview(story_id, entry)
        await query.message.reply_text(preview_txt, reply_markup=kb, parse_mode="Markdown")
        return

    if action == "storygo":
        store.pop(story_id, None)
        _save_pending_stories(store)
        await _render_and_send_2d_video(
            chat_id=query.message.chat_id,
            user_id=query.from_user.id,
            message_id=query.message.message_id,
            topic=entry.get("topic") or "",
            script=entry.get("script") or {},
            context=context,
            bg_path_str=str(entry.get("bg_path") or ""),
            char_paths_str=list(entry.get("char_paths") or []),
            scene_paths_map=dict(entry.get("scene_paths_map") or {}),
        )


async def _post_init(application) -> None:
    await notify_render_deploy_if_pending(application)
    application.bot_data["deploy_watchdog_task"] = asyncio.create_task(
        _deploy_watchdog_loop(application)
    )


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    err = context.error
    if isinstance(err, Conflict):
        return
    print(f"Unhandled bot error: {type(err).__name__}: {err}", flush=True)


def main() -> None:
    if not BOT_TOKEN:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is missing.")
    _start_health_server()
    app = (
        ApplicationBuilder()
        .token(BOT_TOKEN)
        .post_init(_post_init)
        .get_updates_read_timeout(25)
        .get_updates_connect_timeout(15)
        .build()
    )
    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("menu", menu_cmd))
    app.add_handler(CommandHandler("scene1", scene1_cmd))
    app.add_handler(CommandHandler("scene2", scene2_cmd))
    app.add_handler(CommandHandler("scene3", scene3_cmd))
    app.add_handler(CommandHandler("clearscenes", clear_scenes_cmd))
    app.add_handler(CommandHandler("bg", bg_cmd))
    app.add_handler(CommandHandler("char", char_cmd))
    app.add_handler(CommandHandler("clearlayers", clear_layers_cmd))
    app.add_handler(CommandHandler("patch", handle_patch_command))
    app.add_handler(CommandHandler("getfile", getfile_command))
    app.add_handler(CallbackQueryHandler(handle_layer_cmd_callback, pattern=r"^lcmd:(scene1|scene2|scene3|bg|char|clear)$"))
    app.add_handler(CallbackQueryHandler(handle_patch_callback, pattern=r"^patch(ok|no):"))
    app.add_handler(CallbackQueryHandler(handle_getfile_callback, pattern=r"^getfile:"))
    app.add_handler(CallbackQueryHandler(handle_story_callback, pattern=r"^story(go|re|ed|no):"))
    app.add_handler(MessageHandler(filters.Document.ALL, on_document_upload))
    app.add_handler(MessageHandler(filters.PHOTO, on_photo_message))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_topic_message))
    app.add_error_handler(error_handler)
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
