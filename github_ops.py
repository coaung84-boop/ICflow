import os
import re
import ast
import json
import time
import base64
import asyncio
from datetime import datetime
from zoneinfo import ZoneInfo
from urllib import request as urlrequest
from urllib.parse import urlencode
from urllib.error import HTTPError, URLError

MM_TZ = ZoneInfo("Asia/Yangon")

ADMIN_USER_ID_RAW = os.getenv("ADMIN_USER_ID", "").strip()
ADMIN_USER_ID = int(ADMIN_USER_ID_RAW) if ADMIN_USER_ID_RAW.isdigit() else 0

GITHUB_TOKEN = os.getenv("GITHUB_TOKEN", "").strip()
GITHUB_REPO = os.getenv("GITHUB_REPO", "").strip()
GITHUB_BRANCH = os.getenv("GITHUB_BRANCH", "main").strip() or "main"

ALLOWED_GITHUB_FILES = {
    "ICflow_bot.py",
    "github_ops.py",
    "github_ops_part1.py",
    "github_ops_part2.py",
    "requirements.txt",
    "asset_storage.py",
    "motion_director.py",
    "expression_gen.py",
    "video_engine.py",
}

_PENDING_DEPLOY_FILE = "/tmp/icflow_pending_deploy.json"


def is_admin(user_id: int | None) -> bool:
    return bool(ADMIN_USER_ID and user_id == ADMIN_USER_ID)


def _github_headers() -> dict[str, str]:
    return {
        "Authorization": f"Bearer {GITHUB_TOKEN}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "ICflowGitHubOps/1.0",
    }


def normalize_target_filename(raw_name: str) -> str:
    cleaned = (raw_name or "").strip().strip("`").lstrip("/")
    if not cleaned:
        return "ICflow_bot.py"
    if cleaned.lower() in {"icflow_bot", "bot"}:
        return "ICflow_bot.py"
    if not cleaned.endswith(".py") and f"{cleaned}.py" in ALLOWED_GITHUB_FILES:
        return f"{cleaned}.py"
    return cleaned


def normalize_python_whitespace(code_text: str) -> str:
    cleaned = code_text.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = re.sub(r"[\u00a0\u200b\u200c\u200d\ufeff]", " ", cleaned)
    lines = []
    for ln in cleaned.split("\n"):
        stripped_leading = ln.lstrip("\t")
        tab_cnt = len(ln) - len(stripped_leading)
        fixed_ln = ("    " * tab_cnt) + stripped_leading
        lines.append(fixed_ln.rstrip())
    return "\n".join(lines) + ("\n" if cleaned.endswith("\n") else "")


def validate_python_syntax(code_text: str) -> tuple[bool, str, str]:
    normalized = normalize_python_whitespace(code_text)
    try:
        ast.parse(normalized)
        return True, normalized, ""
    except SyntaxError as se:
        return False, normalized, f"Syntax error — line {se.lineno}: {se.msg}"


def _http_json(
    method: str,
    url: str,
    payload: dict | None = None,
    params: dict | None = None,
    timeout: int = 15,
) -> tuple[int, dict | str]:
    full_url = f"{url}?{urlencode(params)}" if params else url
    data_bytes = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = _github_headers()
    if data_bytes is not None:
        headers["Content-Type"] = "application/json"

    req = urlrequest.Request(full_url, data=data_bytes, headers=headers, method=method)
    try:
        with urlrequest.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else {}
    except HTTPError as he:
        err_body = he.read().decode("utf-8", errors="replace")
        return he.code, err_body


def get_github_file(file_path: str, branch: str | None = None) -> dict:
    clean_path = normalize_target_filename(file_path)
    if not GITHUB_TOKEN or not GITHUB_REPO:
        return {"ok": False, "error": "GITHUB_TOKEN သို့မဟုတ် GITHUB_REPO မသတ်မှတ်ရသေးပါ"}
    if clean_path not in ALLOWED_GITHUB_FILES:
        return {
            "ok": False,
            "error": f"'{clean_path}' ကို ခွင့်ပြုထားသော ဖိုင်စာရင်းထဲ ထည့်မထားပါ ({', '.join(sorted(ALLOWED_GITHUB_FILES))})",
        }

    ref = branch or GITHUB_BRANCH
    url = f"https://api.github.com/repos/{GITHUB_REPO}/contents/{clean_path}"
    try:
        status, data = _http_json("GET", url, params={"ref": ref}, timeout=12)
        if status == 404:
            return {"ok": True, "path": clean_path, "sha": None, "content": "", "is_new": True}
        if status != 200 or not isinstance(data, dict):
            return {"ok": False, "error": f"GitHub read failed ({status}): {str(data)[:180]}"}
        raw_b64 = (data.get("content") or "").replace("\n", "")
        content_str = base64.b64decode(raw_b64).decode("utf-8") if raw_b64 else ""
        return {"ok": True, "path": clean_path, "sha": data.get("sha"), "content": content_str, "is_new": False}
    except (URLError, TimeoutError, Exception) as e:
        return {"ok": False, "error": f"GitHub read error: {type(e).__name__}: {str(e)[:150]}"}


