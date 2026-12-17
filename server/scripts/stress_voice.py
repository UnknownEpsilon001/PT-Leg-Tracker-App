"""Offline replay. Run from server/ with an isolated Thai เจ็บ clip and cached model.

python scripts/stress_voice.py path/to/pain.mp3 --model base
Requires ffmpeg, numpy and faster-whisper. No network, device or database.
"""
import argparse
import asyncio
import os
from pathlib import Path
import subprocess
import sys
import time

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app import voice_watch


def read(path):
    pcm = subprocess.check_output([
        "ffmpeg", "-nostdin", "-loglevel", "error", "-i", str(path),
        "-ar", "16000", "-ac", "1", "-f", "s16le", "-",
    ])
    x = np.frombuffer(pcm, dtype="<i2").astype("float32")
    if not x.size or not np.max(np.abs(x)):
        raise ValueError(f"empty clip {path}")
    return x / np.max(np.abs(x))


def window(x, offset):
    out = np.zeros(32000)
    n = min(len(x), len(out) - offset)
    out[offset:offset + n] = x[:n]
    return out


class Sink:
    def __init__(self):
        self.events = []
        self.started = time.monotonic()

    async def send_json(self, data):
        self.events.append((data["type"], round(time.monotonic() - self.started, 3)))


async def replay(pcm, speaker):
    sink = Sink()
    ref = voice_watch.PlaybackReference()
    # The relay knows the clean output, not its position, gain or delay at the mic.
    up = np.interp(np.arange(0, len(speaker), 2 / 3), np.arange(len(speaker)), speaker)
    ref.add((up * 24000).astype("<i2").tobytes())
    watch = voice_watch.Watch(sink, reference=ref)
    await watch.start(guard_only=True)
    try:
        for i in range(40):
            watch.feed(pcm[1600 * i:1600 * (i + 1)])
            await asyncio.sleep(max(0, sink.started + (i + 1) * 0.05 - time.monotonic()))
        await asyncio.sleep(voice_watch.DETECT_TIMEOUT + 0.1)
        return sink.events
    finally:
        await watch.reset()


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pain", type=Path)
    parser.add_argument("--speaker", type=Path, default=ROOT.parent / "firmware/sd/sounds/start.wav")
    parser.add_argument("--model", default="base")
    args = parser.parse_args()
    os.environ["VOICE_WATCH_MODEL"] = args.model
    pain_clip = read(args.pain)
    original = read(args.speaker)
    speaker = window(original, 1200)
    voice_watch.load_detector()
    failures = 0
    # Relative amplitudes after peak normalization, not calibrated acoustic levels.
    cases = [
        (13, 6000, 0.01, 0.05, 1), (13, 6000, 0.04, 0.30, 1),
        (13, 6000, 0.08, 0.80, 1), (13, 6000, 0.05, 0.45, 0),
        (17, 1000, 0.02, 0.10, 1), (39, 11000, 0.03, 0.30, 1),
        (51, 3600, 0.05, 0.60, 1), (104, 13700, 0.08, 0.80, 1),
        (31, 5000, 0.05, 0.10, 0), (72, 10000, 0.08, 0.80, 0),
    ]
    for seed, offset, noise, echo, pain in cases:
        speech = window(pain_clip, offset)
        x = pain * speech + echo * speaker + np.random.default_rng(seed).normal(0, noise, 32000)
        events = await replay((np.clip(x, -1, 1) * 24000).astype("<i2").tobytes(), original)
        expected = ["stop_motion"] if pain else []
        ok = [kind for kind, _ in events] == expected
        failures += int(not ok)
        print(f"noise={noise} echo={echo} pain={pain} events={events} pass={ok}", flush=True)
    return failures


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
