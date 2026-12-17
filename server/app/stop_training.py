"""Fixed, opt-in server job. No shell, uploaded code, user arguments or model activation."""
import asyncio
import json
import logging
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
WORK = ROOT / ".stop-training"
TERMINAL = {"qualified", "rejected", "failed", "insufficient_data"}
log = logging.getLogger("uvicorn.error")


def report():
    try:
        return json.loads((WORK / "status.json").read_text("utf8"))
    except (OSError, ValueError):
        return {"stage": "queued" if (WORK / "requested").exists() else "disabled"}


def request():
    WORK.mkdir(exist_ok=True)
    try:
        (WORK / "requested").touch(exist_ok=False)
    except FileExistsError:
        return False
    return True


def child_env():
    # The trainer has no use for database, service or Gemini credentials.
    keep = {"SYSTEMROOT", "WINDIR", "TEMP", "TMP", "PATH", "LOCALAPPDATA",
            "APPDATA", "USERPROFILE", "PROGRAMDATA", "COMSPEC", "PATHEXT", "HOME"}
    return {**{k: v for k, v in os.environ.items() if k.upper() in keep},
            "OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1", "MKL_NUM_THREADS": "1",
            "PYTHONUTF8": "1", "HF_HUB_DISABLE_TELEMETRY": "1"}


def should_continue(record):
    # Only a failed development run can start a second recipe. Once the
    # exam has run (pass or fail), its results must not guide training.
    if (WORK / "exam-used").exists():
        return False
    if record.get("stage") == "rejected" and record.get("reason") == "echo validation below target":
        return not (WORK / "monitor-requested").exists()
    if record.get("stage") == "rejected" and record.get("reason") == "public training batches exhausted":
        return not (WORK / "echo-requested").exists()
    if record.get("stage") == "failed" and record.get("reason") == "PermissionError":
        return (WORK / "expansion-requested").exists() and not (WORK / "retried-lock").exists()
    if record.get("stage") == "rejected" and record.get("reason") == "new training data required":
        return not (WORK / "expansion-requested").exists()
    if record.get("stage") == "rejected" and record.get("reason") == "validation plateau":
        return not (WORK / "pooled-requested").exists()
    if record.get("stage") == "insufficient_data":
        return (any(key.startswith("cv:") for key in record.get("errors", {}))
                and not (WORK / "retried-source").exists())
    return record.get("stage") == "rejected" and record.get("reason") == "validation below target"


async def supervise(occupied):
    proc = None
    lease = WORK / "idle"
    try:
        while True:
            await asyncio.sleep(2)
            if not (WORK / "requested").exists():
                continue
            if proc is not None and proc.poll() is not None:
                if report().get("stage") not in TERMINAL:
                    (WORK / "status.json").write_text(json.dumps(
                        {"stage": "failed", "reason": "worker exited", "exit": proc.returncode}))
                return
            if occupied():
                lease.unlink(missing_ok=True)
                continue
            if proc is None:
                record = report()
                if record.get("stage") in TERMINAL and not should_continue(record):
                    return
            lease.touch()
            if proc is None:
                (WORK / "cancel").unlink(missing_ok=True)
                flags = (subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS
                         if os.name == "nt" else 0)
                with (WORK / "worker.log").open("ab") as out:
                    proc = subprocess.Popen(
                        [sys.executable, "-I", str(ROOT / "training" / "run.py")],
                        cwd=WORK, env=child_env(), stdout=out, stderr=out,
                        stdin=subprocess.DEVNULL, creationflags=flags)
                log.info("[TRAIN] started isolated stop-word job")
    except OSError:
        log.exception("[TRAIN] job unavailable")
    finally:
        if proc is not None and proc.poll() is None:
            lease.unlink(missing_ok=True)
            (WORK / "cancel").touch()
            for _ in range(30):
                if proc.poll() is not None:
                    break
                await asyncio.sleep(0.1)
            if proc.poll() is None:
                proc.terminate()
                await asyncio.to_thread(proc.wait, 5)
