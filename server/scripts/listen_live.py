"""Hear a board's voice conversation live, on this PC.

  .venv\\Scripts\\python scripts\\listen_live.py            the board's mic (stream "in")
  .venv\\Scripts\\python scripts\\listen_live.py --stream out   the AI's reply
  .venv\\Scripts\\python scripts\\listen_live.py --stream sent  what Gemini hears after the filter

Keys come from scripts\\remote.env (copy remote.env.example) or the environment:
MEDFLEX_ADMIN_KEY, MEDFLEX_API_TOKEN, optional MEDFLEX_SERVER. The audio plays
while a conversation is open; between conversations it waits. Ctrl+C quits.
"""
import argparse
import asyncio
import json
import os
import re
import sys
from pathlib import Path
from urllib.parse import quote

import sounddevice as sd
import websockets


def load_env_file() -> None:
    path = Path(__file__).with_name("remote.env")
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        m = re.match(r"^\s*(MEDFLEX_[A-Z_]+)\s*=\s*(.+?)\s*$", line)
        if m and m.group(1) not in os.environ:
            os.environ[m.group(1)] = m.group(2)


async def listen(url: str, headers: dict, gain: float) -> None:
    import numpy as np

    async with websockets.connect(url, additional_headers=headers, max_size=None) as ws:
        print("Connected. Waiting for the board to talk... (Ctrl+C to quit)")
        stream = None
        async for msg in ws:
            if isinstance(msg, str):
                rate = json.loads(msg).get("rate", 16000)
                stream = sd.RawOutputStream(samplerate=rate, channels=1, dtype="int16")
                stream.start()
                continue
            if stream is None:
                continue
            if gain != 1.0:
                pcm = np.frombuffer(msg, dtype=np.int16).astype(np.float32) * gain
                msg = np.clip(pcm, -32768, 32767).astype(np.int16).tobytes()
            stream.write(msg)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--device", default="default", help="device code, default 'default'")
    ap.add_argument("--stream", default="in", choices=["in", "sent", "out"])
    ap.add_argument("--gain", type=float, default=1.0, help="volume multiplier, e.g. 3 for a quiet mic")
    args = ap.parse_args()
    load_env_file()
    key = os.environ.get("MEDFLEX_ADMIN_KEY")
    if not key:
        print("Set MEDFLEX_ADMIN_KEY (and MEDFLEX_API_TOKEN) in scripts\\remote.env first.")
        return 1
    base = os.environ.get("MEDFLEX_SERVER", "https://medflex.dpdns.org").rstrip("/")
    ws_base = re.sub(r"^http", "ws", base)
    url = f"{ws_base}/api/admin/listen?deviceId={quote(args.device)}&stream={args.stream}"
    headers = {"X-Admin-Key": key}
    if os.environ.get("MEDFLEX_API_TOKEN"):
        headers["Authorization"] = f"Bearer {os.environ['MEDFLEX_API_TOKEN']}"
    try:
        asyncio.run(listen(url, headers, args.gain))
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        print(f"Stopped: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
