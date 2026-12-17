"""Hear a board's voice conversation live on this PC, and watch how the sound looks.

  .venv\\Scripts\\python scripts\\listen_live.py

Always on: it reconnects by itself, so leave it running, wake the board, speak.
Three meters stay on screen the whole time:
  RAW    the board's mic as received (the board's own noise suppression is already applied)
  CLEAN  the same audio after the server's noise filter, which is what Gemini hears
and one of the streams is audible. Press  r = hear RAW,  c = hear CLEAN,  a = hear the AI
reply,  m = mute,  q = quit. Captions remain visible while muted.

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
import queue
import threading
import os
import re
import sys
import time
from pathlib import Path
from urllib.parse import quote

import numpy as np
import sounddevice as sd
import websockets

MAX_BEHIND = 1.2  # hard bound for a frozen device or network
CATCH_UP = 0.24  # drop quiet frames first when the network delivers a burst
STREAMS = {"raw": "in", "clean": "sent", "ai": "out"}
state = {"hear": "raw", "level": {}, "last": {}, "status": {}, "frames": {}}
audio = queue.Queue(maxsize=32)


def playback():
    """One output for the selected stream. PortAudio writes must not stall WebSockets."""
    out = None
    rate = retry = last_write = 0
    try:
        while True:
            frame = audio.get()
            if frame is None:
                break
            name, hz, received, data = frame
            now = time.monotonic()
            if name != state["hear"] or now < retry:
                continue
            age = now - received
            if age > MAX_BEHIND or (age > CATCH_UP and measure(data)[1] < -52):
                state["skipped"] = state.get("skipped", 0) + 1
                continue
            # Absorb jitter only at the start of a talk spurt, never per frame.
            if now - last_write > 0.35 and age < 0.08 and audio.empty():
                time.sleep(0.08 - age)
                if name != state["hear"]:
                    continue
            try:
                if out is None or rate != hz:
                    if out is not None:
                        out.close()
                    out = sd.RawOutputStream(samplerate=hz, channels=1, dtype="int16", latency="low")
                    out.start()
                    rate = hz
                out.write(data)
                last_write = time.monotonic()
                state["played"] = state.get("played", 0) + 1
                state.pop("output_error", None)
            except Exception as exc:
                state["output_error"] = type(exc).__name__
                if out is not None:
                    out.close(ignore_errors=True)
                out = None
                retry = now + 1
    finally:
        if out is not None:
            out.close(ignore_errors=True)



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
            state["status"][name] = "connecting"
            async with websockets.connect(
                f"{url}&stream={kind}", additional_headers=headers, max_size=131072,
                ping_interval=10, ping_timeout=10, open_timeout=10, close_timeout=2,
            ) as ws:
                fmt = json.loads(await asyncio.wait_for(ws.recv(), 5))
                rate = int(fmt["rate"])
                if fmt.get("stream") != kind or rate not in (16000, 24000):
                    raise ValueError("unexpected audio format")
                delay = 1
                state["status"][name] = "ready"
                if name == "clean":
                    state.pop("mode", None)
                async for msg in ws:
                    if isinstance(msg, str) and name == "clean":
                        event = json.loads(msg)
                        if event.get("type") == "mode":
                            state["mode"] = "WAKE ONLY" if event["watch"] else "TO AI"
                        continue
                    if not isinstance(msg, bytes) or not msg or len(msg) % 2:
                        continue
                    now = time.monotonic()
                    state["level"][name] = measure(msg)
                    state["last"][name] = now
                    state["frames"][name] = state["frames"].get(name, 0) + 1
                    if state["hear"] != name:
                        continue
                    if gain != 1.0:
                        pcm = np.frombuffer(msg, dtype=np.int16).astype(np.float32) * gain
                        msg = np.clip(pcm, -32768, 32767).astype(np.int16).tobytes()
                    if audio.full():
                        try:
                            audio.get_nowait()
                            state["skipped"] = state.get("skipped", 0) + 1
                        except queue.Empty:
                            pass
                    audio.put_nowait((name, rate, now, msg))
                state["status"][name] = "closed, retrying"
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            state["status"][name] = "retry " + type(exc).__name__
        await asyncio.sleep(delay)
        delay = min(delay * 2, 5)


async def captions(url, headers):
    """Independent stream so a muted listener can still see both sides."""
    delay = 1
    while True:
        try:
            async with websockets.connect(
                f"{url}&stream=text", additional_headers=headers,
                ping_interval=10, ping_timeout=10, open_timeout=10, close_timeout=2,
            ) as ws:
                if json.loads(await asyncio.wait_for(ws.recv(), 5)).get("stream") != "text":
                    raise ValueError("unexpected text stream")
                state["captions"] = "พร้อม"
                delay = 1
                role = None
                async for raw in ws:
                    event = json.loads(raw)
                    kind = event.get("type")
                    if kind != "transcript":
                        finish_text()
                        role = None
                        if kind in ("interrupted", "gap", "session_end"):
                            display_text({"interrupted": "พูดแทรก", "gap": "ข้อความขาดช่วง",
                                          "session_end": "จบการสนทนา"}[kind], "")
                            finish_text()
                        continue
                    who = event.get("role")
                    if who not in ("user", "ai"):
                        continue
                    text = "".join(c if c.isprintable() else " " for c in event["text"])
                    if not text:
                        continue
                    label = "AI ได้ยิน" if who == "user" else "AI ตอบ"
                    display_text(label if role != who else None, text)
                    role = who
            state["captions"] = "ขาดการเชื่อมต่อ"
        except Exception as exc:
            state["captions"] = "เชื่อมใหม่ " + type(exc).__name__
        finally:
            finish_text()
        await asyncio.sleep(delay)
        delay = min(delay * 2, 8)


def finish_text():
    if state.pop("writing", False):
        print(flush=True)


def display_text(label, text):
    if label is not None:
        finish_text()
        width = os.get_terminal_size().columns - 1 if sys.stdout.isatty() else 140
        sys.stdout.write("\r" + " " * width + "\r" + time.strftime("%H:%M:%S") + "  " + label + "   ")
    state["writing"] = True
    sys.stdout.write(text)
    sys.stdout.flush()


async def screen() -> None:
    while True:
        if state.get("writing"):
            await asyncio.sleep(.1)
            continue
        now = time.monotonic()
        parts = []
        for name, label in (("raw", "RAW "), ("clean", "CLEAN"), ("ai", "AI  ")):
            lv = state["level"].get(name)
            status = state["status"].get(name, "connecting")
            age = now - state["last"].get(name, 0)
            mark = ">" if state["hear"] == name else " "
            if status != "ready":
                info = status
            elif lv is None:
                info = "ready, waiting"
            elif age < 0.8:
                info = f"{lv[0]:.0f}dB [{bar(lv[0], 8)}]"
            else:
                info = f"ready, last {int(age)}s"
            parts.append(f"{mark}{label} {info[:21]:21} {state['frames'].get(name, 0)}")
        tail = state.get("output_error") or f"played {state.get('played', 0)}"
        if state.get("skipped"):
            tail += f" skip {state['skipped']}"
        mode = state.get("mode", "MIC")
        if now - state["last"].get("clean", 0) >= 0.8:
            mode = "AI AUDIO" if now - state["last"].get("ai", 0) < 0.8 else "NO AUDIO"
        caption = state.get("captions", "เชื่อมต่อ")
        line = f"{mode:9} | ข้อความ {caption} | " + " | ".join(parts) + " | " + tail
        width = os.get_terminal_size().columns - 1 if sys.stdout.isatty() else 140
        sys.stdout.write("\r" + line[:width].ljust(width))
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
    player = threading.Thread(target=playback, daemon=True)
    player.start()
    tasks = [
        asyncio.create_task(follow(url, headers, "raw", args.gain)),
        asyncio.create_task(follow(url, headers, "clean", args.gain)),
        asyncio.create_task(follow(url, headers, "ai", args.gain)),
        asyncio.create_task(captions(url, headers)),
        asyncio.create_task(screen()),
        asyncio.create_task(keys()),
    ]
    try:
        await asyncio.gather(*tasks)
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.to_thread(audio.put, None)
        await asyncio.to_thread(player.join, 2)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--device", default="default", help="device code, default 'default'")
    ap.add_argument("--hear", default="raw", choices=["raw", "clean", "ai", "mute"], help="which stream is audible at start")
    ap.add_argument("--gain", type=float, default=1.0, help="volume multiplier, e.g. 3 for a quiet mic")
    ap.add_argument("--watch", action="store_true", help="Include Light Sleep preview on RAW and CLEAN")
    args = ap.parse_args()
    load_env_file()
    key = os.environ.get("MEDFLEX_ADMIN_KEY")
    if not key:
        print("Set MEDFLEX_ADMIN_KEY (and MEDFLEX_API_TOKEN) in scripts\\remote.env first.")
        return 1
    state["hear"] = None if args.hear == "mute" else args.hear
    base = os.environ.get("MEDFLEX_SERVER", "https://medflex.dpdns.org").rstrip("/")
    url = re.sub(r"^http", "ws", base) + f"/api/admin/listen?deviceId={quote(args.device)}"
    if args.watch:
        url += "&watch=1&mode=1"
        print("Light Sleep preview enabled. Only conversation audio goes to the AI.")
    headers = {"X-Admin-Key": key}
    if os.environ.get("MEDFLEX_API_TOKEN"):
        headers["Authorization"] = f"Bearer {os.environ['MEDFLEX_API_TOKEN']}"
    print("Live monitor. Wake the board and speak.  r=hear RAW  c=hear CLEAN  a=hear AI  m=mute  q=quit")
    try:
        asyncio.run(run(args, url, headers))
    except KeyboardInterrupt:
        pass
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
