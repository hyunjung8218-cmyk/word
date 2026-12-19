"""비즈니스 영단어 50 — 로컬 서버 (정적 파일 + Unsplash 사진 API)

실행:  python server.py   →  http://127.0.0.1:8000
Unsplash Access Key 는 .env 의 UNSPLASH_ACCESS_KEY 에 넣습니다.
사진 로직은 api/photos.py 에 있으며 Vercel 배포 때도 같은 코드가 쓰입니다.
"""
import importlib.util
import posixpath
import urllib.parse
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("photos", ROOT / "api" / "photos.py")
photos = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(photos)


def _static_allowed(path):
    # .env, server.py, data/ 등은 절대 내보내지 않도록 허용 목록만 서비스
    return path in ("/", "/index.html") or (path.startswith("/audio/") and path.endswith(".mp3"))


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(ROOT), **kwargs)

    def _path(self):
        u = urllib.parse.urlsplit(self.path)
        return posixpath.normpath(urllib.parse.unquote(u.path)), u.query

    def _api(self, method, path, query):
        length = int(self.headers.get("Content-Length") or 0) if method == "POST" else 0
        body = self.rfile.read(min(length, 4001)) if length else b""
        status, obj, cache = photos.route(method, path, query, body)
        data = photos.json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")  # 로컬은 서버 캐시 파일로 충분
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path, query = self._path()
        if path == "/api/photos" or path.startswith("/api/photos/"):
            return self._api("GET", path, query)
        if path.startswith("/api/") or not _static_allowed(path):
            return self.send_error(404)
        return super().do_GET()

    def do_HEAD(self):
        path, _ = self._path()
        if not _static_allowed(path):
            return self.send_error(404)
        return super().do_HEAD()

    def do_POST(self):
        path, query = self._path()
        if path != "/api/photos/track":
            return self.send_error(404)
        return self._api("POST", path, query)


def main():
    port = int(photos.setting("PORT", "8000"))
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    key = "설정됨" if photos.access_key() else "없음 — .env 확인"
    print(f"http://127.0.0.1:{port}  열기  (Unsplash 키: {key})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