def save_pending_deploy_info(file_path: str, commit_sha: str) -> None:
    try:
        payload = {
            "file_path": file_path,
            "commit": commit_sha,
            "pushed_ts": time.time(),
            "pushed_at": datetime.now(MM_TZ).strftime("%Y-%m-%d %H:%M MMT"),
            "fail_notified": False,
        }
        with open(_PENDING_DEPLOY_FILE, "w", encoding="utf-8") as f:
            json.dump(payload, f)
    except Exception as e:
        print(f"Pending deploy save error: {e}", flush=True)


def upsert_github_file(
    file_path: str,
    new_content: str,
    commit_message: str = "Update file via ICflow",
    branch: str | None = None,
) -> dict:
    clean_path = normalize_target_filename(file_path)
    if not GITHUB_TOKEN or not GITHUB_REPO:
        return {"ok": False, "error": "GITHUB_TOKEN သို့မဟုတ် GITHUB_REPO မသတ်မှတ်ရသေးပါ"}
    if clean_path not in ALLOWED_GITHUB_FILES:
        return {"ok": False, "error": f"'{clean_path}' ကို ခွင့်ပြုထားသော ဖိုင်စာရင်းထဲ ထည့်မထားပါ"}

    if clean_path.endswith(".py"):
        ok_syn, valid_code, syn_err = validate_python_syntax(new_content)
        if not ok_syn:
            return {"ok": False, "error": f"Python {syn_err}"}
        new_content = valid_code
    else:
        new_content = normalize_python_whitespace(new_content)

    ref = branch or GITHUB_BRANCH
    existing = get_github_file(clean_path, branch=ref)
    if not existing.get("ok"):
        return existing
    sha = existing.get("sha")

    url = f"https://api.github.com/repos/{GITHUB_REPO}/contents/{clean_path}"
    encoded = base64.b64encode(new_content.encode("utf-8")).decode("ascii")
    payload: dict = {
        "message": (commit_message or f"Update {clean_path}")[:120],
        "content": encoded,
        "branch": ref,
    }
    if sha:
        payload["sha"] = sha

    try:
        status, res_json = _http_json("PUT", url, payload=payload, timeout=15)
        if status not in (200, 201) or not isinstance(res_json, dict):
            return {"ok": False, "error": f"GitHub commit failed ({status}): {str(res_json)[:180]}"}
        commit_sha = ((res_json.get("commit") or {}).get("sha") or "")[:7]
        save_pending_deploy_info(clean_path, commit_sha)
        return {"ok": True, "path": clean_path, "commit": commit_sha, "branch": ref}
    except (URLError, TimeoutError, Exception) as e:
        return {"ok": False, "error": f"GitHub commit error: {type(e).__name__}: {str(e)[:150]}"}


def parse_full_file_patch(raw_body: str) -> str | None:
    if not raw_body:
        return None
    full_pattern = re.compile(
        r"<<<<<<< (?:FULL_FILE|REPLACE_ALL)\s*\r?\n(?:.*?\r?\n=======\s*\r?\n)?(.*?)\r?\n>>>>>>> REPLACE",
        re.DOTALL,
    )
    m = full_pattern.search(raw_body)
    if m:
        return m.group(1)
    return None


