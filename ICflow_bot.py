import os
import re
import json
import asyncio
import subprocess
import threading
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from urllib import request as urlrequest
from urllib.error import URLError, HTTPError
import edge_tts
from telegram import Update
from telegram.error import Conflict
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()

GROQ_API_KEY = os.getenv("GROQ_API_KEY", "").strip()
GROQ_BASE_URL = os.getenv("GROQ_BASE_URL", "https://api.groq.com/openai/v1/chat/completions").strip()
GROQ_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b").strip()

LLM_API_KEY = os.getenv("LLM_API_KEY", "").strip()
LLM_BASE_URL = os.getenv("LLM_BASE_URL", "https://openrouter.ai/api/v1/chat/completions").strip()
LLM_MODEL = os.getenv("LLM_MODEL", "openrouter/free").strip()

WORK_DIR = Path("tmp_shorts")
FONT_PATH = Path("fonts/NotoSansMyanmar-Regular.ttf")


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


def build_fallback_script(topic: str) -> dict:
    clean = re.sub(r"\s+", " ", topic).strip() or "စကားထာတစ်ပုဒ်"
    if "စကားထာ" in clean:
        narration = (
            f"ဒီနေ့ {clean} တစ်ပုဒ်ကို အတူတူ စဉ်းစားကြည့်ရအောင်။ "
            "ပေးထားတဲ့ သဲလွန်စလေးကို သေချာ နားထောင်ပြီး အဖြေကို ခန့်မှန်းကြည့်ပါ။ "
            "အဖြေမှန်ကို Comment မှာ ရေးခဲ့ပေးပါနော်။"
        )
    elif any(k in clean for k in ["ဗဟုသုတ", "သိကောင်းစရာ", "နည်းပညာ", "ကျန်းမာရေး", "အကြံပြု"]):
        narration = (
            f"ဒီနေ့ {clean} နဲ့ ပတ်သက်ပြီး သိထားသင့်တဲ့ အချက်ကို မျှဝေပေးပါမယ်။ "
            "နေ့စဉ်ဘဝမှာ လက်တွေ့ အသုံးဝင်မယ့် အချက်လေးကို ရွေးထုတ်ထားပါတယ်။ "
            "သင်လည်း အသုံးဝင်တယ် ထင်ရင် Comment မှာ ဆွေးနွေးသွားပါနော်။"
        )
    else:
        narration = (
            f"ဒီနေ့ {clean} အကြောင်းကို စိတ်ဝင်စားဖွယ် မျှဝေပေးပါမယ်။ "
            "အဓိက အချက်ကို လွယ်လွယ်ကူကူ သဘောပေါက်နိုင်အောင် ပြောပြပေးသွားပါမယ်။ "
            "သင့်အမြင်လေးကိုလည်း Comment မှာ ရေးခဲ့ပေးပါနော်။"
        )
    return {
        "title": f"{clean} | Short",
        "narration": narration,
        "caption": f"{clean} အကြောင်း ဗီဒီယိုတိုလေး။ #Shorts #Reels #TikTok",
    }


