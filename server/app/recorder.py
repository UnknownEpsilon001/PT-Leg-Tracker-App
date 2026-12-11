# [TH] บันทึกเสียงจากบอร์ดที่เซิร์ฟเวอร์ได้รับลงไฟล์ WAV เพื่อฟังตรวจคุณภาพไมค์ ปิดไว้ตามค่าเริ่มต้น
# Debug recorder: saves the microphone audio the server receives from a board as WAV
# files so a person can listen to what Gemini actually hears. Off unless VOICE_RECORD=1.
# These are recordings of real voices: they stay on the server PC in server/recordings
# (gitignored) and are only served through the admin key.
import os
import re
import struct
import time
from pathlib import Path

DIR = Path(__file__).resolve().parent.parent / "recordings"
MAX_FILES = 40  # oldest are deleted past this, so a forgotten flag cannot fill the disk


def enabled() -> bool:
    return os.environ.get("VOICE_RECORD") == "1"


def _safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "_", name)[:40] or "device"


class WavRecorder:
    """Appends 16-bit mono PCM and patches the WAV header on close."""

    def __init__(self, device_id: str, kind: str, rate: int):
        DIR.mkdir(exist_ok=True)
        self.path = DIR / f"{time.strftime('%Y%m%d-%H%M%S')}_{_safe(device_id)}_{kind}.wav"
        self.rate = rate
        self.size = 0
        self.f = open(self.path, "wb")
        self.f.write(self._header(0))
        self._prune()

    def _header(self, n: int) -> bytes:
        return (
            b"RIFF" + struct.pack("<I", 36 + n) + b"WAVEfmt "
            + struct.pack("<IHHIIHH", 16, 1, 1, self.rate, self.rate * 2, 2, 16)
            + b"data" + struct.pack("<I", n)
        )

    def write(self, pcm: bytes) -> None:
        self.f.write(pcm)
        self.size += len(pcm)

    def close(self) -> None:
        self.f.seek(0)
        self.f.write(self._header(self.size))
        self.f.close()

    def _prune(self) -> None:
        files = sorted(DIR.glob("*.wav"), key=lambda p: p.stat().st_mtime)
        for old in files[:-MAX_FILES]:
            old.unlink(missing_ok=True)


def listing() -> list[dict]:
    if not DIR.exists():
        return []
    return [
        {"name": p.name, "bytes": p.stat().st_size}
        for p in sorted(DIR.glob("*.wav"), key=lambda p: p.stat().st_mtime, reverse=True)
    ]


def path_for(name: str) -> Path | None:
    p = DIR / Path(name).name
    return p if p.suffix == ".wav" and p.is_file() else None
