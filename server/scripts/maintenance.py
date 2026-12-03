"""Stand-in on the server port while an update installs.

dev.ps1 runs it between stopping the old server and starting the new one, so the
Cloudflare tunnel has something to reach: the website gets an "updating" page and
/api gets 503 with Retry-After, which the app and the device treat as "try again
soon" rather than a broken server. Standard library only, because pip is
rewriting the venv's packages while this runs. It never opens the database.

[TH] ตัวแทนบนพอร์ตเซิร์ฟเวอร์ระหว่างติดตั้งอัปเดต dev.ps1 เปิดไว้ระหว่างปิดเซิร์ฟเวอร์เก่ากับเปิดตัวใหม่
     ทันเนล Cloudflare จึงยังมีปลายทาง หน้าเว็บได้หน้า "กำลังอัปเดต" ส่วน /api ได้ 503 พร้อม Retry-After
     ใช้แค่ไลบรารีมาตรฐาน เพราะ pip กำลังเขียนแพ็กเกจใน venv ใหม่ระหว่างนี้ และไม่เปิดฐานข้อมูลเลย

    python maintenance.py 8000
"""

import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

RETRY_SEC = "30"

PAGE = """<!doctype html>
<html lang="th"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="refresh" content="15">
<title>Med-Flex Auto Smart</title>
<style>
  :root { color-scheme: light dark; }
  body { margin: 0; min-height: 100vh; display: grid; place-items: center;
         font-family: system-ui, sans-serif; background: #f4f6f9; color: #1b2330; }
  @media (prefers-color-scheme: dark) { body { background: #12161d; color: #e6eaf0; } }
  main { text-align: center; padding: 24px; }
  .spin { width: 40px; height: 40px; margin: 0 auto 20px; border-radius: 50%;
          border: 4px solid #2f6fdb33; border-top-color: #2f6fdb; animation: r 1s linear infinite; }
  @keyframes r { to { transform: rotate(360deg); } }
  h1 { font-size: 1.3rem; margin: 0 0 8px; }
  p { margin: 4px 0; opacity: .75; }
</style></head>
<body><main>
  <div class="spin"></div>
  <h1>กำลังอัปเดตเซิร์ฟเวอร์</h1>
  <p>Updating the server</p>
  <p>หน้านี้จะโหลดใหม่เองในไม่กี่วินาที · This page reloads by itself.</p>
</main></body></html>
""".encode()


class Handler(BaseHTTPRequestHandler):
    def _answer(self, body: bytes, kind: str) -> None:
        self.send_response(503)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Retry-After", RETRY_SEC)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _any(self) -> None:
        if self.path.startswith("/api"):
            self._answer(json.dumps({"detail": "server updating"}).encode(), "application/json")
        else:
            self._answer(PAGE, "text/html; charset=utf-8")

    do_GET = do_HEAD = do_POST = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = _any

    def log_message(self, *args) -> None:  # the supervisor window is busy with the updater
        pass


def main() -> None:
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8000
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()


if __name__ == "__main__":
    main()
