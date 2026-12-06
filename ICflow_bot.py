import os
import re
import json
import uuid
import time
import asyncio
import subprocess
import threading
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from urllib import request as urlrequest
from urllib.error import URLError, HTTPError
from PIL import Image, ImageDraw, ImageFont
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
_PENDING_EDITS: dict[int, str] = {}
_PENDING_IMAGE_JOBS: dict[str, dict] = {}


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


async def make_voice(text: str, out_mp3: Path, voice: str = "my-MM-NilarNeural", eerie: bool = False) -> None:
    out_mp3.parent.mkdir(parents=True, exist_ok=True)
    spoken = sanitize_burmese_text(text)
    if not spoken:
        return
    rate = "-4%" if eerie else "+3%"
    pitch = "-1Hz" if eerie else "+2Hz"
    await asyncio.wait_for(
        edge_tts.Communicate(
            text=spoken,
            voice=voice,
            rate=rate,
            pitch=pitch,
        ).save(str(out_mp3)),
        timeout=45,
    )


def _split_story_segments(text: str, parts_count: int = 5) -> list[str]:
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


def _build_scene_prompts(topic: str, narration: str, eerie: bool = False, scene_count: int = 5) -> list[str]:
    chunks = _split_story_segments(narration, parts_count=scene_count)
    while len(chunks) < scene_count:
        chunks.append(topic or "story scene")

    base_tone = (
        "dark moody atmospheric scene, mysterious shadows, cinematic film lighting, expressive human character, no text, no watermark"
        if eerie
        else "cinematic storytelling scene, expressive human character in natural action, warm morning or soft ambient light, realistic emotion, no text, no watermark"
    )
    scene_angles = [
        "wide establishing shot introducing the character and environment",
        "medium shot showing character expression and beginning of action",
        "close-up emotional reaction and key moment of the story",
        "dynamic movement shot showing progression and interaction",
        "cinematic closing shot with reflective mood and atmospheric depth",
    ]
    prompts: list[str] = []
    for idx in range(scene_count):
        c_txt = chunks[idx][:110]
        ang = scene_angles[idx % len(scene_angles)]
        p = (
            f"{base_tone}, {ang}, "
            f"inspired by topic '{topic}' and scene '{c_txt}', vertical 9:16 framing"
        )
        prompts.append(p)
    return prompts


