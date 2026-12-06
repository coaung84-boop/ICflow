import os
import re
import json
from urllib import request as urlrequest

GROQ_API_KEY = os.getenv("GROQ_API_KEY", "").strip()
GROQ_BASE_URL = os.getenv("GROQ_BASE_URL", "https://api.groq.com/openai/v1/chat/completions").strip()
GROQ_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b").strip()

LLM_API_KEY = os.getenv("LLM_API_KEY", "").strip()
LLM_BASE_URL = os.getenv("LLM_BASE_URL", "https://openrouter.ai/api/v1/chat/completions").strip()
LLM_MODEL = os.getenv("LLM_MODEL", "openrouter/free").strip()

ALLOWED_EXPRESSIONS = ["happy", "angry", "crying_sad", "reconcile"]
ALLOWED_MOTIONS = ["cheerful_bounce", "clash_shake", "sad_sway", "reconcile_hop"]


def sanitize_burmese_text(text: str) -> str:
    t = re.sub(r"\s+", " ", text or "").strip()
    t = t.replace("“", "").replace("”", "").replace('"', "")
    t = t.replace("ခင်ဗျာ", "နော်")
    t = re.sub(r"\s+([။၊,.!?])", r"\1", t)
    t = re.sub(r"([။!?])([^\s])", r"\1 \2", t)
    return t.strip()


def clean_script_directions(raw_text: str) -> str:
    lines = []
    for ln in (raw_text or "").splitlines():
        s = ln.strip()
        if not s:
            continue
        if re.match(r"^\[?\d{1,2}:\d{2}\s*[-–—]\s*\d{1,2}:\d{2}\]?", s) and ("လေသံ" in s or len(s) < 65):
            continue
        lines.append(s)
    joined = " ".join(lines) if lines else (raw_text or "")
    return sanitize_burmese_text(joined)


def parse_user_story_input(raw_text: str) -> dict:
    txt = (raw_text or "").strip()
    title_val = ""
    caption_val = ""
    story_lines: list[str] = []
    mode = "story"

    for line in txt.splitlines():
        s = line.strip()
        m_title = re.match(r"^(?:title|ခေါင်းစဉ်)\s*:\s*(.*)$", s, flags=re.IGNORECASE)
        m_cap = re.match(r"^(?:caption|စာတန်း)\s*:\s*(.*)$", s, flags=re.IGNORECASE)
        m_story = re.match(r"^(?:story|script|narration|ဇာတ်လမ်း)\s*:\s*(.*)$", s, flags=re.IGNORECASE)

        if m_title:
            title_val = sanitize_burmese_text(m_title.group(1))
            mode = "title"
        elif m_cap:
            caption_val = sanitize_burmese_text(m_cap.group(1))
            mode = "caption"
        elif m_story:
            rest = m_story.group(1).strip()
            if rest:
                story_lines.append(rest)
            mode = "story"
        else:
            if mode == "title" and not title_val and s:
                title_val = sanitize_burmese_text(s)
            elif mode == "caption" and not caption_val and s:
                caption_val = sanitize_burmese_text(s)
            else:
                story_lines.append(line)

    narration = clean_script_directions("\n".join(story_lines))
    if not narration:
        narration = clean_script_directions(txt)

    if not title_val:
        first_sent = re.split(r"[။\.\!\?]", narration)[0].strip()
        title_val = sanitize_burmese_text(first_sent[:36] or "2D Story | Short")

    if not caption_val:
        caption_val = f"{title_val} — 2D ဇာတ်လမ်းတိုလေး။ #2DAnimation #Myanmar"

    return {
        "title": title_val,
        "narration": narration,
        "caption": caption_val,
        "topic": title_val,
    }


def is_eerie_topic(topic: str) -> bool:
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


def split_story_segments(text: str, parts_count: int = 3) -> list[str]:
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


def _fallback_directives(segments: list[str]) -> list[dict]:
    plan: list[dict] = []
    for idx, seg in enumerate(segments):
        if any(k in seg for k in ["ရန်ဖြစ်", "ဒေါသ", "ဆူးနဲ့", "ချလိုက်", "ထိုး", "စိတ်ဆိုး", "အော်"]):
            plan.append({"expression": "angry", "motion": "clash_shake"})
        elif any(k in seg for k in ["နာကျင်", "ငိုကြွေး", "ဝမ်းနည်း", "သနား", "ကြောက်", "ထိခိုက်"]):
            plan.append({"expression": "crying_sad", "motion": "sad_sway"})
        elif any(k in seg for k in ["တည့်", "ပြန်ချစ်", "ပျော်", "ဆုံးမ", "နွေးထွေး", "ပြုံး"]):
            plan.append({"expression": "reconcile", "motion": "reconcile_hop"})
        else:
            default_pairs = [
                {"expression": "happy", "motion": "cheerful_bounce"},
                {"expression": "angry", "motion": "clash_shake"},
                {"expression": "reconcile", "motion": "reconcile_hop"},
            ]
            plan.append(default_pairs[idx % len(default_pairs)])
    return plan


