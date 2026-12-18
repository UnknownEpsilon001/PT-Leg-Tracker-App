"""Remote server update, guarded by the admin key.

The server never updates itself. It writes update-request.json next to the app,
and the supervisor in scripts/dev.ps1 (the window update-server.cmd leaves open)
sees the file, stops the server, runs update-server.ps1 and starts the server
again. The supervisor has to do it because it restarts a stopped server within
seconds, and a running server would hold the port the updater needs free.

dev.ps1 sets PTLT_SUPERVISED=1 for the server it starts. Without it nothing would
pick up the request, so the update endpoint answers 503.

The admin key is ADMIN_TOKEN in server/.env, sent as an X-Admin-Key header. It
is required on every path, the LAN included, because an update runs new code on
the server PC. It uses its own header so it can travel next to the tunnel's
Authorization token.

[TH] อัปเดตเซิร์ฟเวอร์จากระยะไกล ต้องมีกุญแจแอดมิน
     เซิร์ฟเวอร์ไม่อัปเดตตัวเอง แต่เขียน update-request.json ไว้ แล้วตัวคุมใน dev.ps1 เห็นไฟล์
     จึงหยุดเซิร์ฟเวอร์ รัน update-server.ps1 แล้วเปิดใหม่ ต้องให้ตัวคุมทำเพราะมันเปิดเซิร์ฟเวอร์ที่หยุดขึ้นใหม่ภายในไม่กี่วินาที
     กุญแจแอดมินคือ ADMIN_TOKEN ใน server/.env ส่งมาในส่วนหัว X-Admin-Key ต้องมีทุกเส้นทางรวมถึง LAN
     เพราะการอัปเดตคือการรันโค้ดใหม่บนเครื่องเซิร์ฟเวอร์
"""

import asyncio
import json
import logging
import os
import secrets
import subprocess
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path

import anyio
from fastapi import APIRouter, HTTPException, Request, WebSocket, WebSocketDisconnect
from pydantic import BaseModel

from fastapi.responses import FileResponse

from . import audio_filter, livetap, logring, recorder, voice, stop_training
from .auth import authorized

router = APIRouter(prefix="/api/admin")
log = logging.getLogger("uvicorn.error")

SERVER_DIR = Path(__file__).resolve().parent.parent
REPO_DIR = SERVER_DIR.parent
REQUEST_FILE = SERVER_DIR / "update-request.json"
# dev.ps1 writes the ref of an update that failed and was rolled back, so the
# hourly check does not try the same broken release again every hour.
# [TH] dev.ps1 เขียน ref ของการอัปเดตที่ล้มเหลวและย้อนกลับแล้ว การตรวจรายชั่วโมงจะได้ไม่ลองรีลีสเสียตัวเดิมซ้ำ
FAILED_FILE = SERVER_DIR / "update-failed.json"
AUTO_CHECK_SEC = 3600


def supervised() -> bool:
    return os.environ.get("PTLT_SUPERVISED") == "1"


def _git(*args: str, timeout: int = 10) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], cwd=REPO_DIR, capture_output=True, text=True, timeout=timeout
    )


def latest_release(fetch: bool = True) -> str | None:
    """Newest v1.2.3 tag, after fetching tags from origin. None if there is none."""
    try:
        if fetch:
            _git("fetch", "--quiet", "--tags", "origin", timeout=60)
        out = _git("tag", "--list", "v*.*.*", "--sort=-v:refname").stdout.split()
    except (OSError, subprocess.SubprocessError):
        return None
    return out[0] if out else None


