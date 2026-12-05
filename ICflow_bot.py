import os
import re
import json
import asyncio
import subprocess
import threading
from html import escape
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from urllib import request as urlrequest
from urllib.error import URLError, HTTPError
from PIL import Image, ImageDraw, ImageFont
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


def sanitize_burmese_text(text: str) -> str:
    t = re.sub(r"\s+", " ", text or "").strip()
    t = t.replace("“", "").replace("”", "").replace('"', "")
    t = t.replace("ခင်ဗျာ", "နော်")
    t = re.sub(r"\s+([။၊,.!?])", r"\1", t)
    t = re.sub(r"([။!?])([^\s])", r"\1 \2", t)
    return t.strip()


def build_fallback_script(topic: str) -> dict:
    clean = sanitize_burmese_text(topic) or "စကားထာတစ်ပုဒ်"
    narration = (
        f"ဒီနေ့ {clean} ဆိုတဲ့အကြောင်းလေးကို ချစ်စရာကောင်းအောင် ပြောပြပေးမယ်နော်။ "
        "တကယ်တော့ ဒီစကားလေးက ကိုယ့်နေ့စဉ်ဘဝမှာ ထင်ထားတာထက် ပိုပြီး အဓိပ္ပာယ်ရှိတယ်ရှင့်။ "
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
        "ပေးထားတဲ့ Topic ရဲ့ အဓိပ္ပာယ်ကို တိတိကျကျ နားလည်ပြီး "
        "မိန်းခလေးတစ်ယောက်က TikTok / Reels / Shorts မှာ ရင်းရင်းနှီးနှီးနဲ့ ချစ်စရာကောင်းအောင် "
        "စကားပြောနေသလို မြန်မာ script တစ်ခု ရေးပေးပါ။\n"
        "စည်းမျဉ်းများ:\n"
        "1) Topic နဲ့ တိုက်ရိုက်သက်ဆိုင်ပြီး အဓိပ္ပာယ်မှန်ကန်တဲ့ စကားလုံးများကိုသာ သုံးပါ "
        "(အဓိပ္ပာယ်မပြည့်စုံတဲ့ စကားစုများ၊ အတင်းလုပ်ကြံထားတဲ့ မသက်ဆိုင်တဲ့ ဇာတ်ကောင်များ မထည့်ပါနှင့်)။\n"
        "2) မိန်းခလေး ပြောဟန်အတိုင်း 'နော်'၊ 'ရှင့်'၊ 'ပါတယ်' တို့ကို သဘာဝကျကျ သုံးပြီး "
        "'ခင်ဗျာ' ကို လုံးဝ မသုံးပါနှင့်။\n"
        "3) စုစုပေါင်း ၃ ကြောင်းသာ ရေးပါ (တစ်ကြောင်းချင်းစီကို '။' ဖြင့် အဆုံးသတ်ပါ)။\n"
        "   - ပထမစာကြောင်း: စိတ်ဝင်စားစေမယ့် အစချက် (Hook)\n"
        "   - ဒုတိယစာကြောင်း: Topic ရဲ့ အနှစ်သာရ ဒါမှမဟုတ် ထိမိတဲ့ အတွေးလေး\n"
        "   - တတိယစာကြောင်း: Comment မှာ ပြန်ဖြေချင်စိတ်ဖြစ်စေမယ့် နွေးထွေးတဲ့ အဆုံးသတ်\n"
        "4) JSON format ဖြင့်သာ ပြန်ပါ (keys: title, narration, caption)။\n"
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
        for m in ["qwen/qwen3.8-27b", GROQ_MODEL, "openai/gpt-oss-120b", "openai/gpt-oss-20b"]:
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


def _build_natural_ssml(text: str, voice: str = "my-MM-NilarNeural") -> str:
    clean = sanitize_burmese_text(text)
    sentences = [s.strip() for s in re.split(r"(?<=[။!?])\s*", clean) if s.strip()]
    if not sentences:
        sentences = [clean]

    parts: list[str] = []
    for idx, sent in enumerate(sentences):
        # Add brief natural breath pause after commas inside a sentence
        seg = escape(sent).replace("၊", '၊<break time="220ms"/>')
        if idx == 0:
            # Slightly lively hook
            parts.append(f'<prosody rate="+4%" pitch="+3Hz">{seg}</prosody>')
        elif idx == len(sentences) - 1:
            # Warm, slightly slower closing
            parts.append(f'<prosody rate="-3%" pitch="+1Hz">{seg}</prosody>')
        else:
            parts.append(f'<prosody rate="+1%" pitch="+2Hz">{seg}</prosody>')

        if idx < len(sentences) - 1:
            parts.append('<break time="380ms"/>')

    inner = "".join(parts)
    return (
        '<speak version="1.0" xmlns="http://www.w3.org/2001/10/synthesis" xml:lang="my-MM">'
        f'<voice name="{voice}">{inner}</voice>'
        "</speak>"
    )


async def make_voice(text: str, out_mp3: Path, voice: str = "my-MM-NilarNeural") -> None:
    out_mp3.parent.mkdir(parents=True, exist_ok=True)
    spoken = sanitize_burmese_text(text)
    ssml = _build_natural_ssml(spoken, voice=voice)
    try:
        await asyncio.wait_for(
            edge_tts.Communicate(text=ssml, voice=voice).save(str(out_mp3)),
            timeout=45,
        )
        if out_mp3.exists() and out_mp3.stat().st_size > 0:
            return
    except Exception as e:
        print(f"[TTS SSML FALLBACK] {type(e).__name__}: {e}", flush=True)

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


def _wrap_pil_lines(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont, max_width: int, max_lines: int = 3) -> list[str]:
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

    box_w = min(card_w - 20, max(
        [draw.textbbox((0, 0), ln, font=font)[2] - draw.textbbox((0, 0), ln, font=font)[0] for ln in lines] or [200]
    ) + pad_x * 2)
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


def render_short_mp4(img_png: Path, audio_mp3: Path, out_mp4: Path, subtitle_text: str = "") -> None:
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    font_exists = FONT_PATH.exists()
    print(f"[SUBTITLE CHECK] exists={font_exists} path={FONT_PATH}", flush=True)

    created_files: list[Path] = []
    inputs = [
        "-loop", "1", "-r", "10", "-i", str(img_png),
        "-i", str(audio_mp3),
    ]

    if subtitle_text and font_exists:
        chunks = split_subtitle_chunks(subtitle_text, chunks=3)
        duration = get_audio_duration(audio_mp3)
        slot = duration / len(chunks)

        filter_lines = [
            "[0:v]scale=720:1280:force_original_aspect_ratio=decrease,"
            "pad=720:1280:(ow-iw)/2:(oh-ih)/2,format=yuv420p[base]"
        ]
        prev_label = "[base]"

        for idx, chunk in enumerate(chunks):
            card_path = out_mp4.parent / f"sub_card_{idx}.png"
            _make_subtitle_card_png(chunk, FONT_PATH, card_path)
            created_files.append(card_path)

            inputs.extend(["-loop", "1", "-r", "10", "-i", str(card_path)])
            in_idx = idx + 2

            start_t = round(idx * slot, 2)
            end_t = round(duration if idx == len(chunks) - 1 else (idx + 1) * slot, 2)
            next_label = f"[v{idx}]"

            filter_lines.append(
                f"{prev_label}[{in_idx}:v]overlay=x=(W-w)/2:y=H*0.66:"
                f"enable='between(t,{start_t},{end_t})'{next_label}"
            )
            prev_label = next_label

        filter_complex = ";".join(filter_lines)
        cmd = [
            "ffmpeg", "-y",
            "-threads", "1",
            *inputs,
            "-filter_complex", filter_complex,
            "-map", prev_label,
            "-map", "1:a",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "30", "-tune", "stillimage",
            "-threads", "1",
            "-c:a", "aac", "-b:a", "96k",
            "-shortest",
            str(out_mp4),
        ]
    else:
        vf_str = (
            "scale=720:1280:force_original_aspect_ratio=decrease,"
            "pad=720:1280:(ow-iw)/2:(oh-ih)/2,format=yuv420p"
        )
        cmd = [
            "ffmpeg", "-y",
            "-threads", "1",
            *inputs,
            "-vf", vf_str,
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
