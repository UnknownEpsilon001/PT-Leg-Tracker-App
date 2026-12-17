"""Offline paired replay only. The live monitor never imports this module."""
import hashlib
import importlib.util
from pathlib import Path

import numpy as np

if __package__:
    from . import corpus, recipe, transfer
else:
    import corpus
    import recipe
    import transfer


def monitor_module():
    spec = importlib.util.spec_from_file_location(
        "monitor_replay", Path(__file__).resolve().parents[1] / "app" / "voice_watch.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def monitor_filter():
    return monitor_module().residual


def replay(mic, speaker, residual, passes=1, delay=3200):
    # Simulate 24 kHz outbound PCM and 16 kHz microphone. Keep only the last
    # four seconds of playback. No gain, reflection delay or clean mic supplied.
    import soxr
    if speaker is None:
        return mic
    ref = soxr.resample(np.asarray(speaker, dtype="f"), 16000, 24000)
    ref = np.clip(np.rint(ref * 1311), -32768, 32767).astype("<i2")
    out = np.clip(mic * .04, -1, 1).astype("f")
    for end in range(8000, len(out) + 8000, 8000):
        end = min(end, len(out))
        left = max(0, end - 32000)
        right = min(len(ref), max(0, (end + delay) * 3 // 2))
        pcm = ref[max(0, right - 96000):right].tobytes()
        block = np.clip(mic[left:end] * .04, -1, 1).astype("f")
        for _ in range(passes):
            cleaned = residual(block, pcm)
            if cleaned is None:
                break
            block = cleaned
        start = max(left, ((end - 1) // 8000) * 8000)
        out[start:end] = block[start-left:]
    return out / .04


def paired(group, encode, seed, idle, status, phase):
    rng = np.random.default_rng(seed)
    sets = {k: [] for k in ("raw", "single", "double")}
    residual = monitor_filter()
    for cond in recipe.CONDITIONS:
        for kind in (*recipe.KEYS, "other", "room", "ai"):
            for i, x in enumerate(group[kind]):
                idle()
                if i % 10 == 0:
                    status(phase, condition=cond, kind=kind, done=len(sets["raw"]))
                playback = []
                audio, bg = recipe.mix(x, group, cond, rng, playback=playback)
                examples = [(kind, audio)]
                if kind in recipe.KEYS:
                    examples.append(("control", bg))
                for label, samples in examples:
                    for n, rows in enumerate(sets.values()):
                        wave = replay(samples, playback[0], residual, n) if n and playback else samples
                        rows.append((cond, label, encode(wave).copy()))
    return sets


def train(root, idle, status):
    if (root / "exam-used").exists():
        status("rejected", reason="fresh held-out data required")
        return
    status("loading_encoder")
    encode = transfer.embedder(root, idle)
    groups, counts, errors = corpus.collect(root / "audio", idle, status)
    if errors or any(not g[k] for g in groups for k in (*recipe.KEYS, "room", "ai", "other")):
        status("insufficient_data", human=counts, errors=errors)
        return
    with np.load(root / "pooled.npz", allow_pickle=False) as previous:
        center, spread = previous["center"], previous["spread"]
        width = int(previous["width"])
        seed, bias = previous["w"], previous["b"]
    dev = paired(groups[1], encode, 602, idle, status, "extract_validation")
    baseline = {}
    for name, rows in dev.items():
        transfer.scale(rows, center, spread)
        baseline[name] = transfer.measure(transfer.pooled(rows, width), seed, bias)
    status("training", comparison=baseline)
    # Refit using train only. Include both unfiltered and cleaned mixtures.
    train_rows = transfer.bags(groups[0], encode, 304, idle, status, "extract_train", 2)
    augmented = paired(groups[0], encode, 304, idle, status, "extract_train")
    train_rows.extend(row for row in augmented["double"] if row[0] in ("ai", "both"))
    del augmented
    transfer.scale(train_rows, center, spread)
    rng = np.random.default_rng(2191)
    best = -np.inf
    path = root / "echo-candidate.npz"
    for size in (2, 3, 4, 5):
        training = transfer.pooled(train_rows, size)
        validation = transfer.pooled(dev["double"], size)
        raw = transfer.pooled(dev["raw"], size)
        w, b = seed.copy(), bias.copy()
        for step in range(12):
            transfer.hard_pass(training, w, b, rng, idle)
            for margin in (0., .1, .2, .3):
                metrics = transfer.measure(validation, w, b - margin)
                fallback = transfer.measure(raw, w, b - margin)
                both = [*metrics.values(), *fallback.values()]
                rates = [row[k][0]/row[k][1] for row in both for k in recipe.KEYS]
                score = min(rates) + np.mean(rates) - 2 * max(
                    row["negative"][0]/row["negative"][1] for row in both)
                accepted = recipe.passes(metrics, 5) and recipe.passes(fallback, 5)
                if accepted or score > best:
                    best, result, missing = score, metrics, fallback
                    np.savez(path, w=w, b=b-margin, width=size, center=center, spread=spread)
                if accepted:
                    break
            status("validation", epoch=(size-2)*12+step+1, metrics=result, comparison=baseline)
            if accepted:
                break
        if accepted:
            break
    if not accepted:
        status("rejected", reason="echo validation below target", metrics=result,
               without_reference=missing, comparison=baseline, human=counts)
        return
    if min(counts[2][k] for k in recipe.KEYS) < 20:
        status("insufficient_data", human=counts)
        return
    (root / "exam-used").touch(exist_ok=False)
    exam = paired(groups[2], encode, 1451, idle, status, "exam")
    final = {}
    for key in ("raw", "double"):
        transfer.scale(exam[key], center, spread)
        final[key] = transfer.measure(transfer.pooled(exam[key], size), w, b-margin)
    ok = all(recipe.passes(v) for v in final.values())
    status("qualified" if ok else "rejected", metrics=final["double"], without_reference=final["raw"],
           human=counts, sha256=hashlib.sha256(path.read_bytes()).hexdigest())