def has_commit(ref: str) -> bool:
    """True when HEAD already contains ref, so updating to it changes nothing."""
    try:
        return _git("merge-base", "--is-ancestor", ref, "HEAD").returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def on_main(ref: str) -> bool:
    """True when origin/main contains ref. A tag pushed on a feature branch must
    not fast-forward the server onto code that was never merged."""
    try:
        return _git("merge-base", "--is-ancestor", ref, "origin/main").returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _read(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def busy(service) -> bool:
    """A session or start in progress, or an open voice conversation: the
    after-session check-in opens just as the session ends, and an update then
    would cut the call before the pain answer is saved.
    [TH] มีรอบหรือคำสั่งเริ่มค้างอยู่ หรือมีบทสนทนาเสียงเปิดอยู่ การถามอาการหลังจบรอบเริ่มตอนรอบเพิ่งจบพอดี
         ถ้าอัปเดตตอนนั้นสายจะหลุดก่อนบันทึกคำตอบเรื่องความปวด
    """
    return bool(voice._open) or service.busy()


def close_and_request(service, ref: str, by: str) -> dict | None:
    """Stop admitting new starts and voice calls, check once more that nothing
    runs, then hand the update to the supervisor. None, with admission back
    open, if something started during the release lookup.

    [TH] หยุดรับคำสั่งเริ่มและการโทรเสียงใหม่ ตรวจอีกครั้งว่าไม่มีอะไรทำงานอยู่ แล้วส่งการอัปเดตให้ตัวควบคุม
         ถ้ามีอะไรเริ่มระหว่างค้นหารุ่น จะคืน None และกลับมารับคำสั่งตามเดิม
    """
    with service._lock:
        if service.closing or pending_request() or busy(service):
            return None
        service.closing = True
        try:
            if by == "admin":
                FAILED_FILE.unlink(missing_ok=True)
            return request_update(ref, by)
        except Exception:
            service.closing = False
            raise


def pending_request() -> dict | None:
    return _read(REQUEST_FILE)


def failed_update() -> dict | None:
    return _read(FAILED_FILE)


def request_update(ref: str, by: str) -> dict:
    body = {
        "ref": ref,
        "by": by,
        "requestedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    # Publish only complete JSON to the polling supervisor.
    tmp = tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=REQUEST_FILE.parent, prefix=".update-", delete=False
    )
    try:
        with tmp:
            json.dump(body, tmp)
        Path(tmp.name).replace(REQUEST_FILE)
    except Exception:
        Path(tmp.name).unlink(missing_ok=True)
        raise
    log.info("[UPDATE] requested ref=%s by=%s", ref, by)
    return body


def require_admin(request: Request) -> None:
    expected = os.environ.get("ADMIN_TOKEN", "")
    if not expected:
        raise HTTPException(503, "ADMIN_TOKEN is not set in server/.env")
    given = request.headers.get("x-admin-key", "")
    if not secrets.compare_digest(given.encode(), expected.encode()):
        raise HTTPException(401, "admin key required")


@router.websocket("/listen")
async def listen(ws: WebSocket, deviceId: str = "default", stream: str = "in"):
    """Live audio or transcript of a device's voice conversation, for an admin.

    Sends {"type":"format","rate":N} then raw 16-bit mono PCM frames. The admin
    key goes in the X-Admin-Key header or ?key= (query strings are stripped from
    the server log). The text stream requires the header and returns JSON
    transcript fragments and turn boundaries without any PCM or replay.
    """
    expected = os.environ.get("ADMIN_TOKEN", "")
    given = ws.headers.get("x-admin-key") or ws.query_params.get("key", "")
    if (
        not authorized(ws.headers, ws.query_params)
        or not expected
        or not secrets.compare_digest(given.encode(), expected.encode())
        or (stream not in livetap.RATES and stream != "text")
        or (stream == "text" and not ws.headers.get("x-admin-key"))
    ):
        await ws.close(code=1008)
        return
    await ws.accept()
    preview = ws.query_params.get("watch") == "1" and stream in ("in", "sent")
    report_mode = preview and ws.query_params.get("mode") == "1"
    previous_mode = None
    watch_key = "watch-" + stream
    q = livetap.subscribe(deviceId, stream, preview)
    denoise = highpass = None
    initialized = False
    try:
        fmt = {"type": "format", "stream": stream}
        if stream != "text":
            fmt["rate"] = livetap.RATES[stream]
        await ws.send_json(fmt)

        # Keep one reader alive for the socket lifetime. Cancelling a receive
        # per frame could lose a disconnect or discard a simultaneous frame.
        async with anyio.create_task_group() as group:
            async def watch_disconnect():
                try:
                    while (await ws.receive())["type"] != "websocket.disconnect":
                        pass
                except WebSocketDisconnect:
                    pass
                finally:
                    group.cancel_scope.cancel()

            group.start_soon(watch_disconnect)
            try:
                while True:
                    frame = await q.get()
                    if stream == "text":
                        await ws.send_json(frame)
                        continue
                    is_watch = isinstance(frame, tuple)
                    if report_mode and is_watch != previous_mode:
                        await ws.send_json({"type": "mode", "watch": is_watch})
                        previous_mode = is_watch
                    if is_watch:
                        frame = frame[0]
                        if stream == "sent":
                            if not initialized:
                                highpass = audio_filter.HighPass(16000) if audio_filter.enabled() else None
                                denoise = await asyncio.to_thread(audio_filter.make_noise_filter, 16000)
                                initialized = True
                            if highpass:
                                frame = highpass.process(frame)
                            if denoise:
                                frame = await asyncio.to_thread(denoise.process, frame)
                            if not frame:
                                continue
                    await ws.send_bytes(frame)
            except WebSocketDisconnect:
                group.cancel_scope.cancel()
    except WebSocketDisconnect:
        pass
    finally:
        if preview:
            livetap.unsubscribe(deviceId, watch_key, q)
        livetap.unsubscribe(deviceId, stream, q)


@router.get("/logs")
def logs(request: Request, lines: int = 200):
    """The newest server log lines (kept in memory since the server started)."""
    require_admin(request)
    return {"lines": logring.RING.tail(lines)}


@router.get("/status")
def status(request: Request):
    """One look at the running server: build, voice, update state, recordings."""
    require_admin(request)
    service = request.app.state.service
    return {
        "running": request.app.state.build,
        "voiceOpen": sorted(voice._open),
        "closing": getattr(service, "closing", False),
        "busy": busy(service),
        "voiceRecord": recorder.enabled(),
        "stopTraining": stop_training.report(),
        "wakeKws": True,
        "watchConfigured": bool(os.getenv("VOICE_WATCH_MODEL")),
        "watchLoaded": voice.voice_watch._model is not None,
        "env": voice.env_report(),
        "noiseFilter": {
            "configured": audio_filter.noise_filter_name(),
            "mix": audio_filter.noise_mix(),
            "makeupDb": audio_filter.noise_makeup_db(),
            "cleanGainDb": max(audio_filter.noise_makeup_db(), audio_filter.clean_gain_db()),
            "deepfilterLoaded": audio_filter._df_model is not None,
        },
        "recordings": len(recorder.listing()),
        "pending": pending_request(),
        "lastFailed": failed_update(),
    }


@router.post("/train-stop", status_code=202)
def train_stop(request: Request):
    """Queue the fixed training recipe once on the supervised server."""
    require_admin(request)
    if not supervised() or os.name != "nt":
        raise HTTPException(503, "requires the supervised Windows server")
    if busy(request.app.state.service) or pending_request():
        raise HTTPException(409, "wait for idle")
    if not stop_training.request():
        raise HTTPException(409, "job already requested, see status")
    return {"stage": "queued"}


@router.get("/recordings")
def recordings(request: Request):
    """Microphone recordings saved while VOICE_RECORD=1 (newest first)."""
    require_admin(request)
    return {"enabled": recorder.enabled(), "files": recorder.listing()}


@router.get("/recordings/{name}")
def recording(name: str, request: Request):
    require_admin(request)
    path = recorder.path_for(name)
    if path is None:
        raise HTTPException(404, "no such recording")
    return FileResponse(path, media_type="audio/wav")


class UpdateBody(BaseModel):
    # "main": the newest commit on main. "release": the newest version tag.
    target: str = "main"


@router.get("/version")
def version(request: Request):
    require_admin(request)
    release = latest_release()
    return {
        "running": request.app.state.build,
        "latestRelease": release,
        "hasLatestRelease": bool(release) and has_commit(release),
        "supervised": supervised(),
        "pending": pending_request(),
        "lastFailed": failed_update(),
    }


@router.post("/update", status_code=202)
def update(request: Request, body: UpdateBody | None = None):
    require_admin(request)
    target = (body or UpdateBody()).target
    if target not in ("main", "release"):
        raise HTTPException(422, "target must be main or release")
    if not supervised():
        raise HTTPException(
            503, "server was not started by update-server.cmd, so nothing would run the update"
        )
    if busy(request.app.state.service):
        raise HTTPException(409, "a session or voice conversation is running; update after it ends")
    if pending_request():
        raise HTTPException(409, "an update is already waiting to run")
    if target == "release":
        ref = latest_release()
        if ref is None:
            raise HTTPException(404, "no release tag on GitHub yet")
        if not on_main(ref):
            raise HTTPException(409, f"{ref} is not on main yet")
    else:
        ref = "origin/main"
    # The release lookup above can take seconds; a session that started during
    # it is caught here, after new starts are already refused.
    # [TH] การค้นหารุ่นด้านบนอาจใช้เวลาหลายวินาที รอบที่เริ่มระหว่างนั้นจะถูกจับได้ตรงนี้ หลังปิดรับคำสั่งเริ่มใหม่แล้ว
    try:
        req = close_and_request(request.app.state.service, ref, "admin")
    except OSError as exc:
        raise HTTPException(503, "could not schedule the update") from exc
    if req is None:
        raise HTTPException(409, "a session or voice conversation is running; update after it ends")
    return req


def auto_update_once(service) -> str | None:
    """One hourly check: request the newest release if HEAD lacks it and all is idle."""
    if pending_request() or busy(service):
        return None
    release = latest_release()
    if release is None or has_commit(release) or not on_main(release):
        return None
    if (failed_update() or {}).get("ref") == release:
        return None
    if close_and_request(service, release, "auto") is None:
        return None
    return release


def start_auto_update(service) -> threading.Event | None:
    """Hourly release check, only under the supervisor; PTLT_AUTO_UPDATE=0 turns it off."""
    if not supervised() or os.environ.get("PTLT_AUTO_UPDATE") == "0":
        return None
    stop = threading.Event()

    def loop() -> None:
        while not stop.wait(AUTO_CHECK_SEC):
            try:
                auto_update_once(service)
            except Exception:  # never let one bad check end the loop
                log.exception("[UPDATE] auto check failed")

    threading.Thread(target=loop, name="auto-update", daemon=True).start()
    return stop
