# จุดประกอบแอป FastAPI: เปิด CORS, ผูก service, และรวม router ทั้งฝั่งอุปกรณ์และฝั่งแอป
# FastAPI app factory: enables CORS, wires the service, mounts device + app routers.
import asyncio
import logging
import os
import re
import subprocess
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from .admin import router as admin_router
from .admin import start_auto_update
from .auth import authorized
from . import firmware_ota, ota_publish
from .routes_app import pain_router
from . import logring, voice_watch, admin, stop_training
from .routes_app import router as app_router
from .routes_device import router as device_router
from .service import SessionService
from .voice import gemini_connect, load_env
from .warm import WarmPool
from .voice import router as voice_router

VERSION = "1.1.0"
WEBSITE_DIR = Path(__file__).resolve().parents[2] / "website"
log = logging.getLogger("uvicorn.error")


def _git(*args: str) -> str:
    try:
        return subprocess.run(
            ["git", *args],
            cwd=Path(__file__).parent,
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def build_info() -> dict[str, str]:
    # BUILD_COMMIT / BUILD_BRANCH override git, for a deployment with no .git folder.
    # [TH] ใช้ค่าจากตัวแปรสภาพแวดล้อมแทน git ได้ สำหรับเครื่องที่ไม่มีโฟลเดอร์ .git
    return {
        "name": "server",
        "version": VERSION,
        "commit": os.environ.get("BUILD_COMMIT") or _git("rev-parse", "--short=7", "HEAD"),
        "branch": os.environ.get("BUILD_BRANCH") or _git("rev-parse", "--abbrev-ref", "HEAD"),
        # Newest version tag this checkout contains, "unknown" before the first release.
        "release": os.environ.get("BUILD_RELEASE") or _git("describe", "--tags", "--abbrev=0"),
        "started": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


class QueryRedactor(logging.Filter):
    """Drops everything after "?" in the string arguments of a log record."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(
                a.split("?", 1)[0] + "?…" if isinstance(a, str) and "?" in a else a
                for a in record.args
            )
        return True


def create_app(service: SessionService | None = None, voice_connect=None) -> FastAPI:
    load_env()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        stop = start_auto_update(app.state.service)
        warm = app.state.voice_warm
        if warm:
            warm.start()
        trainer = None
        if (voice_connect is None and admin.supervised() and os.name == "nt"
                and "PYTEST_CURRENT_TEST" not in os.environ):
            trainer = asyncio.create_task(stop_training.supervise(
                lambda: admin.busy(app.state.service) or admin.pending_request() or getattr(app.state.service, "closing", False)))
        preload = None
        if voice_connect is None and os.getenv("VOICE_WATCH_MODEL"):
            preload = asyncio.create_task(asyncio.to_thread(voice_watch.preload))
        try:
            yield
        finally:
            if trainer:
                trainer.cancel()
                await asyncio.gather(trainer, return_exceptions=True)
            if preload:
                preload.cancel()
                await asyncio.gather(preload, return_exceptions=True)
            if warm:
                await warm.close()
            if stop:
                stop.set()

    app = FastAPI(title="Med-Flex Auto Smart Server", lifespan=lifespan)

    # Registered before CORS, so CORS wraps it: a 401 still carries the CORS
    # headers, and the browser reports it as a 401 rather than a network error.
    # Preflight requests carry no token by design and are let through. Only /api
    # needs the token; everything else is the public website/ page.
    # [TH] ลงทะเบียนก่อน CORS เพื่อให้ CORS ห่ออยู่ข้างนอก คำตอบ 401 จึงยังมีส่วนหัว CORS
    #      และเบราว์เซอร์รายงานเป็น 401 ไม่ใช่เครือข่ายผิดพลาด คำขอ preflight ไม่มีโทเคนโดยธรรมชาติจึงปล่อยผ่าน
    #      ต้องใช้โทเคนเฉพาะ /api ส่วนอื่นคือหน้าเว็บสาธารณะใน website/
    @app.middleware("http")
    async def tunnel_token(request: Request, call_next):
        if (
            request.url.path.startswith("/api")
            and request.method != "OPTIONS"
            and not (firmware_ota.authorized(request.headers, request.url.path.split("/")[3])
                     if request.url.path.startswith("/api/firmware/")
                     else authorized(request.headers, request.query_params))
        ):
            return JSONResponse({"detail": "token required"}, status_code=401)
        return await call_next(request)

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.state.service = service or SessionService()
    # Tests pass a fake here so they never reach Gemini.
    # [TH] ชุดทดสอบส่งตัวปลอมมาแทน จะได้ไม่ต่อไปที่ Gemini จริง
    app.state.voice_connect = voice_connect or gemini_connect
    # Only the real Gemini connect is kept warm, never a test fake. VOICE_WARM=0 turns it off.
    # [TH] เปิดรอไว้เฉพาะการเชื่อมต่อ Gemini จริง ไม่ใช่ตัวปลอมของชุดทดสอบ ปิดได้ด้วย VOICE_WARM=0
    app.state.voice_warm = (
        WarmPool(gemini_connect)
        if voice_connect is None and os.environ.get("VOICE_WARM", "1") != "0"
        and os.environ.get("GEMINI_API_KEY")
        else None
    )
    app.include_router(device_router)
    app.include_router(firmware_ota.router)
    app.include_router(ota_publish.router)
    app.include_router(app_router)
    app.include_router(pain_router)
    app.include_router(voice_router)
    app.include_router(admin_router)

    build = app.state.build = build_info()
    log.info(
        "[BUILD] server v%s commit=%s branch=%s started=%s",
        build["version"], build["commit"], build["branch"], build["started"],
    )

    @app.get("/api/version")
    def version() -> dict[str, str]:
        return build

    # Browsers ask for this on every visit; answer empty instead of a logged 404.
    # [TH] เบราว์เซอร์ขอไฟล์นี้ทุกครั้งที่เปิด ตอบว่างไว้แทน 404 ที่ไปรกบันทึก
    @app.get("/favicon.ico", include_in_schema=False)
    def favicon() -> Response:
        return Response(status_code=204)

    # Uvicorn's own access and WebSocket handshake lines include the query
    # string, which can carry the tunnel token or a patient code. Strip it.
    # [TH] บรรทัดบันทึกของ uvicorn เองมี query string ซึ่งอาจมีโทเคนหรือรหัสผู้ป่วย จึงตัดออก
    for name in ("uvicorn.access", "uvicorn.error"):
        logger = logging.getLogger(name)
        if not any(isinstance(f, QueryRedactor) for f in logger.filters):
            logger.addFilter(QueryRedactor())
    logring.install()

    # Writes and failures only: polls and heartbeats would bury them. The query
    # string stays out of the log because it can carry a patient code.
    # [TH] บันทึกเฉพาะคำสั่งเขียนและรายการที่ล้มเหลว เพราะการโพลและ heartbeat จะกลบข้อมูลหมด
    #      ไม่บันทึก query string เพราะอาจมีรหัสผู้ป่วย
    @app.middleware("http")
    async def log_events(request: Request, call_next):
        response = await call_next(request)
        path = request.url.path
        if response.status_code >= 400 or (
            request.method != "GET" and not path.endswith("/heartbeat")
        ):
            log.info("[API] %s %s -> %d", request.method, path, response.status_code)
        return response

    # Devices flashed before the firmware fix send "//api/..." when their server URL
    # ends in "/". Fold repeated slashes so they are not answered 404. Registered
    # last, so it runs before routing and before the log line above.
    # [TH] เครื่องที่ยังไม่ได้อัปเดตเฟิร์มแวร์จะส่ง "//api/..." ถ้า URL ลงท้ายด้วย / จึงรวม / ซ้ำให้เหลืออันเดียว
    @app.middleware("http")
    async def fold_slashes(request: Request, call_next):
        path = request.scope["path"]
        if "//" in path:
            request.scope["path"] = re.sub(r"/{2,}", "/", path)
        return await call_next(request)

    # The public page at /, mounted last so every /api route matches first.
    # [TH] หน้าเว็บสาธารณะที่ / ติดตั้งไว้ท้ายสุดเพื่อให้เส้นทาง /api จับคู่ก่อนเสมอ
    if WEBSITE_DIR.is_dir():
        app.mount("/", WebsiteFiles(directory=WEBSITE_DIR, html=True), name="website")

    return app


class WebsiteFiles(StaticFiles):
    """The website/ folder, made safe for the public tunnel.

    A path Windows cannot name (one with ":" in it) makes os.stat raise instead of
    missing, which Starlette turns into a 500; here it is a plain 404. Every file
    goes out as no-cache, so a browser checks for a newer copy (a cheap 304 when
    nothing changed) and never pairs an old script.js with a new media.json.

    Cloudflare overrides that no-cache on .js, .css and images with its own
    browser cache time, so each page also links its local files as name?v=<mtime>:
    a file that changed gets a new URL, which no cache has seen.
    [TH] เส้นทางที่ Windows ตั้งชื่อไม่ได้ (มี ":") ทำให้ os.stat พังเป็น 500 ที่นี่ตอบ 404 แทน
         ทุกไฟล์ส่งแบบ no-cache เบราว์เซอร์จะถามหาไฟล์ใหม่ทุกครั้ง ไม่ใช้ script.js เก่าคู่กับ media.json ใหม่
         Cloudflare เขียนทับ no-cache ของไฟล์ .js .css และรูปด้วยเวลาแคชของตัวเอง
         หน้าเว็บจึงลิงก์ไฟล์ในเครื่องเป็น ชื่อ?v=<เวลาแก้ไข> ไฟล์ที่เปลี่ยนจะได้ URL ใหม่ที่ไม่มีแคชใดเคยเห็น
    """

    ASSET_LINK = re.compile(r'(\s(?:src|href)=")([^":?#]+\.(?:js|css|png|jpe?g|webp|svg|ico))"')

    def lookup_path(self, path: str):
        try:
            return super().lookup_path(path)
        except OSError:
            return "", None

    def _versioned(self, page: Path) -> str:
        def stamp(m: re.Match) -> str:
            asset = (page.parent / m.group(2)).resolve()
            try:
                if not asset.is_relative_to(WEBSITE_DIR.resolve()):
                    return m.group(0)
                version = f"{asset.stat().st_mtime_ns:x}"
            except OSError:
                return m.group(0)
            return f'{m.group(1)}{m.group(2)}?v={version}"'

        return self.ASSET_LINK.sub(stamp, page.read_text(encoding="utf-8"))

    async def get_response(self, path: str, scope):
        response = await super().get_response(path, scope)
        page = getattr(response, "path", None)
        if response.status_code == 200 and page and str(page).endswith(".html"):
            response = HTMLResponse(self._versioned(Path(page)))
        response.headers["Cache-Control"] = "no-cache"
        return response


app = create_app()
