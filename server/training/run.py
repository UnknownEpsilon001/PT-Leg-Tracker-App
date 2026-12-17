"""Server-only Windows worker launched by app.stop_training."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import venv

HERE = Path(__file__).resolve().parent
WORK = HERE.parent / ".stop-training"
PYTHON = WORK / "venv" / "Scripts" / "python.exe"


def status(stage, **fields):
    record = dict(stage=stage, updated=int(time.time()), **fields)
    tmp = WORK / "status.tmp"
    tmp.write_text(json.dumps(record, allow_nan=False), encoding="utf8")
    # Windows readers can briefly hold status.json without delete sharing.
    for attempt in range(9):
        try:
            tmp.replace(WORK / "status.json")
            return
        except PermissionError:
            if attempt == 8:
                raise
            time.sleep(.025 * (attempt + 1))


def idle():
    while True:
        if (WORK / "cancel").exists():
            raise SystemExit(0)
        try:
            if time.time() - (WORK / "idle").stat().st_mtime < 8:
                return
        except FileNotFoundError:
            pass
        time.sleep(1)


def install():
    status("installing")
    if shutil.disk_usage(WORK).free < 4 * 1024**3:
        raise RuntimeError("low disk space")
    if not PYTHON.exists():
        venv.EnvBuilder(with_pip=True).create(WORK / "venv")
    idle()
    subprocess.run([str(PYTHON), "-I", "-m", "pip", "install", "--disable-pip-version-check",
                    "--only-binary=:all:", "--retries", "3", "-r", str(HERE / "requirements.txt")],
                   check=True, timeout=1200)
    idle()
    # Load the isolated packages only in this low-priority worker.
    sys.path[:] = [p for p in sys.path if "site-packages" not in p.lower()]
    import site
    site.addsitedir(str(WORK / "venv" / "Lib" / "site-packages"))
    sys.path.insert(0, str(HERE))
    import recipe
    import transfer
    if (WORK / "monitor-requested").exists():
        import monitor_trial
        monitor_trial.run(WORK, idle, status)
        return
    if (WORK / "echo-requested").exists():
        import echo_trial
        echo_trial.train(WORK, idle, status)
        return
    if not (WORK / "transfer-requested").exists():
        recipe.train(WORK, idle, status)
        result = json.loads((WORK / "status.json").read_text("utf8"))
        if result.get("reason") != "validation below target":
            return
        (WORK / "transfer-requested").touch()
    idle()
    transfer.train(WORK, idle, status)


def main():
    if os.name != "nt" or Path.cwd() != WORK or not (WORK / "requested").is_file():
        raise SystemExit("Requires an approved server job")
    idle()
    record = json.loads((WORK / "status.json").read_text("utf8")) if (WORK / "status.json").exists() else {}
    if record.get("reason") == "echo validation below target":
        (WORK / "echo-result.json").write_text(json.dumps(record), encoding="utf8")
        (WORK / "monitor-requested").touch()
    if record.get("reason") == "public training batches exhausted":
        (WORK / "expansion-result.json").write_text(json.dumps(record), encoding="utf8")
        (WORK / "echo-requested").touch()
    if record.get("stage") == "failed" and record.get("reason") == "PermissionError":
        (WORK / "retried-lock").touch()
    if record.get("reason") == "validation plateau":
        (WORK / "status.json").replace(WORK / "transfer-result.json")
        (WORK / "pooled-requested").touch()
    if record.get("reason") == "new training data required":
        (WORK / "status.json").replace(WORK / "pooled-result.json")
        (WORK / "expansion-requested").touch()
    if record.get("stage") == "insufficient_data":
        (WORK / "retried-source").touch()
    if record.get("reason") == "validation below target":
        (WORK / "status.json").replace(WORK / "first-result.json")
        (WORK / "transfer-requested").touch()
    install()


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        import traceback
        frame = traceback.extract_tb(exc.__traceback__)[-1]
        status("failed", reason=type(exc).__name__, location=Path(frame.filename).name, line=frame.lineno)
        raise