def _fallback_solid_image(out_png: Path, eerie: bool = False) -> None:
    out_png.parent.mkdir(parents=True, exist_ok=True)
    bg_hex = "#160A18" if eerie else "#0F2544"
    cmd = [
        "ffmpeg", "-y",
        "-f", "lavfi",
        "-i", f"color=c={bg_hex}:s=720x1280:d=1",
        "-frames:v", "1",
        str(out_png),
    ]
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _normalize_image_to_720x1280(src_path: Path, out_png: Path) -> None:
    out_png.parent.mkdir(parents=True, exist_ok=True)
    with Image.open(src_path) as im:
        rgb = im.convert("RGB")
        # Fit inside 720x1280 and pad cleanly without stretching
        w, h = rgb.size
        scale = min(720.0 / max(1, w), 1280.0 / max(1, h))
        nw = max(1, int(round(w * scale)))
        nh = max(1, int(round(h * scale)))
        resized = rgb.resize((nw, nh))
        canvas = Image.new("RGB", (720, 1280), (15, 23, 42))
        canvas.paste(resized, ((720 - nw) // 2, (1280 - nh) // 2))
        canvas.save(out_png, format="PNG")


def _download_pollinations_scene(prompt: str, out_png: Path, eerie: bool = False) -> None:
    out_png.parent.mkdir(parents=True, exist_ok=True)
    encoded_prompt = urlrequest.quote(prompt)
    url = f"https://image.pollinations.ai/prompt/{encoded_prompt}?width=720&height=1280&nologo=true"
    headers = {"User-Agent": "ICflowBot/1.0"}
    if POLLINATIONS_API_KEY:
        headers["Authorization"] = f"Bearer {POLLINATIONS_API_KEY}"

    try:
        req = urlrequest.Request(url, headers=headers)
        with urlrequest.urlopen(req, timeout=25) as resp:
            img_bytes = resp.read()
        if not img_bytes:
            raise RuntimeError("Empty image response")
        out_png.write_bytes(img_bytes)
        _normalize_image_to_720x1280(out_png, out_png)
        print(f"[AI VISUAL SUCCESS] file={out_png.name}", flush=True)
    except Exception as e:
        print(f"[AI VISUAL FALLBACK] file={out_png.name} err={type(e).__name__}: {e}", flush=True)
        _fallback_solid_image(out_png, eerie=eerie)


def make_scene_images(
    out_dir: Path,
    eerie: bool = False,
    topic: str = "",
    narration: str = "",
    scene_count: int = 5,
    ref_photo_path: Path | None = None,
) -> list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    prompts = _build_scene_prompts(topic=topic, narration=narration, eerie=eerie, scene_count=scene_count)
    paths: list[Path] = []
    for i, pr in enumerate(prompts):
        p = out_dir / f"scene_{i}.png"
        if i == 0 and ref_photo_path and ref_photo_path.exists():
            try:
                _normalize_image_to_720x1280(ref_photo_path, p)
                print(f"[REF PHOTO USED] file={p.name}", flush=True)
                paths.append(p)
                continue
            except Exception as e:
                print(f"[REF PHOTO FALLBACK] err={type(e).__name__}: {e}", flush=True)
        _download_pollinations_scene(pr, p, eerie=eerie)
        paths.append(p)
    return paths


def make_placeholder_image(out_png: Path, eerie: bool = False, topic: str = "") -> None:
    prompts = _build_scene_prompts(topic=topic, narration=topic, eerie=eerie, scene_count=5)
    _download_pollinations_scene(prompts[0], out_png, eerie=eerie)


def _get_video_providers() -> list[tuple[str, str]]:
    urls = list(VIDEO_API_URLS)
    if VIDEO_API_URL and VIDEO_API_URL not in urls:
        urls.insert(0, VIDEO_API_URL)
    providers: list[tuple[str, str]] = []
    for idx, u in enumerate(urls):
        key = ""
        if idx < len(VIDEO_API_KEYS) and VIDEO_API_KEYS[idx]:
            key = VIDEO_API_KEYS[idx]
        elif VIDEO_API_KEY:
            key = VIDEO_API_KEY
        providers.append((u, key))
    return providers


def _pick_rotating_provider_order(providers: list[tuple[str, str]]) -> list[tuple[int, str, str]]:
    if not providers:
        return []
    last_idx = -1
    try:
        if VIDEO_ROTATION_FILE.exists():
            data = json.loads(VIDEO_ROTATION_FILE.read_text(encoding="utf-8"))
            last_idx = int(data.get("last_idx", -1))
    except Exception:
        last_idx = -1

    start_idx = (last_idx + 1) % len(providers)
    ordered = [
        (
            (start_idx + offset) % len(providers),
            providers[(start_idx + offset) % len(providers)][0],
            providers[(start_idx + offset) % len(providers)][1],
        )
        for offset in range(len(providers))
    ]
    try:
        VIDEO_ROTATION_FILE.parent.mkdir(parents=True, exist_ok=True)
        VIDEO_ROTATION_FILE.write_text(json.dumps({"last_idx": start_idx}), encoding="utf-8")
    except Exception:
        pass
    return ordered


def _try_download_video_clip_from_provider(
    api_url: str,
    api_key: str,
    prompt: str,
    out_mp4: Path,
    seg_dur: float,
) -> bool:
    if not api_url:
        return False
    payload = {
        "prompt": prompt,
        "duration": max(3, min(8, int(round(seg_dur)))),
        "aspect_ratio": "9:16",
    }
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "ICflowBot/1.0",
    }
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    try:
        req = urlrequest.Request(
            api_url,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        with urlrequest.urlopen(req, timeout=45) as resp:
            ctype = (resp.headers.get("Content-Type") or "").lower()
            raw = resp.read()
        if not raw:
            return False
        if "video/" in ctype or raw[:4] == b"\x00\x00\x00\x18" or b"ftyp" in raw[:16]:
            out_mp4.write_bytes(raw)
            return True
        parsed = json.loads(raw.decode("utf-8", errors="ignore"))
        video_url = (
            parsed.get("video_url")
            or parsed.get("url")
            or (parsed.get("data") or [{}])[0].get("url")
        )
        if video_url:
            vreq = urlrequest.Request(video_url, headers={"User-Agent": "ICflowBot/1.0"})
            with urlrequest.urlopen(vreq, timeout=45) as vresp:
                out_mp4.write_bytes(vresp.read())
            return out_mp4.exists() and out_mp4.stat().st_size > 1000
    except Exception as e:
        print(f"[AI VIDEO API TRY FAILED] url={api_url[:40]} err={type(e).__name__}: {e}", flush=True)
    return False


def _make_motion_clip_from_image(img_path: Path, out_clip: Path, seg_dur: float, idx: int) -> None:
    dur = max(1.5, round(seg_dur, 2))
    t_expr = "(n/12.0)"
    pan_x = (
        f"min(iw-ow,max(0,(iw-ow)*(0.5+0.25*sin({t_expr}*0.7))))"
        if idx % 2 == 0
        else f"min(iw-ow,max(0,(iw-ow)*(0.5-0.25*cos({t_expr}*0.7))))"
    )
    pan_y = f"min(ih-oh,max(0,(ih-oh)*(0.5+0.15*cos({t_expr}*0.5))))"
    vf_str = f"scale=900:1600,crop=720:1280:'{pan_x}':'{pan_y}',fps=12,format=yuv420p"
    cmd = [
        "ffmpeg", "-y",
        "-threads", "1",
        "-loop", "1", "-r", "12", "-t", f"{dur:.2f}", "-i", str(img_path),
        "-vf", vf_str,
        "-an",
        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "30",
        "-threads", "1",
        str(out_clip),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if res.returncode != 0:
        print(f"[MOTION CLIP STDERR] scene={idx}: {res.stderr[-400:]}", flush=True)
        raise RuntimeError(f"motion clip failed ({res.returncode}): {res.stderr[-200:]}")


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


def render_short_mp4(
    img_png: Path,
    audio_mp3: Path,
    out_mp4: Path,
    subtitle_text: str = "",
    scene_paths: list[Path] | None = None,
    topic: str = "",
    eerie: bool = False,
) -> None:
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    font_exists = FONT_PATH.exists()
    print(f"[SUBTITLE CHECK] exists={font_exists} path={FONT_PATH}", flush=True)

    scenes = [p for p in (scene_paths or []) if p.exists()]
    if not scenes:
        scenes = [img_png]

    scene_count = 5
    duration = get_audio_duration(audio_mp3)
    scene_segments = _split_story_segments(subtitle_text or topic, parts_count=scene_count)
    sub_chunks = split_subtitle_chunks(subtitle_text, chunks=3) if subtitle_text else ["", "", ""]

    weights = [max(4, len(re.sub(r"\s+", "", c))) + 3 for c in scene_segments]
    total_weight = float(sum(weights))

    seg_durations: list[float] = []
    for i in range(scene_count):
        seg_dur = max(1.5, duration * (weights[i] / total_weight))
        seg_durations.append(seg_dur)
    scale_factor = duration / max(0.1, sum(seg_durations))
    seg_durations = [max(1.5, round(d * scale_factor, 2)) for d in seg_durations]

    sub_weights = [max(4, len(re.sub(r"\s+", "", c))) + 3 for c in sub_chunks]
    sub_total = float(sum(sub_weights))
    windows: list[tuple[float, float]] = []
    sub_cursor = 0.0
    for i in range(3):
        sd = duration * (sub_weights[i] / sub_total)
        st = round(sub_cursor, 2)
        sub_cursor += sd
        et = round(duration if i == 2 else sub_cursor, 2)
        windows.append((st, et))

    prompts = _build_scene_prompts(
        topic=topic,
        narration=subtitle_text or topic,
        eerie=eerie,
        scene_count=scene_count,
    )
    providers = _pick_rotating_provider_order(_get_video_providers())
    selected_provider: tuple[int, str, str] | None = None

    created_files: list[Path] = []
    clip_paths: list[Path] = []

    for i in range(scene_count):
        s_img = scenes[i % len(scenes)]
        clip_path = out_mp4.parent / f"clip_{i}.mp4"
        created_files.append(clip_path)
        got_api_clip = False

        if providers:
            if selected_provider is None:
                for p_idx, p_url, p_key in providers:
                    if _try_download_video_clip_from_provider(p_url, p_key, prompts[i], clip_path, seg_durations[i]):
                        selected_provider = (p_idx, p_url, p_key)
                        got_api_clip = True
                        print(f"[VIDEO PROVIDER LOCKED] idx={p_idx} url={p_url[:40]}", flush=True)
                        break
            else:
                p_idx, p_url, p_key = selected_provider
                got_api_clip = _try_download_video_clip_from_provider(
                    p_url, p_key, prompts[i], clip_path, seg_durations[i]
                )

        if got_api_clip:
            print(f"[AI VIDEO CLIP SUCCESS] scene={i}", flush=True)
            norm_clip = out_mp4.parent / f"norm_clip_{i}.mp4"
            created_files.append(norm_clip)
            norm_cmd = [
                "ffmpeg", "-y",
                "-threads", "1",
                "-i", str(clip_path),
                "-t", f"{seg_durations[i]:.2f}",
                "-vf", "scale=720:1280:force_original_aspect_ratio=decrease,pad=720:1280:(ow-iw)/2:(oh-ih)/2,fps=12,format=yuv420p",
                "-an",
                "-c:v", "libx264", "-preset", "ultrafast", "-crf", "30",
                "-threads", "1",
                str(norm_clip),
            ]
            res_n = subprocess.run(norm_cmd, capture_output=True, text=True, timeout=90)
            if res_n.returncode == 0 and norm_clip.exists():
                clip_paths.append(norm_clip)
                continue

        _make_motion_clip_from_image(s_img, clip_path, seg_durations[i], i)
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
                f"{prev_label}[{card_in_idx}:v]overlay=x=(W-w)/2:y=H*0.66:"
                f"enable='between(t,{st},{et})'{next_label}"
            )
            prev_label = next_label

    if filter_lines:
        cmd = [
            "ffmpeg", "-y",
            "-threads", "1",
            *inputs,
            "-filter_complex", ";".join(filter_lines),
            "-map", prev_label,
            "-map", "1:a",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "30",
            "-threads", "1",
            "-c:a", "aac", "-b:a", "96k",
            "-shortest",
            str(out_mp4),
        ]
    else:
        cmd = [
            "ffmpeg", "-y",
            "-threads", "1",
            *inputs,
            "-map", "0:v",
            "-map", "1:a",
            "-c:v", "copy",
            "-c:a", "aac", "-b:a", "96k",
            "-shortest",
            str(out_mp4),
        ]

    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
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


def _cleanup_expired_image_jobs(max_age_sec: float = 7200.0) -> None:
    now_ts = time.time()
    expired = [
        jid for jid, item in _PENDING_IMAGE_JOBS.items()
        if (now_ts - float(item.get("created_ts") or 0.0)) > max_age_sec
    ]
    for jid in expired:
        item = _PENDING_IMAGE_JOBS.pop(jid, None) or {}
        jdir = item.get("job_dir")
        if isinstance(jdir, Path):
            _cleanup_job_dir(jdir)


def _image_confirm_keyboard(img_job_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("✅ Confirm & Make Video", callback_data=f"imggo:{img_job_id}"),
            InlineKeyboardButton("🔄 Regenerate Images", callback_data=f"imgre:{img_job_id}"),
        ],
        [
            InlineKeyboardButton("❌ Cancel", callback_data=f"imgno:{img_job_id}"),
        ],
    ])


