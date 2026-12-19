"""Unsplash 사진 검색·다운로드 추적 (키는 서버에서만 사용)

- Vercel: 이 파일이 서버리스 함수로 동작합니다 (/api/photos, /api/photos/config, /api/photos/track).
  키는 Vercel 프로젝트의 Environment Variables 에 UNSPLASH_ACCESS_KEY 로 넣습니다.
- 로컬: server.py 가 이 파일의 함수를 그대로 가져다 씁니다. 키는 .env 에서 읽습니다.

같은 단어를 다시 검색하지 않도록
  1) 서버 캐시 (로컬: data/unsplash_cache.json, Vercel: /tmp)
  2) Vercel CDN 캐시 (성공한 검색 응답에 s-maxage) 를 사용합니다.
"""
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = ROOT / ".env"
ON_VERCEL = bool(os.environ.get("VERCEL"))
CACHE_FILE = (Path("/tmp") if ON_VERCEL else ROOT / "data") / "unsplash_cache.json"
API = "https://api.unsplash.com"

# 50단어 모두 연결.  단어 → Unsplash 검색어 (사진으로 잘 표현되는 말로 바꿔 둠)
PHOTO_WORDS = {
    # 회의
    "agenda": "meeting agenda",
    "consensus": "team agreement handshake",
    "brainstorm": "brainstorming sticky notes",
    "collaborate": "team collaboration office",
    "stakeholder": "business stakeholders meeting",
    "minutes": "taking meeting notes",
    "wrap up": "end of business meeting",
    "tentative": "pencil calendar planning",
    "postpone": "calendar delay",
    "reschedule": "calendar schedule change",
    # 이메일
    "attachment": "email attachment paperclip",
    "follow up": "writing follow up email",
    "regarding": "business letter writing",
    "clarify": "explaining question office",
    "confidential": "confidential document",
    "acknowledge": "email inbox laptop",
    "inquiry": "customer service inquiry",
    "cc": "sending email laptop",
    "at your earliest convenience": "urgent email reply",
    "approve": "approved stamp",
    # 재무
    "budget": "budget planning",
    "revenue": "revenue growth chart",
    "profit": "profit money growth",
    "expense": "expense receipts",
    "invoice": "invoice paper",
    "reimburse": "receipt reimbursement",
    "quarterly": "quarterly report charts",
    "forecast": "business forecast chart",
    "allocate": "resource allocation planning",
    "negotiate": "business negotiation",
    "contract": "contract signing",
    "procurement": "warehouse purchasing",
    # 프로젝트
    "deadline": "deadline calendar",
    "milestone": "project milestone celebration",
    "deliverable": "project deliverables documents",
    "implement": "implementing new system",
    "feasible": "feasibility study planning",
    "prioritize": "priority to do list",
    "streamline": "streamlined workflow",
    "leverage": "data analytics dashboard",
    "outsource": "remote team outsourcing",
    "benchmark": "benchmark performance measuring",
    "objective": "target goal dartboard",
    "compliance": "compliance checklist",
    # 인사
    "delegate": "manager delegating tasks",
    "promotion": "career promotion",
    "performance review": "performance review meeting",
    "onboarding": "new employee onboarding",
    "resign": "resignation letter",
    "headquarters": "corporate headquarters building",
}
PER_PAGE = 6
RATE_LIMIT_PAUSE = 15 * 60          # 한도 초과 후 API 재호출을 쉬는 시간(초)
CDN_CACHE = "public, max-age=3600, s-maxage=604800, stale-while-revalidate=86400"

_lock = threading.Lock()
_blocked_until = 0.0


# ---------- 설정 ----------
def _read_env():
    env = {}
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def setting(name, default=""):
    # .env 를 매번 읽으므로 키를 넣은 뒤 서버를 다시 켜지 않아도 됩니다.
    return os.environ.get(name) or _read_env().get(name) or default


def access_key():
    return setting("UNSPLASH_ACCESS_KEY")


def utm(url):
    app = setting("UNSPLASH_APP_NAME", "bizword50")
    parts = urllib.parse.urlsplit(url)
    q = urllib.parse.parse_qsl(parts.query) + [("utm_source", app), ("utm_medium", "referral")]
    return urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(q)))


def config():
    return 200, {"enabled": bool(access_key()), "words": list(PHOTO_WORDS)}


# ---------- 캐시 ----------
def _load_cache():
    try:
        return json.loads(CACHE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"words": {}}