def parse_patch_hunks(raw_body: str) -> list[tuple[str, str]]:
    if not raw_body:
        return []

    hunks: list[tuple[str, str]] = []

    if "<<<<<<< SEARCH" in raw_body and "=======" in raw_body and ">>>>>>> REPLACE" in raw_body:
        pattern = re.compile(
            r"<<<<<<< SEARCH\s*\r?\n(.*?)\r?\n=======\s*\r?\n(.*?)\r?\n>>>>>>> REPLACE",
            re.DOTALL,
        )
        for m in pattern.finditer(raw_body):
            old_b = m.group(1).strip("\r\n")
            new_b = m.group(2).strip("\r\n")
            if old_b:
                hunks.append((old_b, new_b))
        if hunks:
            return hunks

    if "<<<OLD>>>" in raw_body and "<<<NEW>>>" in raw_body:
        chunks = raw_body.split("<<<OLD>>>")
        for part in chunks[1:]:
            if "<<<NEW>>>" not in part:
                continue
            old_raw, new_raw = part.split("<<<NEW>>>", 1)
            old_clean = old_raw.strip("\r\n")
            new_clean = new_raw.strip("\r\n")
            if old_clean:
                hunks.append((old_clean, new_clean))

    return hunks


def _align_new_block_indent(matched_old_block: str, new_block: str) -> str:
    old_lines = matched_old_block.splitlines()
    new_lines = new_block.splitlines()
    if not old_lines or not new_lines:
        return new_block

    first_old = old_lines[0]
    target_indent_len = len(first_old) - len(first_old.lstrip(" "))
    target_indent = " " * max(0, target_indent_len)

    non_empty = [ln for ln in new_lines if ln.strip()]
    if not non_empty:
        return "\n".join(["" for _ in new_lines])

    min_new_indent = min((len(ln) - len(ln.lstrip(" ")) for ln in non_empty), default=0)
    aligned = []
    for ln in new_lines:
        if not ln.strip():
            aligned.append("")
        else:
            cur_ind = len(ln) - len(ln.lstrip(" "))
            rel_extra = max(0, cur_ind - min_new_indent)
            aligned.append(target_indent + (" " * rel_extra) + ln.lstrip(" "))
    return "\n".join(aligned)


def _find_matching_block_in_text(source_text: str, old_block: str) -> tuple[str | None, str]:
    src_norm = source_text.replace("\r\n", "\n")
    old_norm = old_block.replace("\r\n", "\n")

    if not old_norm.strip():
        return None, "အစားထိုးမယ့် မူရင်းစာသား (OLD/SEARCH) လိုအပ်ပါတယ်"

    exact_cnt = src_norm.count(old_norm)
    if exact_cnt == 1:
        return old_norm, ""
    if exact_cnt > 1:
        return None, f"တူညီနေတဲ့ စာသား {exact_cnt} နေရာ တွေ့နေပါတယ်၊ ပိုတိကျအောင် ထည့်ပေးပါ"

    old_lines = [ln.strip() for ln in old_norm.splitlines()]
    while old_lines and old_lines[0] == "":
        old_lines.pop(0)
    while old_lines and old_lines[-1] == "":
        old_lines.pop()

    src_lines = src_norm.splitlines()
    if not old_lines or len(src_lines) < len(old_lines):
        return None, "အစားထိုးမယ့် မူရင်းစာသားကို ဖိုင်ထဲမှာ မတွေ့ပါဘူး"

    candidates: list[str] = []
    n_old = len(old_lines)
    for i in range(len(src_lines) - n_old + 1):
        win = src_lines[i:i + n_old]
        if [w.strip() for w in win] == old_lines:
            candidates.append("\n".join(win))

    if len(candidates) == 1:
        return candidates[0], ""
    if len(candidates) > 1:
        return None, f"Line-level မှာ တူညီနေတဲ့ စာသား {len(candidates)} နေရာ တွေ့နေပါတယ်၊ ပိုရှည်ပြီး တိကျတဲ့ line များ ထည့်ပေးပါ"

    return None, "အစားထိုးမယ့် မူရင်းစာသားကို ဖိုင်ထဲမှာ မတွေ့ပါဘူး"


def apply_hunks_to_source(source_text: str, hunks: list[tuple[str, str]]) -> tuple[bool, str, str]:
    cur_text = normalize_python_whitespace(source_text)
    for idx, (old_b, new_b) in enumerate(hunks, start=1):
        old_clean = normalize_python_whitespace(old_b).strip("\n")
        new_clean = normalize_python_whitespace(new_b).strip("\n")
        matched_old, err = _find_matching_block_in_text(cur_text, old_clean)
        if not matched_old:
            return False, cur_text, f"Hunk #{idx}: {err}"
        aligned_new = _align_new_block_indent(matched_old, new_clean)
        cur_text = cur_text.replace(matched_old, aligned_new, 1)
    return True, normalize_python_whitespace(cur_text), ""