async def _send_image_preview(
    chat_id: int,
    img_job_id: str,
    topic: str,
    scene_paths: list[Path],
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    valid_scenes = [p for p in scene_paths if p.exists()]
    if not valid_scenes:
        await context.bot.send_message(chat_id=chat_id, text="❌ Scene ပုံများ ထုတ်မရပါ။")
        return

    caption = (
        f"🖼️ *Scene Images Preview* (`{topic}` — {len(valid_scenes)} scenes)\n"
        "ပထမပုံကို နမူနာပြထားပါတယ်။ ဒီပုံတွေနဲ့ ဗီဒီယို ဆက်ဖန်တီးမလားရှင်?"
    )
    with open(valid_scenes[0], "rb") as photo:
        await context.bot.send_photo(
            chat_id=chat_id,
            photo=photo,
            caption=caption,
            reply_markup=_image_confirm_keyboard(img_job_id),
            parse_mode="Markdown",
        )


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


def _format_story_preview(story_id: str, entry: dict) -> tuple[str, InlineKeyboardMarkup]:
    script = entry.get("script") or {}
    topic = entry.get("topic") or ""
    has_ref = bool(entry.get("ref_photo_path"))
    ref_line = "🖼️ *Reference Photo:* Attached\n\n" if has_ref else ""
    text = (
        f"📝 *Story Draft* (`{topic}`)\n\n"
        f"{ref_line}"
        f"*Title:* {script.get('title', '')}\n\n"
        f"*Narration:*\n{script.get('narration', '')}\n\n"
        f"*Caption:* {script.get('caption', '')}\n\n"
        "ဒီ story ပုံစံနဲ့ Scene ပုံတွေ အရင်ထုတ်ကြည့်မလားရှင်?"
    )
    kb = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("✅ Confirm & Make Images", callback_data=f"storygo:{story_id}"),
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
    ref_photo_path: str | None = None,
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
        "ref_photo_path": ref_photo_path or "",
        "created_ts": now_ts,
    }
    store[story_id] = entry
    _save_pending_stories(store)
    return story_id, entry


