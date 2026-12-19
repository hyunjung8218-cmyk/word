"""비즈니스 영단어 50 — 로컬 서버 (정적 파일 + Unsplash 사진 프록시)

실행:  python server.py   →  http://127.0.0.1:8000
Unsplash Access Key 는 .env 의 UNSPLASH_ACCESS_KEY 에 넣습니다.
키는 이 서버 안에서만 쓰이고 브라우저로는 절대 보내지 않습니다.

- 같은 단어는 한 번만 검색하고 결과를 data/unsplash_cache.json 에 저장합니다.
- 사진 주소(urls)는 API가 돌려준 값을 그대로 화면에 넘깁니다 (핫링크).
- 사용자가 사진을 고르면 /api/photos/track 이 photo.links.download_location 을
  호출해 Unsplash 다운로드 추적 지침을 따릅니다.
"""
import json
import os
import posixpath
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent
ENV_FILE = ROOT / ".env"
CACHE_FILE = ROOT / "data" / "unsplash_cache.json"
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
RATE_LIMIT_PAUSE = 15 * 60  # 한도 초과 후 API 재호출을 쉬는 시간(초)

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


# ---------- 캐시 ----------
def _load_cache():
    try:
        return json.loads(CACHE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"words": {}}


def _save_cache(cache):
    CACHE_FILE.parent.mkdir(exist_ok=True)
    tmp = CACHE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(cache, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(CACHE_FILE)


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
    """브라우저로 보낼 값만 추립니다 (download_location 은 서버에만 보관)."""
    return {
        "word": word,
        "unsplash": utm("https://unsplash.com/"),
        "photos": [
            {**p, "user": {**p["user"], "link": utm(p["user"]["link"])}}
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


def track_download(word, photo_id):
    """사용자가 사진을 골랐을 때 Unsplash 다운로드 이벤트를 보냅니다."""
    with _lock:
        entry = _load_cache()["words"].get(word)
    location = entry and entry["downloads"].get(photo_id)
    if not location:
        return 404, {"error": "unknown_photo"}
    if urllib.parse.urlsplit(location).netloc != "api.unsplash.com":
        return 400, {"error": "bad_location"}
    key = access_key()
    if not key:
        return 503, {"error": "no_key"}
    try:
        _call(location, key)
    except ApiError as e:
        return (429 if e.code == "rate_limited" else 502), {"error": e.code}
    return 200, {"ok": True}


# ---------- HTTP ----------
def _static_allowed(path):
    # .env, server.py, data/ 등은 절대 내보내지 않도록 허용 목록만 서비스
    return path in ("/", "/index.html") or (path.startswith("/audio/") and path.endswith(".mp3"))


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(ROOT), **kwargs)

    def _path(self):
        u = urllib.parse.urlsplit(self.path)
        return posixpath.normpath(urllib.parse.unquote(u.path)), u.query

    def _json(self, status, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path, query = self._path()
        if path == "/api/photos/config":
            return self._json(200, {"enabled": bool(access_key()), "words": list(PHOTO_WORDS)})
        if path == "/api/photos":
            word = urllib.parse.parse_qs(query).get("word", [""])[0]
            return self._json(*get_photos(word))
        if path.startswith("/api/") or not _static_allowed(path):
            return self.send_error(404)
        return super().do_GET()

    def do_HEAD(self):
        path, _ = self._path()
        if not _static_allowed(path):
            return self.send_error(404)
        return super().do_HEAD()

    def do_POST(self):
        path, _ = self._path()
        if path != "/api/photos/track":
            return self.send_error(404)
        length = int(self.headers.get("Content-Length") or 0)
        if not 0 < length <= 2000:
            return self._json(400, {"error": "bad_request"})
        try:
            body = json.loads(self.rfile.read(length))
            word, photo_id = str(body["word"]), str(body["id"])
        except (ValueError, KeyError, TypeError):
            return self._json(400, {"error": "bad_request"})
        return self._json(*track_download(word, photo_id))


def main():
    port = int(setting("PORT", "8000"))
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"http://127.0.0.1:{port}  열기  (Unsplash 키: {'설정됨' if access_key() else '없음 — .env 확인'})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