def _read_pending_deploy_info() -> dict | None:
    if not os.path.exists(_PENDING_DEPLOY_FILE):
        return None
    try:
        with open(_PENDING_DEPLOY_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _clear_pending_deploy_info() -> None:
    try:
        if os.path.exists(_PENDING_DEPLOY_FILE):
            os.remove(_PENDING_DEPLOY_FILE)
    except Exception:
        pass


async def deploy_watchdog_loop(application) -> None:
    while True:
        try:
            info = _read_pending_deploy_info()
            if ADMIN_USER_ID and info and not info.get("fail_notified"):
                pushed_ts = float(info.get("pushed_ts") or 0)
                if pushed_ts > 0 and (time.time() - pushed_ts) >= 210:
                    info["fail_notified"] = True
                    try:
                        with open(_PENDING_DEPLOY_FILE, "w", encoding="utf-8") as f:
                            json.dump(info, f)
                    except Exception:
                        pass

                    f_path = info.get("file_path") or "code"
                    c_sha = info.get("commit") or ""
                    commit_part = f" (`{c_sha}`)" if c_sha else ""
                    now_str = datetime.now(MM_TZ).strftime("%Y-%m-%d %H:%M MMT")
                    await application.bot.send_message(
                        chat_id=ADMIN_USER_ID,
                        text=(
                            "⚠️ Render Deploy Fail / မတက်သေးပါ!\n"
                            f"• File: `{f_path}`{commit_part}\n"
                            f"• Pushed: {info.get('pushed_at') or '-'}\n"
                            f"• Checked: {now_str}\n"
                            "Render Logs ကို စစ်ကြည့်ပေးပါဦး။"
                        ),
                    )
        except Exception as e:
            print(f"Deploy watchdog error: {e}", flush=True)

        await asyncio.sleep(25)


async def notify_render_deploy_if_pending(application) -> None:
    if not ADMIN_USER_ID:
        return
    info = _read_pending_deploy_info()
    _clear_pending_deploy_info()
    now_str = datetime.now(MM_TZ).strftime("%Y-%m-%d %H:%M MMT")
    detail = ""
    if info and info.get("file_path"):
        sha_part = f" (`{info.get('commit')}`)" if info.get("commit") else ""
        detail = f"\n• Last push: `{info.get('file_path')}`{sha_part}"

    for attempt in range(2):
        try:
            await application.bot.send_message(
                chat_id=ADMIN_USER_ID,
                text=f"🚀 ICflow Render ပေါ်မှာ Auto-Deploy ပြီးစီးပြီး Online ဖြစ်သွားပါပြီ ({now_str}){detail}",
            )
            return
        except Exception as e:
            print(f"Deploy notify attempt {attempt + 1} error: {e}", flush=True)
            if attempt == 0:
                await asyncio.sleep(1.5)
import io
import uuid
import time
import asyncio
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ContextTypes

from github_ops_part1 import (
    ALLOWED_GITHUB_FILES,
    GITHUB_BRANCH,
    apply_hunks_to_source,
    deploy_watchdog_loop,
    get_github_file,
    is_admin,
    normalize_python_whitespace,
    normalize_target_filename,
    notify_render_deploy_if_pending,
    parse_full_file_patch,
    parse_patch_hunks,
    upsert_github_file,
    validate_python_syntax,
)

_PENDING_PATCHES: dict[str, dict] = {}
_PENDING_GETFILES: dict[str, str] = {}

# Backward-compatible alias for existing bot imports
_deploy_watchdog_loop = deploy_watchdog_loop


async def handle_patch_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not is_admin(update.effective_user.id if update.effective_user else None):
        return

    raw_msg = normalize_python_whitespace(update.message.text or "")
    body = raw_msg.split(None, 1)[1] if len(raw_msg.split(None, 1)) > 1 else ""
    if not body.strip():
        await update.message.reply_text(
            "Patch အသုံးပြုပုံ:\n"
            "1) Partial hunk:\n"
            "/patch video_engine.py | update bg crop\n"
            "<<<<<<< SEARCH\nမူရင်း code\n=======\nအသစ်ပြင်မယ့် code\n>>>>>>> REPLACE\n\n"
            "2) Full file replace:\n"
            "/patch asset_storage.py | full file\n"
            "<<<<<<< FULL_FILE\n"
            "=======\n"
            "ဖိုင်တစ်ခုလုံး code\n"
            ">>>>>>> REPLACE"
        )
        return

    first_line = body.splitlines()[0].strip()
    header_parts = [x.strip() for x in first_line.split("|", 1)]
    target_file = normalize_target_filename(header_parts[0])
    commit_msg = header_parts[1] if len(header_parts) > 1 and header_parts[1] else f"Patch {target_file}"
    patch_body = body.split("\n", 1)[1] if "\n" in body else ""

    cur_file = await asyncio.to_thread(get_github_file, target_file, GITHUB_BRANCH)
    if not cur_file.get("ok"):
        await update.message.reply_text(f"❌ {cur_file.get('error')}")
        return

    full_code = parse_full_file_patch(patch_body)
    if full_code is not None:
        preview_full = normalize_python_whitespace(full_code)
        hunk_label = "Full File"
        old_chars = len(cur_file.get("content") or "")
        new_chars = len(preview_full)
    else:
        hunks = parse_patch_hunks(patch_body)
        if not hunks:
            await update.message.reply_text("❌ FULL_FILE သို့မဟုတ် SEARCH / REPLACE block ကို မှန်ကန်စွာ ထည့်ပေးပါ")
            return
        ok_apply, preview_full, apply_err = apply_hunks_to_source(cur_file.get("content") or "", hunks)
        if not ok_apply:
            await update.message.reply_text(f"❌ {apply_err}")
            return
        hunk_label = f"{len(hunks)} ခု"
        old_chars = sum(len(o) for o, _ in hunks)
        new_chars = sum(len(n) for _, n in hunks)

    if target_file.endswith(".py"):
        ok_syn, valid_full, syn_err = validate_python_syntax(preview_full)
        if not ok_syn:
            await update.message.reply_text(f"❌ Python {syn_err}")
            return
        preview_full = valid_full

    req_id = uuid.uuid4().hex[:10]
    _PENDING_PATCHES[req_id] = {
        "file_path": target_file,
        "updated_content": preview_full,
        "commit_message": commit_msg,
        "branch": GITHUB_BRANCH,
        "created_ts": time.time(),
    }

    preview_msg = (
        f"⚠️ GitHub Patch အတည်ပြုချက် လိုအပ်ပါတယ်\n"
        f"• File: `{target_file}` (`{GITHUB_BRANCH}`)\n"
        f"• Commit: `{commit_msg}`\n"
        f"• Mode: {hunk_label} | OLD: {old_chars} chars → NEW: {new_chars} chars"
    )
    kb = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("✅ Confirm & Push", callback_data=f"patchok:{req_id}"),
            InlineKeyboardButton("❌ Cancel", callback_data=f"patchno:{req_id}"),
        ]
    ])
    await update.message.reply_text(preview_msg, reply_markup=kb)


