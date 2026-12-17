"""Train a two-keyword detector. Exports candidates only, never commands a device."""
import hashlib
import json
import time
import numpy as np

CONDITIONS = ("quiet", "room", "ai", "both")
KEYS = ("pain", "stop")
RATE = 16000
VERSION = 1


def passes(metrics, minimum=20):
    for condition in CONDITIONS:
        for key in KEYS:
            hits, total = metrics.get(condition, {}).get(key, (0, 0))
            if total < minimum or not 0 <= hits <= total or hits * 100 <= 95 * total:
                return False
        false, controls = metrics[condition].get("negative", (1, 0))
        if false != 0 or controls < 2 * minimum:
            return False
    return True


def windows(x):
    """Causal 800 ms windows, evaluated every 100 ms."""
    x = np.pad(x, (6400, 6400))
    frames = np.lib.stride_tricks.sliding_window_view(x, 400)[::160]
    power = abs(np.fft.rfft(frames * np.hanning(400), 512)) ** 2
    edges = np.geomspace(4, 230, 21).round().astype(int)
    bands = np.add.reduceat(power, edges, axis=1)[:, :-1] / np.diff(edges)
    levels = np.log(1e-6 + bands)
    z = np.lib.stride_tricks.sliding_window_view(levels, 80, axis=0)[::10]
    z = z.reshape(-1, 20, 16, 5).mean(3)
    z = np.maximum(z, z.max((1, 2), keepdims=True) - 12)
    return ((z - z.mean(axis=2, keepdims=True)) / 3).reshape(-1, 320).astype("f")


def mix(x, group, condition, rng, *, playback=None):
    def segment(source):
        clips = group[source]
        clip = clips[rng.integers(len(clips))]
        return np.resize(np.roll(clip, rng.integers(len(clip))), len(x))
    bg = rng.normal(0, 0.03, len(x))
    if condition in ("room", "both"):
        bg += segment("room") * rng.uniform(0.25, 0.65)
    if condition in ("ai", "both"):
        speaker = segment("ai")
        if playback is not None:
            playback.append(speaker)
        bg += speaker * rng.uniform(0.3, 0.75)
        bg += np.roll(speaker, rng.integers(300, 1600)) * 0.12
    return x + bg, bg


def scores(w, model):
    a, b, c, d = model
    return np.maximum(0, w @ a + b) @ c + d


def evaluate(group, model, seed, idle):
    rng = np.random.default_rng(seed)
    metrics = {}
    for condition in CONDITIONS:
        results = metrics[condition] = {}
        alarms = controls = 0
        for label, key in enumerate(KEYS):
            hits = 0
            for x in group[key]:
                idle()
                audio, control = mix(x, group, condition, rng)
                # Credit the correct keyword only, never an alarm on the background.
                pred = scores(windows(audio), model).max(0)
                bad = scores(windows(control), model).max() >= 0
                hits += int(not bad and pred[label] >= 0 and pred[1 - label] < 0)
                controls += 1
                alarms += int(bad)
            results[key] = [hits, len(group[key])]
        for x in group["other"] + group["room"] + group["ai"]:
            idle()
            audio, _ = mix(x, group, condition, rng)
            alarms += int(scores(windows(audio), model).max() >= 0)
            controls += 1
        results["negative"] = [alarms, controls]
    return metrics


def epoch(group, model, rng, idle, rate):
    # Multiple-instance training. Common Voice transcripts label the utterance,
    # not each frame. Backpropagate through the highest scoring window per word.
    for step in range(40):
        idle()
        rows, labels = [], []
        for j in range(12):
            key = ("pain", "stop", "other", "room")[j % 4]
            clips = group[key]
            x = clips[rng.integers(len(clips))]
            x = np.interp(np.arange(0, len(x), rng.uniform(.88, 1.12)), np.arange(len(x)), x)
            audio, bg = mix(x, group, CONDITIONS[rng.integers(4)], rng)
            w = windows(audio)
            idx = scores(w, model).argmax(0)
            rows.extend(w[idx])
            labels.extend([int(key == k) for k in KEYS])
            if j % 4 == 0:
                negative = windows(bg)
                rows.extend(negative[scores(negative, model).argmax(0)])
                labels.extend([0, 0])
        x = np.array(rows)
        a, b, c, d = model
        h = np.maximum(0, x @ a + b)
        y = np.array(labels, dtype="f").reshape(-1, 2)
        logits = (h @ c + d).reshape(-1, 2, 2)
        error = np.zeros_like(logits)
        for k in range(2):
            error[:, k, k] = (1 / (1 + np.exp(-np.clip(logits[:, k, k], -20, 20))) - y[:, k]) * (1 + 2*y[:, k])
        delta = error.reshape(-1, 2) / len(y)
        back = (delta @ c.T) * (h > 0)
        a -= rate * (x.T @ back + .0002 * a)
        b -= rate * back.sum(0)
        c -= rate * (h.T @ delta + .0002 * c)
        d -= rate * delta.sum(0)


def train(root, idle, status):
    from corpus import collect
    from faster_whisper.vad import get_vad_model
    get_vad_model()  # Verify the packaged Silero runtime in the isolated environment.
    status("collecting")
    groups, counts, errors = collect(root / "audio", idle, status)
    train_set, dev, exam = groups
    if any(not group[key] for group in groups for key in (*KEYS, "other", "room", "ai")):
        status("insufficient_data", human=counts, errors=errors)
        return
    rng = np.random.default_rng(173)
    model = [rng.normal(0, .06, (320, 96)).astype("f"), np.zeros(96, "f"),
             rng.normal(0, .04, (96, 2)).astype("f"), np.zeros(2, "f")]
    checkpoint = root / "candidate.npz"
    start = 0
    if checkpoint.exists():
        with np.load(checkpoint, allow_pickle=False) as data:
            if data["version"] == VERSION:
                start = int(data["epoch"])
                model = [data[k] for k in "abcd"]
                rng.bit_generator.state = json.loads(str(data["rng"]))
    limit = 40
    if not all(len(dev[k]) >= 5 for k in KEYS):
        status("insufficient_data", human=counts, errors=errors)
        return
    for index in range(start, limit):
        idle()
        status("training", epoch=index+1, human=counts, errors=errors)
        epoch(train_set, model, rng, idle, .025 if index < 20 else .01)
        tmp = root / "pending.npz"
        np.savez(tmp, **dict(zip("abcd", model)), version=VERSION, epoch=index+1,
                 rng=json.dumps(rng.bit_generator.state))
        tmp.replace(checkpoint)
        metrics = evaluate(dev, model, 602, idle)
        status("validation", epoch=index+1, metrics=metrics, human=counts)
        if passes(metrics, minimum=5):
            break
        time.sleep(1)
    else:
        status("rejected", reason="validation below target", epoch=limit,
               metrics=evaluate(dev, model, 602, idle), human=counts)
        return
    if min(counts[2][k] for k in KEYS) < 20:
        status("insufficient_data", human=counts, reason="human exam requires 20 per word")
        return
    lock = root / "exam-used"
    if lock.exists():
        status("rejected", reason="fresh held-out data required")
        return
    lock.touch(exist_ok=False)
    status("exam")
    final = evaluate(exam, model, 1451, idle)
    status("qualified" if passes(final) else "rejected", metrics=final, human=counts,
           sha256=hashlib.sha256(checkpoint.read_bytes()).hexdigest(), epoch=index+1)
