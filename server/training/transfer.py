"""Second training pass. Frozen multilingual speech features and two trainable heads."""
import hashlib
import time
import numpy as np

if __package__:
    from .recipe import CONDITIONS, KEYS, mix, passes
else:
    from recipe import CONDITIONS, KEYS, mix, passes


def embedder(root, idle):
    from faster_whisper import WhisperModel
    model = WhisperModel("base", device="cpu", cpu_threads=2, compute_type="int8",
                         download_root=str(root / "encoder"))
    if "th" not in model.supported_languages:
        raise ValueError("Thai language unavailable")

    cache = root / "features-v1"
    cache.mkdir(exist_ok=True)

    def encode(x):
        # Two-second windows at one-second strides, independent of clip duration.
        # Pool adjacent 20 ms positions. No text or labels enter the encoder.
        name = hashlib.sha256(x.astype("<f4").tobytes()).hexdigest()
        path = cache / (name + ".npy")
        if path.is_file():
            return np.load(path, allow_pickle=False)
        padded = np.pad(x, (8000, 24000))
        parts = []
        for pos in range(0, len(padded) - 31999, 16000):
            idle()
            wave = np.clip(padded[pos:pos + 32000] * 0.04, -1, 1).astype("f")
            feature = np.ascontiguousarray(model.feature_extractor(wave)[:, :200])
            hidden = np.asarray(model.encode(feature))[0].astype("f")
            parts.append(hidden[:100].reshape(20, 5, -1).mean(axis=1))
        out = np.concatenate(parts)
        if not np.isfinite(out).all():
            raise ValueError("non-finite speech features")
        tmp = cache / "pending.npy"
        np.save(tmp, out, allow_pickle=False)
        tmp.replace(path)
        return out
    return encode


def bags(group, encode, seed, idle, status, phase, repeats):
    rng = np.random.default_rng(seed)
    data = []
    for r in range(repeats):
        for cond in CONDITIONS:
            for kind in (*KEYS, "other", "room", "ai"):
                for i, x in enumerate(group[kind]):
                    idle()
                    if i % 16 == 0:
                        status(phase, condition=cond, kind=kind, done=len(data), repeat=r+1)
                    if phase == "extract_train" and r:
                        x = np.interp(np.arange(0, len(x), rng.uniform(.9, 1.1)), np.arange(len(x)), x)
                    audio, bg = mix(x, group, cond, rng)
                    data.append((cond, kind, encode(audio)))
                    if kind in KEYS:
                        data.append((cond, "control", encode(bg)))
    return data


def measure(data, weights, bias):
    results = {c: {k: [0, 0] for k in (*KEYS, "negative")} for c in CONDITIONS}
    for condition, kind, features in data:
        fires = (features @ weights + bias).max(axis=0) >= 0
        if kind in KEYS:
            hit = fires[KEYS.index(kind)] and fires.sum() == 1
        else:
            kind, hit = "negative", fires.any()
        results[condition][kind][0] += int(hit)
        results[condition][kind][1] += 1
    return results


def scale(bags, center, spread):
    for _, _, features in bags:
        features -= center
        features /= spread
        np.clip(features, -5, 5, out=features)
        features /= np.sqrt(features.shape[1])


def optimize(data, w, b, rng, rate, idle):
    # Per-word multiple-instance objective. Highest scoring negative
    # segments are mined again after each update, using training data only.
    order = rng.permutation(len(data))
    for start in range(0, len(order), 32):
        idle()
        dw, db = np.zeros_like(w), np.zeros_like(b)
        for index in order[start:start + 32]:
            _, label, features = data[index]
            logits = features @ w + b
            for j, key in enumerate(KEYS):
                top = np.argpartition(logits[:, j], -3)[-3:]
                value = logits[top, j].mean()
                pos = label == key
                gradient = (1 / (1 + np.exp(-np.clip(value, -30, 30))) - pos) * (4 if pos else 1)
                dw[:, j] += gradient * features[top].mean(0)
                db[j] += gradient
        w -= rate * (dw / 32 + 0.0001 * w)
        b -= rate * db / 32


def train(root, idle, status):
    from corpus import collect
    if (root / "exam-used").exists():
        status("rejected", reason="fresh held-out data required")
        return
    status("loading_encoder")
    encode = embedder(root, idle)
    groups, counts, errors = collect(root / "audio", idle, status)
    if any(not g[k] for g in groups for k in (*KEYS, "room", "ai", "other")):
        status("insufficient_data", human=counts, errors=errors)
        return
    training = bags(groups[0], encode, 304, idle, status, "extract_train", 2)
    dev = bags(groups[1], encode, 602, idle, status, "extract_validation", 1)
    ref = np.concatenate([x[::5] for _, _, x in training])
    center, spread = ref.mean(0), np.maximum(ref.std(0), 1e-4)
    scale(training, center, spread)
    scale(dev, center, spread)
    rng = np.random.default_rng(305)
    w = np.zeros((len(center), 2), dtype="f")
    b = np.zeros(2, dtype="f")
    best, stale = -1, 0
    for epoch in range(1, 201):
        optimize(training, w, b, rng, 0.8 / (1 + epoch/100), idle)
        metrics = measure(dev, w, b)
        score = sum(row[k][0]/row[k][1] for row in metrics.values() for k in KEYS)
        score -= sum(row["negative"][0]/row["negative"][1] for row in metrics.values()) * 2
        if score > best or epoch == 1 or passes(metrics, 5):
            best, stale = score, 0
            best_metrics = metrics
            np.savez(root / "transfer.npz", w=w, b=b, center=center, spread=spread, epoch=epoch)
        else:
            stale += 1
        status("validation", epoch=epoch, metrics=best_metrics, encoder="base", stale=stale)
        if passes(metrics, 5):
            break
        if stale >= 40 or epoch == 200:
            status("rejected", reason="validation plateau", epoch=epoch, metrics=best_metrics, encoder="base")
            return
        time.sleep(.25)
    if min(counts[2][k] for k in KEYS) < 20:
        status("insufficient_data", human=counts)
        return
    (root / "exam-used").touch(exist_ok=False)
    exam = bags(groups[2], encode, 1451, idle, status, "exam", 1)
    scale(exam, center, spread)
    final = measure(exam, w, b)
    status("qualified" if passes(final) else "rejected", metrics=final, human=counts,
           sha256=hashlib.sha256((root / "transfer.npz").read_bytes()).hexdigest(), epoch=epoch)
