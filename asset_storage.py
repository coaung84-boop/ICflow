import os
import hashlib
from pathlib import Path
from urllib import request as urlrequest

SUPABASE_URL = os.getenv("SUPABASE_URL", "").strip().rstrip("/")
SUPABASE_KEY = (
    os.getenv("SUPABASE_SERVICE_ROLE_KEY", "").strip()
    or os.getenv("SUPABASE_ANON_KEY", "").strip()
)
SUPABASE_BUCKET = os.getenv("SUPABASE_BUCKET", "icflow-assets").strip()

EXPR_CACHE_DIR = Path("/tmp/icflow_expr_cache")


def file_sha256_prefix(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()[:12]


def supabase_enabled() -> bool:
    return bool(SUPABASE_URL and SUPABASE_KEY and SUPABASE_BUCKET)


def supabase_object_url(object_path: str) -> str:
    clean_obj = object_path.lstrip("/")
    return f"{SUPABASE_URL}/storage/v1/object/{SUPABASE_BUCKET}/{clean_obj}"


def download_from_storage(object_path: str, dest_path: Path) -> bool:
    if not supabase_enabled():
        return False
    url = supabase_object_url(object_path)
    headers = {
        "Authorization": f"Bearer {SUPABASE_KEY}",
        "apikey": SUPABASE_KEY,
        "User-Agent": "ICflowBot/1.0",
    }
    try:
        req = urlrequest.Request(url, headers=headers, method="GET")
        with urlrequest.urlopen(req, timeout=20) as resp:
            data = resp.read()
        if len(data) > 200:
            dest_path.parent.mkdir(parents=True, exist_ok=True)
            dest_path.write_bytes(data)
            print(f"[SUPABASE HIT] {object_path}", flush=True)
            return True
    except Exception:
        return False
    return False


def upload_to_storage(object_path: str, src_path: Path, content_type: str = "image/png") -> bool:
    if not supabase_enabled() or not src_path.exists():
        return False
    url = supabase_object_url(object_path)
    headers = {
        "Authorization": f"Bearer {SUPABASE_KEY}",
        "apikey": SUPABASE_KEY,
        "Content-Type": content_type,
        "x-upsert": "true",
        "User-Agent": "ICflowBot/1.0",
    }
    try:
        raw_bytes = src_path.read_bytes()
        req = urlrequest.Request(url, data=raw_bytes, headers=headers, method="PUT")
        with urlrequest.urlopen(req, timeout=25) as resp:
            if 200 <= resp.status < 300:
                print(f"[SUPABASE UPLOAD OK] {object_path}", flush=True)
                return True
    except Exception as e:
        print(f"[SUPABASE UPLOAD SKIP] {object_path} err={type(e).__name__}: {e}", flush=True)
    return False