async def handle_patch_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.from_user:
        return
    if not is_admin(query.from_user.id):
        await query.answer("Unauthorized.", show_alert=True)
        return

    await query.answer()
    data = query.data or ""
    if ":" not in data:
        return

    action_key, req_id = data.split(":", 1)
    pending = _PENDING_PATCHES.pop(req_id, None)
    try:
        await query.edit_message_reply_markup(reply_markup=None)
    except Exception:
        pass

    if not pending:
        await query.message.reply_text("ဒီ Patch request က သက်တမ်းကုန်သွားပါပြီ (သို့မဟုတ်) ပြီးသွားပါပြီ")
        return

    if (time.time() - float(pending.get("created_ts") or 0)) > 900:
        await query.message.reply_text("⏰ ၁၅ မိနစ်ကျော်သွားလို့ ဒီ Patch request ကို ပယ်ဖျက်လိုက်ပါပြီ")
        return

    if action_key == "patchno":
        await query.message.reply_text(f"❌ `{pending.get('file_path')}` patch ကို ပယ်ဖျက်လိုက်ပါပြီ")
        return

    await context.bot.send_chat_action(chat_id=query.message.chat_id, action="typing")
    res = await asyncio.to_thread(
        upsert_github_file,
        pending["file_path"],
        pending["updated_content"],
        pending["commit_message"],
        pending["branch"],
    )
    if res.get("ok"):
        await query.message.reply_text(
            f"✅ `{res['path']}` ကို `{res['branch']}` ပေါ် push တင်ပြီးပါပြီ (`{res['commit']}`)\n"
            "Render deploy ပြီးရင် Success / Fail အသိပေးချက် ပြန်ပို့ပေးပါမယ်"
        )
    else:
        await query.message.reply_text(f"❌ Push မအောင်မြင်ပါ:\n{res.get('error')}")


