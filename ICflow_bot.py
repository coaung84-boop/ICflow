import os
import re
import json
import uuid
import time
import asyncio
import threading
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path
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

from asset_storage import supabase_enabled
from github_ops import (
    _deploy_watchdog_loop,
    getfile_command,
    handle_getfile_callback,
    handle_patch_callback,
    handle_patch_command,
    handle_py_file_upload,
    notify_render_deploy_if_pending,
)
from motion_director import (
    clean_script_directions,
    is_eerie_topic,
    parse_user_story_input,
    sanitize_burmese_text,
)
from video_engine import make_voice, render_scene_aware_2d_mp4

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()

WORK_DIR = Path("tmp_shorts")
PENDING_STORIES_FILE = Path("/tmp/icflow_pending_stories.json")
REF_PHOTOS_DIR = Path("/tmp/icflow_ref_photos")
LAYERS_DIR = Path("/tmp/icflow_layers")

_PENDING_EDITS: dict[int, str] = {}
_PHOTO_UPLOAD_MODE: dict[int, str] = {}  # "bg", "char", "scene1", "scene2", "scene3"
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
    topic = entry.get("topic") or script.get("title") or ""
    bg_p = str(entry.get("bg_path") or "")
    c_list = list(entry.get("char_paths") or [])
    s_map = dict(entry.get("scene_paths_map") or {})
    sb_status = "Supabase+Cache" if supabase_enabled() else "LocalCache"
    layer_info = (
        f"🎨 *Layers:* BG={'✅' if bg_p else 'Auto'} | Chars={len(c_list)} (max 3) | Scenes={len(s_map)}/3 | `{sb_status}`\n\n"
    )
    text = (
        f"📝 *Story Draft* (`{topic}`)\n\n"
        f"{layer_info}"
        f"*Title:* {script.get('title', '')}\n\n"
        f"*Narration:*\n{script.get('narration', '')}\n\n"
        f"*Caption:* {script.get('caption', '')}\n\n"
        "ဒီ Script / Title / Caption နဲ့ 2D ဗီဒီယို ထုတ်မလားရှင်?"
    )
    kb = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("✅ Confirm & Make 2D Video", callback_data=f"storygo:{story_id}"),
            InlineKeyboardButton("✏️ Edit Script", callback_data=f"storyed:{story_id}"),
        ],
        [
            InlineKeyboardButton("❌ Cancel", callback_data=f"storyno:{story_id}"),
        ],
    ])
    return text, kb