def _call_llm_json(prompt: str, system_msg: str) -> dict | None:
    providers: list[tuple[str, str, list[str], dict[str, str] | None]] = []
    if GROQ_API_KEY:
        g_models = [m for m in [GROQ_MODEL, "qwen/qwen3.8-27b", "openai/gpt-oss-120b", "openai/gpt-oss-20b"] if m]
        providers.append((GROQ_BASE_URL, GROQ_API_KEY, list(dict.fromkeys(g_models)), None))
    if LLM_API_KEY:
        o_models = [m for m in [LLM_MODEL, "openrouter/free"] if m]
        providers.append((
            LLM_BASE_URL,
            LLM_API_KEY,
            list(dict.fromkeys(o_models)),
            {"HTTP-Referer": "https://icflow.onrender.com", "X-Title": "ICflow"},
        ))

    for base_url, api_key, models, extra_h in providers:
        for model_name in models:
            payload = {
                "model": model_name,
                "messages": [
                    {"role": "system", "content": system_msg},
                    {"role": "user", "content": prompt},
                ],
                "temperature": 0.35,
            }
            headers = {
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
                "User-Agent": "ICflowBot/1.0",
            }
            if extra_h:
                headers.update(extra_h)
            try:
                req = urlrequest.Request(
                    base_url,
                    data=json.dumps(payload).encode("utf-8"),
                    headers=headers,
                    method="POST",
                )
                with urlrequest.urlopen(req, timeout=20) as resp:
                    raw = resp.read().decode("utf-8")
                parsed = json.loads(raw)
                content = parsed["choices"][0]["message"]["content"].strip()
                content = re.sub(r"^```(?:json)?\s*|\s*```$", "", content, flags=re.IGNORECASE).strip()
                data = json.loads(content)
                if isinstance(data, dict):
                    print(f"[AI DIRECTIVE OK] model={model_name}", flush=True)
                    return data
            except Exception as e:
                print(f"[AI CALL SKIP] model={model_name} err={type(e).__name__}: {e}", flush=True)
    return None


def plan_scene_directives_sync(segments: list[str]) -> list[dict]:
    fallback = _fallback_directives(segments)
    if not (GROQ_API_KEY or LLM_API_KEY) or not segments:
        return fallback

    prompt = (
        "အောက်ပါ ဇာတ်လမ်းအပိုင်း (၃ ပိုင်း) ရဲ့ sense အလိုက် ဇာတ်ကောင်မျက်နှာအမူအရာ (expression) နဲ့ "
        "လှုပ်ရှားမှု (motion) ကို ရွေးပေးပါ။\n"
        f"expression ရွေးချယ်စရာ: {ALLOWED_EXPRESSIONS}\n"
        f"motion ရွေးချယ်စရာ: {ALLOWED_MOTIONS}\n"
        f"Segments: {json.dumps(segments, ensure_ascii=False)}\n"
        'JSON format ဖြင့်သာ ပြန်ပါ: {"scenes": [{"expression": "...", "motion": "..."}, ...]}'
    )
    data = _call_llm_json(
        prompt,
        "You are a 2D animation director. Choose matching expression and motion for each story segment. Output ONLY valid JSON.",
    )
    if data and isinstance(data.get("scenes"), list):
        result: list[dict] = []
        for idx in range(len(segments)):
            item = data["scenes"][idx] if idx < len(data["scenes"]) and isinstance(data["scenes"][idx], dict) else {}
            expr = str(item.get("expression") or fallback[idx]["expression"]).strip()
            mot = str(item.get("motion") or fallback[idx]["motion"]).strip()
            result.append({
                "expression": expr if expr in ALLOWED_EXPRESSIONS else fallback[idx]["expression"],
                "motion": mot if mot in ALLOWED_MOTIONS else fallback[idx]["motion"],
            })
        return result
    return fallback
