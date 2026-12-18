"""WakeExtra (16 kHz PCM16), evaluated locally on overlapping 1.08 s windows."""
from functools import lru_cache
from pathlib import Path

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

_BINS = np.arange(33)
_EDGES = 4 + _BINS + 185 * _BINS**2 // 1024
_TAPER = np.minimum(1, np.minimum(np.arange(320), np.arange(319, -1, -1)) / 40)


@lru_cache(maxsize=1)
def weights():
    # Export of the controller's wake_extra_weights.h, no runtime ML dependencies.
    with np.load(Path(__file__).with_name("medflex.npz"), allow_pickle=False) as data:
        return tuple(data[name] for name in ("w1", "b1", "w2", "b2", "output", "outputBias"))


def score(pcm, *, suppress_room=False):
    x = np.frombuffer(pcm, dtype="<i2")
    n = x.size // 320 * 320
    if n < 20 * 960:
        return -100.0
    frames = x[-n:].reshape(-1, 320) * _TAPER
    power = abs(np.fft.rfft(frames, 512)) ** 2
    bands = np.add.reduceat(power, _EDGES, axis=1)[:, :-1] / np.diff(_EDGES)
    # Evaluate all three possible pooling offsets, 20 ms apart.
    energy = sliding_window_view(bands, 3, axis=0).mean(-1)
    if suppress_room:
        # Estimate steady energy separately in each frequency band. Retain
        # part of every band so a soft syllable is never fully subtracted.
        floor = np.percentile(energy, 25, axis=0)
        energy = np.maximum(energy - 1.6 * floor, energy * 0.12)
    pooled = np.log1p(energy)
    windows = sliding_window_view(pooled, 52, axis=0)[:, :, ::3].transpose(0, 2, 1)
    peak = windows.max((1, 2), keepdims=True)
    features = np.maximum(windows, peak - 13)
    features = np.clip(features - features.mean(1, keepdims=True), -7, 7)
    w1, b1, w2, b2, out, bias = weights()

    def layer(inputs, kernel, offset, step):
        blocks = sliding_window_view(inputs, 4, axis=1)[:, ::step].transpose(0, 1, 3, 2)
        flat = blocks.reshape(*blocks.shape[:2], 128)
        return np.maximum(0, flat @ kernel.reshape(-1, 128).T + offset)

    hidden = layer(layer(features, w1, b1, 2), w2, b2, 1)
    scores = (hidden.reshape(len(hidden), -1) * out).sum(1) + bias
    scores[peak.ravel() < 14] = -100
    return float(sliding_window_view(scores, 4).min(1).max())


def recognize(pcm):
    if score(pcm) >= 7.0:
        return "wake"
    if len(pcm) >= 64000 and score(pcm, suppress_room=True) >= 8.0:
        return "wake"
    if len(pcm) < 44800:
        return None
    # A second pass fits slower pronunciations into the same 1.08 s window.
    import soxr
    recent = np.frombuffer(pcm[-51200:], dtype="<i2")
    shorter = soxr.resample(recent, 16000, 14400, quality="LQ")
    return "wake" if score(shorter.tobytes()) >= 7.0 else None