async def _prepare_voice_and_images_for_confirm(
    chat_id: int,
    user_id: int,
    message_id: int,
    topic: str,
    script: dict,
    context: ContextTypes.DEFAULT_TYPE,
    ref_photo_path: str = "",
) -> None:
    _cleanup_expired_image_jobs()
    print(f"[JOB IMAGE PREP] topic={topic!r} ref={bool(ref_photo_path)}", flush=True)
    status_msg = await context.bot.send_message(
        chat_id=chat_id,
        text="⏳ အသံနဲ့ Scene ပုံ (၅ ပုံ) ဖန်တီးနေပါတယ်...",
    )

    img_job_id = f"img_{user_id}_{message_id}_{uuid.uuid4().hex[:6]}"
    job_dir = WORK_DIR / img_job_id
    mp3_path = job_dir / "voice.mp3"
    scene_paths: list[Path] = []
    ref_path_obj = Path(ref_photo_path) if ref_photo_path else None

    try:
        narration = sanitize_burmese_text(script.get("narration", ""))
        title = sanitize_burmese_text(script.get("title") or f"{topic} | Short")
        caption = sanitize_burmese_text(script.get("caption") or f"{topic} — ဗီဒီယိုတိုလေး။ #Shorts")
        is_eerie = _is_eerie_topic(topic)

        print("[STEP 1] Generating voice...", flush=True)
        await make_voice(narration, mp3_path, eerie=is_eerie)
        print("[STEP 2] Generating 5 scene images...", flush=True)
        scene_paths = await asyncio.to_thread(
            make_scene_images,
            job_dir,
            is_eerie,
            topic,
            narration,
            5,
            ref_path_obj,
        )

        _PENDING_IMAGE_JOBS[img_job_id] = {
            "user_id": user_id,
            "chat_id": chat_id,
            "topic": topic,
            "title": title,
            "narration": narration,
            "caption": caption,
            "is_eerie": is_eerie,
            "ref_photo_path": ref_photo_path,
            "job_dir": job_dir,
            "mp3_path": mp3_path,
            "scene_paths": scene_paths,
            "created_ts": time.time(),
        }

        try:
            await status_msg.delete()
        except Exception:
            pass

        await _send_image_preview(
            chat_id=chat_id,
            img_job_id=img_job_id,
            topic=topic,
            scene_paths=scene_paths,
            context=context,
        )
    except Exception as e:
        print(f"[IMAGE PREP ERROR] {type(e).__name__}: {e}", flush=True)
        _cleanup_job_dir(job_dir, [mp3_path] + scene_paths)
        try:
            await status_msg.edit_text(f"❌ Error ဖြစ်သွားပါတယ်: {type(e).__name__}: {str(e)[:150]}")
        except Exception:
            pass