async def getfile_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not is_admin(update.effective_user.id if update.effective_user else None):
        return

    raw_msg = update.message.text or ""
    arg = raw_msg.split(None, 1)[1].strip() if len(raw_msg.split(None, 1)) > 1 else ""
    if arg:
        target_file = normalize_target_filename(arg)
        res = await asyncio.to_thread(get_github_file, target_file, GITHUB_BRANCH)
        if not res.get("ok"):
            await update.message.reply_text(f"❌ {res.get('error')}")
            return
        bio = io.BytesIO((res.get("content") or "").encode("utf-8"))
        bio.name = target_file
        await update.message.reply_document(document=bio, filename=target_file, caption=f"📄 {target_file} ({GITHUB_BRANCH})")
        return

    req_id = uuid.uuid4().hex[:8]
    _PENDING_GETFILES[req_id] = GITHUB_BRANCH
    sorted_files = sorted(ALLOWED_GITHUB_FILES)
    rows = [
        [InlineKeyboardButton(f"📄 {fn}", callback_data=f"getfile:{req_id}:{fn}")]
        for fn in sorted_files
    ]
    await update.message.reply_text("ဆွဲချလိုသည့် ဖိုင်ကို ရွေးပါ:", reply_markup=InlineKeyboardMarkup(rows))


async def handle_getfile_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.from_user:
        return
    if not is_admin(query.from_user.id):
        await query.answer("Unauthorized.", show_alert=True)
        return

    await query.answer()
    parts = (query.data or "").split(":", 2)
    if len(parts) != 3:
        return
    _, req_id, fn = parts
    branch = _PENDING_GETFILES.get(req_id, GITHUB_BRANCH)
    res = await asyncio.to_thread(get_github_file, fn, branch)
    if not res.get("ok"):
        await query.message.reply_text(f"❌ {res.get('error')}")
        return

    bio = io.BytesIO((res.get("content") or "").encode("utf-8"))
    bio.name = fn
    await query.message.reply_document(document=bio, filename=fn, caption=f"📄 {fn} ({branch})")


async def handle_py_file_upload(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    msg = update.message
    if not msg or not msg.document:
        return False
    if not is_admin(update.effective_user.id if update.effective_user else None):
        return False

    file_name = (msg.document.file_name or "").strip()
    if not file_name.endswith(".py"):
        return False

    if file_name not in ALLOWED_GITHUB_FILES:
        await msg.reply_text(
            f"❌ '{file_name}' ကို ခွင့်ပြုထားသော ဖိုင်စာရင်းထဲ ထည့်မထားပါ ({', '.join(sorted(ALLOWED_GITHUB_FILES))})"
        )
        return True

    await context.bot.send_chat_action(chat_id=msg.chat_id, action="typing")
    try:
        tg_file = await msg.document.get_file()
        raw_bytes = bytes(await tg_file.download_as_bytearray())
        code_text = raw_bytes.decode("utf-8")
    except Exception as e:
        await msg.reply_text(f"❌ ဖိုင်ဖတ်ရာမှာ အဆင်မပြေ ဖြစ်သွားပါတယ်: {type(e).__name__}")
        return True

    commit_msg = (msg.caption or "").strip()[:120] or f"Upload {file_name} via ICflow"
    res = await asyncio.to_thread(upsert_github_file, file_name, code_text, commit_msg, GITHUB_BRANCH)
    if res.get("ok"):
        await msg.reply_text(
            f"✅ `{res['path']}` ကို `{res['branch']}` ပေါ် တင်ပြီးပါပြီ (`{res['commit']}`)\n"
            "Render deploy ပြီးရင် Success / Fail အသိပေးချက် ပြန်ပို့ပေးပါမယ်"
        )
    else:
        await msg.reply_text(f"❌ GitHub တင်ရာမှာ မအောင်မြင်ပါ:\n{res.get('error')}")
    return True

