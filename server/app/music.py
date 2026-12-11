"""Songs for the voice assistant: a random file from server/songlist, sent to the
board as the same 24 kHz audio the AI's voice uses.

[TH] เพลงสำหรับผู้ช่วยเสียง สุ่มไฟล์จาก server/songlist แล้วส่งให้บอร์ดเป็นเสียง 24 kHz แบบเดียวกับเสียง AI
"""

from __future__ import annotations

import os
import random
import shutil
import subprocess
from pathlib import Path

import numpy as np

MUSIC_DIR = Path(__file__).resolve().parent.parent / "songlist"
EXTENSIONS = (".wav", ".mp3", ".flac", ".ogg", ".m4a")
OUT_RATE = 24000

# device id -> function that stops that device's song. Filled by the voice relay.
# [TH] รหัสอุปกรณ์ -> ฟังก์ชันหยุดเพลงของอุปกรณ์นั้น
active: dict[str, callable] = {}


def max_seconds() -> int:
    try:
        return max(5, int(os.environ.get("MUSIC_MAX_SEC", "300")))
    except ValueError:
        return 300


def gain() -> float:
    """Volume scale, 0..1. Kept below 1 on purpose: a song holds the amp at a
    higher load than speech does.
    [TH] สเกลเสียง 0..1 ตั้งต่ำกว่า 1 โดยตั้งใจ เพลงทำให้แอมป์รับโหลดสูงกว่าเสียงพูด
    """
    try:
        return min(1.0, max(0.0, float(os.environ.get("MUSIC_GAIN", "0.5"))))
    except ValueError:
        return 0.5


def tracks(folder: Path = MUSIC_DIR) -> list[Path]:
    if not folder.is_dir():
        return []
    return sorted(p for p in folder.iterdir() if p.suffix.lower() in EXTENSIONS)


def pick(folder: Path = MUSIC_DIR, rng=random) -> Path | None:
    found = tracks(folder)
    return rng.choice(found) if found else None


def _resample(mono: np.ndarray, rate: int) -> np.ndarray:
    if rate == OUT_RATE:
        return mono
    n = int(len(mono) * OUT_RATE / rate)
    return np.interp(np.linspace(0, len(mono) - 1, n), np.arange(len(mono)), mono)


def _read_soundfile(path: Path, limit: int) -> bytes:
    import soundfile as sf

    data, rate = sf.read(str(path), dtype="float32", always_2d=True)
    mono = data.mean(axis=1)
    return _to_pcm(_resample(mono, rate)[: limit * OUT_RATE])


def _read_ffmpeg(path: Path, limit: int) -> bytes:
    exe = shutil.which("ffmpeg")
    if not exe:
        raise RuntimeError("no ffmpeg on PATH")
    out = subprocess.run(
        [exe, "-v", "error", "-i", str(path), "-t", str(limit), "-ac", "1",
         "-ar", str(OUT_RATE), "-f", "s16le", "-"],
        capture_output=True, timeout=120, check=True,
    ).stdout
    mono = np.frombuffer(out, dtype="<i2").astype(np.float32) / 32768.0
    return _to_pcm(mono)


def _to_pcm(mono: np.ndarray) -> bytes:
    pcm = np.clip(mono * gain(), -1.0, 1.0)
    return (pcm * 32767).astype("<i2").tobytes()


def load_pcm(path: Path) -> bytes:
    """The whole song as 24 kHz mono PCM16, at most MUSIC_MAX_SEC long.
    soundfile first (wav, flac, ogg, most mp3); ffmpeg for anything else.
    [TH] ทั้งเพลงเป็น PCM16 โมโน 24 kHz ยาวไม่เกิน MUSIC_MAX_SEC ใช้ soundfile ก่อน ถ้าอ่านไม่ได้ใช้ ffmpeg
    """
    limit = max_seconds()
    try:
        return _read_soundfile(path, limit)
    except Exception:
        return _read_ffmpeg(path, limit)


def stop(device_id: str) -> bool:
    fn = active.get(device_id)
    if fn is None:
        return False
    fn()
    return True