async def _render_and_send_confirmed_video(
    img_job_id: str,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    item = _PENDING_IMAGE_JOBS.pop(img_job_id, None)
    if not item:
        return

    chat_id = int(item["chat_id"])
    topic = str(item.get("topic") or "")
    title = str(item.get("title") or f"{topic} | Short")
    narration = str(item.get("narration") or "")
    caption = str(item.get("caption") or f"{topic} — ဗီဒီယိုတိုလေး။ #Shorts")
    is_eerie = bool(item.get("is_eerie"))
    job_dir: Path = item["job_dir"]
    mp3_path: Path = item["mp3_path"]
    scene_paths: list[Path] = list(item.get("scene_paths") or [])
    mp4_path = job_dir / "out.mp4"
    img_path = scene_paths[0] if scene_paths else (job_dir / "bg.png")

    print(f"[JOB VIDEO RENDER START] job={img_job_id} topic={topic!r}", flush=True)
    status_msg = await context.bot.send_message(chat_id=chat_id, text="🎬 Confirm ပုံတွေနဲ့ ဗီဒီယို render လုပ်နေပါတယ်...")

    try:
        await asyncio.to_thread(
            render_short_mp4,
            img_path,
            mp3_path,
            mp4_path,
            narration,
            scene_paths,
            topic,
            is_eerie,
        )
        print("[STEP 3] Sending video...", flush=True)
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
        print("[JOB DONE]", flush=True)
    except Exception as e:
        print(f"[JOB ERROR] {type(e).__name__}: {e}", flush=True)
        try:
            await status_msg.edit_text(f"❌ Error ဖြစ်သွားပါတယ်: {type(e).__name__}: {str(e)[:150]}")
        except Exception:
            pass
    finally:
        _cleanup_job_dir(job_dir, [mp3_path, img_path, mp4_path] + scene_paths)


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.message:
        await update.message.reply_text(
            "Topic စာသား သို့မဟုတ် ပုံ + Topic (Caption) ပို့လိုက်ပါ (ဥပမာ - ခြောက်ခြားစရာည၊ စကားထာတစ်ပုဒ်)။ "
            "Story draft → Scene Image Confirm → Video အဆင့်ဆင့် ဖန်တီးပေးပါမယ်။"
        )


async def on_document_upload(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    handled = await handle_py_file_upload(update, context)
    if not handled and update.message:
        await update.message.reply_text("လောလောဆယ် topic စာသား၊ ပုံ + caption သို့မဟုတ် `.py` admin ဖိုင်ကိုသာ လက်ခံပါတယ်။")


async def on_photo_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.message.photo or not update.effective_user:
        return
    user_id = update.effective_user.id
    raw_caption = (update.message.caption or "").strip()
    topic = sanitize_burmese_text(raw_caption) or "ပုံထဲက ဇာတ်လမ်း"

    REF_PHOTOS_DIR.mkdir(parents=True, exist_ok=True)
    ref_path = REF_PHOTOS_DIR / f"ref_{user_id}_{uuid.uuid4().hex[:8]}.jpg"
    photo_obj = update.message.photo[-1]
    tg_file = await photo_obj.get_file()
    await tg_file.download_to_drive(custom_path=str(ref_path))

    wait_msg = await update.message.reply_text("🖼️ ပုံနဲ့ Topic အတွက် Story draft စဉ်းစားနေပါတယ်...")
    story_id, entry = await _create_story_draft_entry(
        user_id=user_id,
        topic=topic,
        ref_photo_path=str(ref_path),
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

    topic = sanitize_burmese_text(raw_text)
    wait_msg = await update.message.reply_text("✍️ Story draft စဉ်းစားနေပါတယ်...")
    story_id, entry = await _create_story_draft_entry(user_id=user_id, topic=topic)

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

    ref_photo_str = str(entry.get("ref_photo_path") or "")

    if action == "storyno":
        store.pop(story_id, None)
        _save_pending_stories(store)
        if ref_photo_str:
            Path(ref_photo_str).unlink(missing_ok=True)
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
        await _prepare_voice_and_images_for_confirm(
            chat_id=query.message.chat_id,
            user_id=query.from_user.id,
            message_id=query.message.message_id,
            topic=entry.get("topic") or "",
            script=entry.get("script") or {},
            context=context,
            ref_photo_path=ref_photo_str,
        )


async def handle_image_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.from_user or not query.message:
        return
    await query.answer()

    data = query.data or ""
    if ":" not in data:
        return
    action, img_job_id = data.split(":", 1)

    try:
        await query.edit_message_reply_markup(reply_markup=None)
    except Exception:
        pass

    item = _PENDING_IMAGE_JOBS.get(img_job_id)
    if not item:
        await query.message.reply_text("ဒီ Scene images draft က သက်တမ်းကုန်သွားပါပြီ။ Topic အသစ် ပြန်ပို့ပေးပါ။")
        return

    ref_photo_str = str(item.get("ref_photo_path") or "")

    if action == "imgno":
        _PENDING_IMAGE_JOBS.pop(img_job_id, None)
        job_dir: Path = item["job_dir"]
        _cleanup_job_dir(job_dir, [item.get("mp3_path")] + list(item.get("scene_paths") or []))
        if ref_photo_str:
            Path(ref_photo_str).unlink(missing_ok=True)
        await query.message.reply_text("❌ Scene images ကို ပယ်ဖျက်လိုက်ပါပြီ။")
        return

    if action == "imgre":
        regen_msg = await query.message.reply_text("🔄 Scene ပုံ (၅ ပုံ) အသစ် ပြန်ထုတ်နေပါတယ်...")
        job_dir: Path = item["job_dir"]
        old_scenes: list[Path] = list(item.get("scene_paths") or [])
        for p in old_scenes:
            if p.exists():
                p.unlink(missing_ok=True)
        ref_path_obj = Path(ref_photo_str) if ref_photo_str else None
        try:
            new_scenes = await asyncio.to_thread(
                make_scene_images,
                job_dir,
                bool(item.get("is_eerie")),
                str(item.get("topic") or ""),
                str(item.get("narration") or ""),
                5,
                ref_path_obj,
            )
            item["scene_paths"] = new_scenes
            item["created_ts"] = time.time()
            _PENDING_IMAGE_JOBS[img_job_id] = item
            try:
                await regen_msg.delete()
            except Exception:
                pass
            await _send_image_preview(
                chat_id=query.message.chat_id,
                img_job_id=img_job_id,
                topic=str(item.get("topic") or ""),
                scene_paths=new_scenes,
                context=context,
            )
        except Exception as e:
            print(f"[IMAGE REGEN ERROR] {type(e).__name__}: {e}", flush=True)
            try:
                await regen_msg.edit_text(f"❌ ပုံပြန်ထုတ်ရာတွင် Error ဖြစ်ပါတယ်: {str(e)[:150]}")
            except Exception:
                pass
        return

    if action == "imggo":
        await _render_and_send_confirmed_video(img_job_id=img_job_id, context=context)
        if ref_photo_str:
            Path(ref_photo_str).unlink(missing_ok=True)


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
    app.add_handler(CommandHandler("patch", handle_patch_command))
    app.add_handler(CommandHandler("getfile", getfile_command))
    app.add_handler(CallbackQueryHandler(handle_patch_callback, pattern=r"^patch(ok|no):"))
    app.add_handler(CallbackQueryHandler(handle_getfile_callback, pattern=r"^getfile:"))
    app.add_handler(CallbackQueryHandler(handle_story_callback, pattern=r"^story(go|re|ed|no):"))
    app.add_handler(CallbackQueryHandler(handle_image_callback, pattern=r"^img(go|re|no):"))
    app.add_handler(MessageHandler(filters.Document.ALL, on_document_upload))
    app.add_handler(MessageHandler(filters.PHOTO, on_photo_message))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_topic_message))
    app.add_error_handler(error_handler)
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