def _post_chat_completion(
    base_url: str,
    api_key: str,
    model_name: str,
    topic: str,
    extra_headers: dict[str, str] | None = None,
) -> dict | None:
    prompt = (
        "You are a Burmese short-video scriptwriter. "
        "Think carefully about the topic and write a concise, natural, clear Burmese narration "
        "in 3 short sentences (about 22-35 Burmese words total, suitable for a 10-15s vertical Short). "
        "Use clear everyday Burmese with proper spelling and punctuation (။). "
        "Return ONLY valid JSON with keys: title, narration, caption.\n"
        f"Topic: {topic}"
    )
    payload = {
        "model": model_name,
        "messages": [
            {"role": "system", "content": "Output only clean JSON without markdown fences."},
            {"role": "user", "content": prompt},
        ],
        "temperature": 0.6,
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
    narration = re.sub(r"\s+", " ", str(data.get("narration", ""))).strip()
    if not narration:
        return None
    return {
        "title": str(data.get("title") or f"{topic} | Short").strip(),
        "narration": narration,
        "caption": str(data.get("caption") or f"{topic} အကြောင်း ဗီဒီယိုတိုလေး။ #Shorts").strip(),
    }


def _call_external_llm_sync(topic: str) -> dict | None:
    # 1. Groq first (best reasoning + multilingual models)
    if GROQ_API_KEY:
        groq_candidates: list[str] = []
        for m in [GROQ_MODEL, "openai/gpt-oss-120b", "qwen/qwen3.8-27b", "openai/gpt-oss-20b"]:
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

    # 2. OpenRouter free next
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
    clean = re.sub(r"\s+", " ", topic).strip() or "စကားထာတစ်ပုဒ်"
    if GROQ_API_KEY or LLM_API_KEY:
        try:
            ai_script = await asyncio.to_thread(_call_external_llm_sync, clean)
            if ai_script:
                return ai_script
        except Exception as e:
            print(f"[LLM FALLBACK] {type(e).__name__}: {e}", flush=True)
    print("[LLM FALLBACK] Using built-in script.", flush=True)
    return build_fallback_script(clean)


async def make_voice(text: str, out_mp3: Path, voice: str = "my-MM-NilarNeural") -> None:
    out_mp3.parent.mkdir(parents=True, exist_ok=True)
    spoken = re.sub(r"\s+", " ", text).strip()
    await asyncio.wait_for(
        edge_tts.Communicate(text=spoken, voice=voice).save(str(out_mp3)),
        timeout=45,
    )


def make_placeholder_image(out_png: Path) -> None:
    out_png.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg", "-y",
        "-f", "lavfi",
        "-i", "color=c=#141E30:s=720x1280:d=1",
        "-frames:v", "1",
        str(out_png),
    ]
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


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


def wrap_by_words(text: str, max_chars_per_line: int = 24, max_lines: int = 3) -> str:
    words = [w for w in re.sub(r"\s+", " ", text).strip().split(" ") if w]
    if not words:
        return ""
    lines: list[str] = []
    current = ""
    for w in words:
        candidate = f"{current} {w}".strip() if current else w
        if len(candidate) <= max_chars_per_line or not current:
            current = candidate
        else:
            lines.append(current)
            current = w
            if len(lines) >= max_lines:
                break
    if current and len(lines) < max_lines:
        lines.append(current)
    return "\n".join(lines)


