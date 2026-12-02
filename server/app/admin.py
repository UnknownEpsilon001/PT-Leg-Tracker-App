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

import json
import logging
import os
import re
import secrets
import subprocess
import threading
from datetime import datetime, timezone
from pathlib import Path
from urllib import request as http

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from .auth import via_tunnel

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
    """Newest published release from the GitHub origin, with its tag present locally."""
    try:
        origin = _git("remote", "get-url", "origin")
        match = re.fullmatch(
            r"(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)"
            r"([\w.-]+/[\w.-]+?)(?:\.git)?/?",
            origin.stdout.strip(),
            flags=re.ASCII,
        )
        if origin.returncode or not match:
            return None
        url = f"https://api.github.com/repos/{match[1]}/releases/latest"
        request = http.Request(url, headers={"Accept": "application/vnd.github+json"})
        with http.urlopen(request, timeout=10) as response:
            result = json.loads(response.read(1024 * 1024))
        if not isinstance(result, dict):
            return None
        tag = result.get("tag_name")
        if not isinstance(tag, str) or not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", tag):
            return None
        assets = result.get("assets")
        if not isinstance(assets, list):
            return None
        uploaded = {
            asset["name"]
            for asset in assets
            if isinstance(asset, dict)
            and isinstance(asset.get("name"), str)
            and asset.get("state") == "uploaded"
        }
        if not {"manifest.json", "manifest.sig"} <= uploaded:
            return None
        if fetch and _git("fetch", "--quiet", "--tags", "origin", timeout=60).returncode:
            return None
        if _git("rev-parse", "--verify", f"refs/tags/{tag}^{{commit}}").returncode:
            return None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return tag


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
    staged = REQUEST_FILE.with_suffix(".tmp")
    try:
        staged.write_text(json.dumps(body), encoding="utf-8")
        staged.replace(REQUEST_FILE)
    finally:
        staged.unlink(missing_ok=True)
    log.info("[UPDATE] requested ref=%s by=%s", ref, by)
    return body


def require_admin(request: Request) -> None:
    expected = os.environ.get("ADMIN_TOKEN", "")
    if not expected:
        raise HTTPException(503, "ADMIN_TOKEN is not set in server/.env")
    given = request.headers.get("x-admin-key", "")
    if not secrets.compare_digest(given.encode(), expected.encode()):
        raise HTTPException(401, "admin key required")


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
    service = request.app.state.service
    if service.busy():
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
    def schedule():
        # A person asked, so a release that failed before may be tried again.
        FAILED_FILE.unlink(missing_ok=True)
        return request_update(ref, "admin")

    queued = service.schedule_update(schedule)
    if queued is None:
        raise HTTPException(409, "the server is busy or an update is already waiting")
    return queued


@router.get("/update/ready", include_in_schema=False)
def update_ready(request: Request):
    # A panel start is independent of the server and can arrive after the request.
    if (
        request.client is None
        or request.client.host not in ("127.0.0.1", "::1")
        or via_tunnel(request.headers)
    ):
        raise HTTPException(404)
    return {"ready": bool(pending_request()) and not request.app.state.service.busy()}


def auto_update_once(service) -> str | None:
    """One hourly check: request the newest release if HEAD lacks it and all is idle."""
    if pending_request() or service.busy():
        return None
    release = latest_release()
    if release is None or has_commit(release) or not on_main(release):
        return None
    if (failed_update() or {}).get("ref") == release:
        return None
    if service.schedule_update(lambda: request_update(release, "auto")) is None:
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