async def _create_story_draft_entry(
    user_id: int,
    raw_text: str,
    bg_path: str = "",
    char_paths: list[str] | None = None,
    scene_paths_map: dict[int, str] | None = None,
) -> tuple[str, dict]:
    script = parse_user_story_input(raw_text)
    story_id = uuid.uuid4().hex[:10]
    store = _load_pending_stories()
    now_ts = time.time()
    store = {k: v for k, v in store.items() if (now_ts - float(v.get("created_ts") or 0)) < 7200}
    entry = {
        "user_id": user_id,
        "topic": script.get("topic") or "",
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
        text="🎬 Modular 2D Animation (Expression + Motion + Storage, 20s+) ဖန်တီးနေပါတယ်...",
    )

    try:
        narration = clean_script_directions(script.get("narration", ""))
        title = sanitize_burmese_text(script.get("title") or f"{topic} | Short")
        caption = sanitize_burmese_text(script.get("caption") or f"{title} — 2D ဇာတ်လမ်းတိုလေး။ #Shorts")
        is_eerie = is_eerie_topic(f"{topic} {narration}")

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
            render_scene_aware_2d_mp4,
            bg_p,
            c_ps,
            s_map,
            mp3_path,
            mp4_path,
            narration,
            title,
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
            InlineKeyboardButton("🖼️ BG", callback_data="lcmd:bg"),
            InlineKeyboardButton("🎭 Char", callback_data="lcmd:char"),
            InlineKeyboardButton("✅ Done Layers", callback_data="lcmd:done"),
        ],
        [
            InlineKeyboardButton("🎬 Scene 1", callback_data="lcmd:scene1"),
            InlineKeyboardButton("⚡ Scene 2", callback_data="lcmd:scene2"),
            InlineKeyboardButton("💛 Scene 3", callback_data="lcmd:scene3"),
        ],
        [
            InlineKeyboardButton("🧹 Clear", callback_data="lcmd:clear"),
        ],
    ])


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.message:
        await update.message.reply_text(
            "2D Scene Animation Bot မှ ကြိုဆိုပါတယ်!\n"
            "• `BG` / `Char` ခလုတ်များနဲ့ ပုံတင်ပါ (Character ပုံတစ်ပုံတည်းပဲ ပို့လည်း Story sense အလိုက် expression + motion တွဲသုံးပေးပါမယ်)\n"
            "• ပြီးရင် `Title:`, `Caption:`, `Story:` စာသား ပို့လိုက်ပါ။",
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
        await update.message.reply_text("🎬 **Scene 1** အတွက် ပုံတစ်ပုံ ပို့ပေးပါ။", parse_mode="Markdown")


async def scene2_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.message and update.effective_user:
        _PHOTO_UPLOAD_MODE[update.effective_user.id] = "scene2"
        await update.message.reply_text("⚡ **Scene 2** အတွက် ပုံတစ်ပုံ ပို့ပေးပါ။", parse_mode="Markdown")


async def scene3_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.message and update.effective_user:
        _PHOTO_UPLOAD_MODE[update.effective_user.id] = "scene3"
        await update.message.reply_text("💛 **Scene 3** အတွက် ပုံတစ်ပုံ ပို့ပေးပါ။", parse_mode="Markdown")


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
        await update.message.reply_text("🧹 သိမ်းထားတဲ့ BG / Char / Scene 1-3 ပုံများကို ရှင်းလင်းလိုက်ပါပြီ။")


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
            f"🎭 ဇာတ်ကောင်ပုံ ပို့ပေးပါ (လက်ရှိ {cur_c}/3 ကောင် သိမ်းထားသည်)။ ပြီးရင် Done Layers နှိပ်ပါ သို့မဟုတ် Story စာသား ပို့ပါ။"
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

    if action == "done":
        _PHOTO_UPLOAD_MODE.pop(uid, None)
        layers = _get_user_layers(uid)
        s_cnt = len(layers.get("scenes") or {})
        c_cnt = len(layers.get("chars") or [])
        bg_ok = "✅" if layers.get("bg") else "❌"
        await query.message.reply_text(
            f"📌 Layer အခြေအနေ — BG: {bg_ok} | Chars: {c_cnt}/3 | Scenes: {s_cnt}/3\n"
            "အခု `Title:`, `Caption:`, `Story:` စာသား ပို့လိုက်ပါ။"
        )
    elif action in ("scene1", "scene2", "scene3"):
        _PHOTO_UPLOAD_MODE[uid] = action
        await query.message.reply_text(f"🎬 **{action.upper()}** အတွက် ပုံတစ်ပုံ ပို့ပေးပါ။", parse_mode="Markdown")
    elif action == "bg":
        _PHOTO_UPLOAD_MODE[uid] = "bg"
        await query.message.reply_text("🖼️ နောက်ခံပုံ (Background) တစ်ပုံ ပို့ပေးပါ။")
    elif action == "char":
        _PHOTO_UPLOAD_MODE[uid] = "char"
        cur_c = len(_get_user_layers(uid).get("chars") or [])
        await query.message.reply_text(f"🎭 ဇာတ်ကောင်ပုံ ပို့ပေးပါ (လက်ရှိ {cur_c}/3 ကောင် သိမ်းထားသည်)။")
    elif action == "clear":
        _PHOTO_UPLOAD_MODE.pop(uid, None)
        layers = _USER_LAYER_SETS.pop(uid, None) or {}
        if layers.get("bg"):
            Path(layers["bg"]).unlink(missing_ok=True)
        for cp in (layers.get("chars") or []):
            Path(cp).unlink(missing_ok=True)
        for sp in (layers.get("scenes") or {}).values():
            Path(sp).unlink(missing_ok=True)
        await query.message.reply_text("🧹 သိမ်းထားတဲ့ ပုံများအားလုံးကို ရှင်းလင်းလိုက်ပါပြီ။")


async def on_document_upload(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.message and update.message.document and update.effective_user:
        doc = update.message.document
        fname = (doc.file_name or "").lower()
        if fname.endswith(".png"):
            uid = update.effective_user.id
            mode = _PHOTO_UPLOAD_MODE.get(uid)
            LAYERS_DIR.mkdir(parents=True, exist_ok=True)
            tg_file = await doc.get_file()
            layers = _get_user_layers(uid)

            if mode in ("scene1", "scene2", "scene3"):
                s_idx = int(mode[-1]) - 1
                p = LAYERS_DIR / f"scene{s_idx + 1}_{uid}_{uuid.uuid4().hex[:6]}.png"
                await tg_file.download_to_drive(custom_path=str(p))
                layers["scenes"][s_idx] = str(p)
                _PHOTO_UPLOAD_MODE.pop(uid, None)
                await update.message.reply_text(f"✅ Scene {s_idx + 1} (PNG) သိမ်းပြီးပါပြီ။", reply_markup=_layer_menu_keyboard())
                return

            if mode == "bg":
                p = LAYERS_DIR / f"bg_{uid}_{uuid.uuid4().hex[:6]}.png"
                await tg_file.download_to_drive(custom_path=str(p))
                layers["bg"] = str(p)
                _PHOTO_UPLOAD_MODE.pop(uid, None)
                await update.message.reply_text("✅ Background (PNG) သိမ်းပြီးပါပြီ။", reply_markup=_layer_menu_keyboard())
                return

            if mode == "char":
                if len(layers["chars"]) >= 3:
                    await update.message.reply_text("⚠️ ဇာတ်ကောင် ၃ ကောင် ပြည့်ပြီးပါပြီ။", reply_markup=_layer_menu_keyboard())
                    return
                p = LAYERS_DIR / f"char_{uid}_{len(layers['chars'])}_{uuid.uuid4().hex[:6]}.png"
                await tg_file.download_to_drive(custom_path=str(p))
                layers["chars"].append(str(p))
                await update.message.reply_text(
                    f"✅ Character #{len(layers['chars'])} (PNG) သိမ်းပြီးပါပြီ။",
                    reply_markup=_layer_menu_keyboard(),
                )
                return

    handled = await handle_py_file_upload(update, context)
    if not handled and update.message:
        await update.message.reply_text("ပုံ (Photo/PNG)၊ Story စာသား သို့မဟုတ် `.py` admin ဖိုင်ကိုသာ လက်ခံပါတယ်။")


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
        await update.message.reply_text(f"✅ Scene {s_idx + 1} ပုံ သိမ်းပြီးပါပြီ။", reply_markup=_layer_menu_keyboard())
        return

    if mode == "bg":
        LAYERS_DIR.mkdir(parents=True, exist_ok=True)
        p = LAYERS_DIR / f"bg_{user_id}_{uuid.uuid4().hex[:6]}.jpg"
        await tg_file.download_to_drive(custom_path=str(p))
        _get_user_layers(user_id)["bg"] = str(p)
        _PHOTO_UPLOAD_MODE.pop(user_id, None)
        await update.message.reply_text("✅ Background ပုံ သိမ်းပြီးပါပြီ။", reply_markup=_layer_menu_keyboard())
        return

    if mode == "char":
        layers = _get_user_layers(user_id)
        if len(layers["chars"]) >= 3:
            await update.message.reply_text("⚠️ ဇာတ်ကောင် ၃ ကောင် အများဆုံး သိမ်းပြီးပါပြီ။", reply_markup=_layer_menu_keyboard())
            return
        LAYERS_DIR.mkdir(parents=True, exist_ok=True)
        p = LAYERS_DIR / f"char_{user_id}_{len(layers['chars'])}_{uuid.uuid4().hex[:6]}.jpg"
        await tg_file.download_to_drive(custom_path=str(p))
        layers["chars"].append(str(p))
        await update.message.reply_text(
            f"✅ Character #{len(layers['chars'])} သိမ်းပြီးပါပြီ။ နောက်တစ်ကောင် ဆက်ပို့နိုင်သလို Story စာသားလည်း ပို့နိုင်ပါတယ်။",
            reply_markup=_layer_menu_keyboard(),
        )
        return

    raw_caption = (update.message.caption or "").strip()
    REF_PHOTOS_DIR.mkdir(parents=True, exist_ok=True)
    ref_path = REF_PHOTOS_DIR / f"ref_{user_id}_{uuid.uuid4().hex[:8]}.jpg"
    await tg_file.download_to_drive(custom_path=str(ref_path))

    layers = _get_user_layers(user_id)
    if not layers.get("bg"):
        layers["bg"] = str(ref_path)

    if not raw_caption:
        await update.message.reply_text(
            "✅ ပုံ သိမ်းပြီးပါပြီ။ ခလုတ်နဲ့ ခွဲတင်လိုပါက `BG` / `Char` နှိပ်ပါ၊ ပြီးရင် Story စာသား ပို့ပါ။",
            reply_markup=_layer_menu_keyboard(),
        )
        return

    story_id, entry = await _create_story_draft_entry(
        user_id=user_id,
        raw_text=raw_caption,
        bg_path=str(layers.get("bg") or ""),
        char_paths=list(layers.get("chars") or []),
        scene_paths_map=dict(layers.get("scenes") or {}),
    )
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
            parsed = parse_user_story_input(raw_text)
            entry["script"]["narration"] = parsed["narration"]
            if re.search(r"^(?:title|ခေါင်းစဉ်)\s*:", raw_text, flags=re.IGNORECASE | re.MULTILINE):
                entry["script"]["title"] = parsed["title"]
            if re.search(r"^(?:caption|စာတန်း)\s*:", raw_text, flags=re.IGNORECASE | re.MULTILINE):
                entry["script"]["caption"] = parsed["caption"]
            entry["created_ts"] = time.time()
            store[editing_story_id] = entry
            _save_pending_stories(store)
            preview_txt, kb = _format_story_preview(editing_story_id, entry)
            await update.message.reply_text(preview_txt, reply_markup=kb, parse_mode="Markdown")
            return

    _PHOTO_UPLOAD_MODE.pop(user_id, None)
    layers = _get_user_layers(user_id)
    story_id, entry = await _create_story_draft_entry(
        user_id=user_id,
        raw_text=raw_text,
        bg_path=str(layers.get("bg") or ""),
        char_paths=list(layers.get("chars") or []),
        scene_paths_map=dict(layers.get("scenes") or {}),
    )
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
        await query.message.reply_text("ဒီ Story draft က သက်တမ်းကုန်သွားပါပြီ။ Script အသစ် ပြန်ပို့ပေးပါ။")
        return

    if action == "storyno":
        store.pop(story_id, None)
        _save_pending_stories(store)
        await query.message.reply_text("❌ Story draft ကို ပယ်ဖျက်လိုက်ပါပြီ။")
        return

    if action == "storyed":
        _PENDING_EDITS[query.from_user.id] = story_id
        await query.message.reply_text(
            "✏️ ပြင်လိုတဲ့ `Title:` / `Caption:` / `Story:` စာသားအသစ်ကို ရိုက်ပို့ပေးပါ။",
            parse_mode="Markdown",
        )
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
    app.add_handler(
        CallbackQueryHandler(
            handle_layer_cmd_callback,
            pattern=r"^lcmd:(scene1|scene2|scene3|bg|char|done|clear)$",
        )
    )
    app.add_handler(CallbackQueryHandler(handle_patch_callback, pattern=r"^patch(ok|no):"))
    app.add_handler(CallbackQueryHandler(handle_getfile_callback, pattern=r"^getfile:"))
    app.add_handler(CallbackQueryHandler(handle_story_callback, pattern=r"^story(go|ed|no):"))
    app.add_handler(MessageHandler(filters.Document.ALL, on_document_upload))
    app.add_handler(MessageHandler(filters.PHOTO, on_photo_message))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_topic_message))
    app.add_error_handler(error_handler)
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
