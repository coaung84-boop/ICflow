import os
import re
import asyncio
import subprocess
import textwrap
import threading
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path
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


def build_short_script(topic: str) -> dict:
    clean = topic.strip() or "စကားထာတစ်ပုဒ်"
    narration = (
        f"ဒီနေ့ {clean} အကြောင်း အတိုချုပ် ပြောပြပါမယ်။ "
        "အဓိက အချက်ကို စက္ကန့်ပိုင်းအတွင်း ရှင်းရှင်းလင်းလင်း သိနိုင်အောင် ပြင်ဆင်ထားပါတယ်။ "
        "သင်ရော ဘယ်လို ထင်လဲ၊ Comment မှာ ရေးသွားပေးပါနော်။"
    )
    return {
        "title": f"{clean} | Short",
        "narration": narration,
        "caption": f"{clean} အကြောင်း ဗီဒီယိုတိုလေး။ #Shorts #Reels #TikTok",
    }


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

def wrap_subtitle_text(text: str, width: int = 24, max_lines: int = 4) -> str:
    clean = re.sub(r"\s+", " ", text).strip()
    lines = textwrap.wrap(clean, width=width)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        lines[-1] = lines[-1].rstrip(" .") + "..."
    escaped = [
        line.replace("\\", "\\\\")
            .replace(":", "\\:")
            .replace("'", "\\'")
            .replace("%", "\\%")
        for line in lines
    ]
    return "\n".join(escaped)


def render_short_mp4(img_png: Path, audio_mp3: Path, out_mp4: Path, subtitle_text: str = "") -> None:
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    vf_parts = [
        "scale=720:1280:force_original_aspect_ratio=decrease",
        "pad=720:1280:(ow-iw)/2:(oh-ih)/2",
        "format=yuv420p",
    ]
    sub_file = out_mp4.parent / "sub.txt"

    if subtitle_text and FONT_PATH.exists():
        sub_txt = wrap_subtitle_text(subtitle_text, width=22, max_lines=4)
        sub_file.write_text(sub_txt, encoding="utf-8")
        font_str = str(FONT_PATH).replace("\\", "/")
        sub_str = str(sub_file).replace("\\", "/")
        drawtext = (
            f"drawtext=fontfile={font_str}:textfile={sub_str}:"
            "fontcolor=white:fontsize=34:line_spacing=10:"
            "box=1:boxcolor=black@0.55:boxborderw=14:"
            "x=(w-text_w)/2:y=h*0.72-text_h/2"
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
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
    if res.returncode != 0:
        print("FFMPEG STDERR:", res.stderr[-600:], flush=True)
        raise RuntimeError(f"ffmpeg failed ({res.returncode}): {res.stderr[-200:]}")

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
    sub_path = job_dir / "sub.txt"
    mp4_path = job_dir / "out.mp4"

    try:
        script = build_short_script(topic)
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
        for p in (mp3_path, img_path, sub_path, mp4_path):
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
