"""Hear a board's voice conversation live on this PC, and watch how the sound looks.

  .venv\\Scripts\\python scripts\\listen_live.py

Always on: it reconnects by itself, so leave it running, wake the board, speak.
Two meters stay on screen the whole time:
  RAW    the board's mic as received (the board's own noise suppression is already applied)
  CLEAN  the same audio after the server's noise filter, which is what Gemini hears
and one of the streams is audible. Press  r = hear RAW,  c = hear CLEAN,  a = hear the AI
reply,  m = mute,  q = quit.

Each meter shows the level of the last 100 ms in dBFS (0 = full scale, quiet room is about
-60, speech about -30 to -15), the loudest sample, and a bar. Close to 0 dB means clipping.

Keys come from scripts\\remote.env (copy remote.env.example) or the environment:
MEDFLEX_ADMIN_KEY, MEDFLEX_API_TOKEN, optional MEDFLEX_SERVER.
"""
import argparse
import asyncio
import json
import math
import msvcrt
import os
import re
import sys
import time
from pathlib import Path
from urllib.parse import quote

import numpy as np
import sounddevice as sd
import websockets

MAX_BEHIND = 0.35  # seconds of audio allowed to queue before skipping ahead
STREAMS = {"raw": "in", "clean": "sent", "ai": "out"}
state = {"hear": "raw", "level": {}, "last": {}}


def load_env_file() -> None:
    path = Path(__file__).with_name("remote.env")
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        m = re.match(r"^\s*(MEDFLEX_[A-Z_]+)\s*=\s*(.+?)\s*$", line)
        if m and m.group(1) not in os.environ:
            os.environ[m.group(1)] = m.group(2)


def measure(pcm: bytes) -> tuple[float, float]:
    x = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
    if x.size == 0:
        return -90.0, -90.0
    rms = float(np.sqrt(np.mean(x * x)))
    peak = float(np.max(np.abs(x)))
    db = lambda v: 20 * math.log10(v) if v > 1e-5 else -90.0
    return db(rms), db(peak)


def bar(db: float, width: int = 16) -> str:
    n = max(0, min(width, int((db + 60) / 60 * width)))
    return "#" * n + "-" * (width - n)


async def follow(url: str, headers: dict, name: str, gain: float) -> None:
    kind = STREAMS[name]
    delay = 1
    while True:
        try:
            async with websockets.connect(f"{url}&stream={kind}", additional_headers=headers, max_size=None) as ws:
                delay = 1
                out = None
                async for msg in ws:
                    if isinstance(msg, str):
                        rate = json.loads(msg).get("rate", 16000)
                        out = sd.RawOutputStream(samplerate=rate, channels=1, dtype="int16", latency="low")
                        out.start()
                        play_end, bps = 0.0, rate * 2
                        continue
                    state["level"][name] = measure(msg)
                    state["last"][name] = time.monotonic()
                    if out is not None and state["hear"] == name:
                        # The board sends what it recorded while connecting faster than real
                        # time. Playing all of it in order would keep this PC that far behind
                        # for the whole talk, so skip ahead when more than MAX_BEHIND is queued.
                        # [TH] บอร์ดส่งเสียงที่อัดไว้ระหว่างต่อเน็ตมาเร็วกว่าเวลาจริง ถ้าเล่นทั้งหมดจะช้าไปตลอดทั้งการคุย จึงข้ามเมื่อค้างมากเกินไป
                        now = time.monotonic()
                        play_end = max(play_end, now)
                        if play_end - now > MAX_BEHIND:
                            state["skipped"] = state.get("skipped", 0) + len(msg) / bps
                            continue
                        play_end += len(msg) / bps
                        data = msg
                        if gain != 1.0:
                            pcm = np.frombuffer(msg, dtype=np.int16).astype(np.float32) * gain
                            data = np.clip(pcm, -32768, 32767).astype(np.int16).tobytes()
                        out.write(data)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            state["error"] = str(exc)[:60]
        await asyncio.sleep(delay)
        delay = min(delay * 2, 15)


async def screen() -> None:
    while True:
        now = time.monotonic()
        parts = []
        for name, label in (("raw", "RAW "), ("clean", "CLEAN"), ("ai", "AI  ")):
            lv = state["level"].get(name)
            live = lv is not None and now - state["last"].get(name, 0) < 0.6
            mark = ">" if state["hear"] == name else " "
            if live:
                parts.append(f"{mark}{label} {lv[0]:5.0f} dB pk{lv[1]:4.0f} [{bar(lv[0], 10)}]")
            else:
                parts.append(f"{mark}{label}   (quiet){' ' * 20}")
        skipped = state.get("skipped", 0)
        tail = f" skipped {skipped:.1f}s" if skipped else ""
        sys.stdout.write("\r" + " | ".join(parts) + tail + "  ")
        sys.stdout.flush()
        await asyncio.sleep(0.1)


async def keys() -> None:
    names = {"r": "raw", "c": "clean", "a": "ai", "m": None}
    while True:
        while msvcrt.kbhit():
            ch = msvcrt.getwch().lower()
            if ch == "q":
                raise KeyboardInterrupt
            if ch in names:
                state["hear"] = names[ch]
        await asyncio.sleep(0.05)


async def run(args, url: str, headers: dict) -> None:
    tasks = [
        asyncio.create_task(follow(url, headers, "raw", args.gain)),
        asyncio.create_task(follow(url, headers, "clean", args.gain)),
        asyncio.create_task(follow(url, headers, "ai", args.gain)),
        asyncio.create_task(screen()),
        asyncio.create_task(keys()),
    ]
    try:
        await asyncio.gather(*tasks)
    finally:
        for t in tasks:
            t.cancel()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--device", default="default", help="device code, default 'default'")
    ap.add_argument("--hear", default="raw", choices=["raw", "clean", "ai"], help="which stream is audible at start")
    ap.add_argument("--gain", type=float, default=1.0, help="volume multiplier, e.g. 3 for a quiet mic")
    args = ap.parse_args()
    load_env_file()
    key = os.environ.get("MEDFLEX_ADMIN_KEY")
    if not key:
        print("Set MEDFLEX_ADMIN_KEY (and MEDFLEX_API_TOKEN) in scripts\\remote.env first.")
        return 1
    state["hear"] = args.hear
    base = os.environ.get("MEDFLEX_SERVER", "https://medflex.dpdns.org").rstrip("/")
    url = re.sub(r"^http", "ws", base) + f"/api/admin/listen?deviceId={quote(args.device)}"
    headers = {"X-Admin-Key": key}
    if os.environ.get("MEDFLEX_API_TOKEN"):
        headers["Authorization"] = f"Bearer {os.environ['MEDFLEX_API_TOKEN']}"
    print("Always on. Wake the board and speak.  r=hear RAW  c=hear CLEAN  a=hear AI  m=mute  q=quit")
    try:
        asyncio.run(run(args, url, headers))
    except KeyboardInterrupt:
        pass
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