def _save_cache(cache):
    try:
        CACHE_FILE.parent.mkdir(exist_ok=True)
        tmp = CACHE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(cache, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(CACHE_FILE)
    except OSError:
        pass  # 캐시 저장 실패는 검색 결과에 영향 없음


# ---------- Unsplash 호출 ----------
class ApiError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code  # rate_limited | auth | failed


def _call(url, key):
    req = urllib.request.Request(url, headers={
        "Authorization": f"Client-ID {key}",
        "Accept-Version": "v1",
    })
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.load(r), r.headers.get("X-Ratelimit-Remaining")
    except urllib.error.HTTPError as e:
        body = e.read(500).decode("utf-8", "ignore").lower()
        if e.code == 429 or (e.code == 403 and (
                "rate limit" in body or e.headers.get("X-Ratelimit-Remaining") == "0")):
            raise ApiError("rate_limited")
        if e.code == 401:
            raise ApiError("auth")
        raise ApiError("failed")
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        raise ApiError("failed")


def _public(word, entry):
    """브라우저로 보낼 값 (키는 포함되지 않음)."""
    return {
        "word": word,
        "unsplash": utm("https://unsplash.com/"),
        "photos": [
            {**p, "user": {**p["user"], "link": utm(p["user"]["link"])},
             "dl": entry["downloads"].get(p["id"], "")}
            for p in entry["photos"]
        ],
    }


def get_photos(word):
    """(HTTP 상태, JSON) 반환. 캐시가 있으면 API를 부르지 않습니다."""
    global _blocked_until
    if word not in PHOTO_WORDS:
        return 404, {"error": "not_enabled"}
    with _lock:  # 같은 단어가 동시에 두 번 검색되지 않도록 직렬화
        cache = _load_cache()
        if word in cache["words"]:
            return 200, _public(word, cache["words"][word])
        key = access_key()
        if not key:
            return 503, {"error": "no_key"}
        if time.time() < _blocked_until:
            return 429, {"error": "rate_limited"}
        query = urllib.parse.urlencode({
            "query": PHOTO_WORDS[word], "per_page": PER_PAGE,
            "orientation": "landscape", "content_filter": "high",
        })
        try:
            data, remaining = _call(f"{API}/search/photos?{query}", key)
        except ApiError as e:
            if e.code == "rate_limited":
                _blocked_until = time.time() + RATE_LIMIT_PAUSE
                return 429, {"error": "rate_limited"}
            return 502, {"error": e.code}
        if remaining == "0":
            _blocked_until = time.time() + RATE_LIMIT_PAUSE

        photos, downloads = [], {}
        for p in data.get("results", []):
            try:
                photos.append({
                    "id": p["id"],
                    "alt": p.get("alt_description") or p.get("description") or "",
                    "color": p.get("color"),
                    "urls": {"small": p["urls"]["small"], "regular": p["urls"]["regular"]},
                    "user": {"name": p["user"]["name"], "link": p["user"]["links"]["html"]},
                })
                downloads[p["id"]] = p["links"]["download_location"]
            except (KeyError, TypeError):
                continue
        entry = {"query": PHOTO_WORDS[word], "fetched": int(time.time()),
                 "photos": photos, "downloads": downloads}
        cache["words"][word] = entry
        _save_cache(cache)
        return 200, _public(word, entry)


def _valid_location(url, photo_id):
    """Unsplash 다운로드 추적 주소만 허용 (다른 곳으로 키가 나가지 않게)."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", photo_id or ""):
        return False
    u = urllib.parse.urlsplit(url or "")
    return (u.scheme == "https" and u.netloc == "api.unsplash.com"
            and u.path == f"/photos/{photo_id}/download")


def track_download(word, photo_id, location=""):
    """사용자가 사진을 골랐을 때 download_location 을 호출합니다 (Unsplash 지침)."""
    if word not in PHOTO_WORDS:
        return 404, {"error": "not_enabled"}
    with _lock:
        entry = _load_cache()["words"].get(word)
    # 서버 캐시에 있으면 그 값을, 없으면(Vercel 다른 인스턴스) 검증한 브라우저 값을 사용
    location = (entry and entry["downloads"].get(photo_id)) or location
    if not _valid_location(location, photo_id):
        return 400, {"error": "bad_location"}
    key = access_key()
    if not key:
        return 503, {"error": "no_key"}
    try:
        _call(location, key)
    except ApiError as e:
        return (429 if e.code == "rate_limited" else 502), {"error": e.code}
    return 200, {"ok": True}


def route(method, path, query, body_bytes):
    """(상태, JSON, Cache-Control) — 로컬 서버와 Vercel 함수가 함께 사용."""
    params = urllib.parse.parse_qs(query)
    action = params.get("action", [""])[0]
    if path.endswith("/config"):
        action = "config"
    elif path.endswith("/track"):
        action = "track"

    if method == "GET" and action == "config":
        return (*config(), "no-store")
    if method == "GET" and not action:
        status, data = get_photos(params.get("word", [""])[0])
        return status, data, (CDN_CACHE if status == 200 else "no-store")
    if method == "POST" and action == "track":
        if not 0 < len(body_bytes) <= 4000:
            return 400, {"error": "bad_request"}, "no-store"
        try:
            body = json.loads(body_bytes)
            word, photo_id = str(body["word"]), str(body["id"])
            location = str(body.get("dl", ""))
        except (ValueError, KeyError, TypeError):
            return 400, {"error": "bad_request"}, "no-store"
        return (*track_download(word, photo_id, location), "no-store")
    return 404, {"error": "not_found"}, "no-store"


class handler(BaseHTTPRequestHandler):
    """Vercel Python 런타임 진입점."""

    def _send(self, status, obj, cache):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", cache)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _handle(self, method):
        u = urllib.parse.urlsplit(self.path)
        length = int(self.headers.get("Content-Length") or 0) if method == "POST" else 0
        body = self.rfile.read(min(length, 4001)) if length else b""
        self._send(*route(method, u.path.rstrip("/"), u.query, body))

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")