def split_subtitle_chunks(text: str, chunks: int = 3) -> list[str]:
    clean = re.sub(r"\s+", " ", text).strip()
    parts = [p.strip() for p in re.split(r"(?<=[။\.\!\?])\s*", clean) if p.strip()]
    if not parts:
        return [wrap_by_words(clean)]
    if len(parts) <= chunks:
        return [wrap_by_words(p) for p in parts]
    grouped: list[str] = []
    step = max(1, (len(parts) + chunks - 1) // chunks)
    for i in range(0, len(parts), step):
        merged = " ".join(parts[i:i + step])
        grouped.append(wrap_by_words(merged))
    return grouped[:chunks]


def render_short_mp4(img_png: Path, audio_mp3: Path, out_mp4: Path, subtitle_text: str = "") -> None:
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    vf_parts = [
        "scale=720:1280:force_original_aspect_ratio=decrease",
        "pad=720:1280:(ow-iw)/2:(oh-ih)/2",
        "format=yuv420p",
    ]
    font_exists = FONT_PATH.exists()
    print(f"[SUBTITLE CHECK] exists={font_exists} path={FONT_PATH}", flush=True)

    created_files: list[Path] = []
    if subtitle_text and font_exists:
        chunks = split_subtitle_chunks(subtitle_text, chunks=3)
        duration = get_audio_duration(audio_mp3)
        slot = duration / len(chunks)
        font_str = str(FONT_PATH.resolve()).replace("\\", "/").replace(":", "\\:")

        for idx, chunk in enumerate(chunks):
            sub_file = out_mp4.parent / f"sub_{idx}.txt"
            sub_file.write_text(chunk, encoding="utf-8")
            created_files.append(sub_file)

            start_t = round(idx * slot, 2)
            end_t = round(duration if idx == len(chunks) - 1 else (idx + 1) * slot, 2)
            sub_str = str(sub_file.resolve()).replace("\\", "/").replace(":", "\\:")

            drawtext = (
                f"drawtext=fontfile='{font_str}':textfile='{sub_str}':"
                "fontcolor=white:fontsize=28:line_spacing=10:"
                "box=1:boxcolor=black@0.7:boxborderw=12:"
                "x=max(40\\,(w-text_w)/2):y=h*0.72-text_h/2:"
                f"enable='between(t,{start_t},{end_t})'"
            )
            vf_parts.append(drawtext)

    cmd = [
        "ffmpeg", "-y",
        "-threads", "1",
        "-loop", "1", "-r", "10", "-i", str(img_png),
        "-i", str(audio_mp3),
        "-vf", ",".join(vf_parts),
        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "30", "-tune", "stillimage",
        "-threads", "1",
        "-c:a", "aac", "-b:a", "96k",
        "-shortest",
        str(out_mp4),
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
        if res.returncode != 0:
            print("FFMPEG STDERR:", res.stderr[-600:], flush=True)
            raise RuntimeError(f"ffmpeg failed ({res.returncode}): {res.stderr[-200:]}")
    finally:
        for f in created_files:
            f.unlink(missing_ok=True)


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.message:
        await update.message.reply_text(
            "Topic တစ်ခု ရေးပို့လိုက်ပါ (ဥပမာ - စကားထာတစ်ပုဒ်)။ Short ဗီဒီယို ဖန်တီးပြီး ပြန်ပို့ပေးပါမယ်။"
        )


async def on_topic_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.message.text:
        return
    topic = update.message.text.strip()
    print(f"[JOB START] topic={topic!r}", flush=True)
    status_msg = await update.message.reply_text("⏳ Short ဗီဒီယို ဖန်တီးနေပါတယ်...")

    job_id = f"short_{update.message.message_id}"
    job_dir = WORK_DIR / job_id
    mp3_path = job_dir / "voice.mp3"
    img_path = job_dir / "bg.png"
    mp4_path = job_dir / "out.mp4"

    try:
        script = await build_short_script(topic)
        print("[STEP 1] Generating voice...", flush=True)
        await make_voice(script["narration"], mp3_path)
        print("[STEP 2] Generating image & rendering mp4...", flush=True)
        await asyncio.to_thread(make_placeholder_image, img_path)
        await asyncio.to_thread(
            render_short_mp4,
            img_path,
            mp3_path,
            mp4_path,
            script["narration"],
        )
        print("[STEP 3] Sending video...", flush=True)
        with open(mp4_path, "rb") as vid:
            await update.message.reply_video(
                video=vid,
                caption=f"{script['title']}\n\n{script['caption']}",
            )
        await status_msg.delete()
        print("[JOB DONE]", flush=True)
    except Exception as e:
        print(f"[JOB ERROR] {type(e).__name__}: {e}", flush=True)
        try:
            await status_msg.edit_text(f"❌ Error ဖြစ်သွားပါတယ်: {type(e).__name__}: {str(e)[:150]}")
        except Exception:
            pass
    finally:
        for p in (mp3_path, img_path, mp4_path):
            if p.exists():
                p.unlink(missing_ok=True)
        if job_dir.exists():
            try:
                job_dir.rmdir()
            except OSError:
                pass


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
        .get_updates_read_timeout(25)
        .get_updates_connect_timeout(15)
        .build()
    )
    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_topic_message))
    app.add_error_handler(error_handler)
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
