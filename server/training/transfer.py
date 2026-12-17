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


def smooth(features, width):
    # Keep context windows separate. Never pool across the overlap boundary.
    frames = features.reshape(-1, 20, features.shape[-1])
    return np.lib.stride_tricks.sliding_window_view(frames, width, axis=1).mean(-1).reshape(-1, features.shape[-1])


def pooled(data, width):
    return [(c, label, smooth(x, width)) for c, label, x in data]


def hard_pass(data, w, b, rng, idle):
    # Re-select the strongest positive or hardest negative segment for
    # each keyword and utterance. Fit a regularized classifier per word.
    for j, key in enumerate(KEYS):
        idle()
        x, y = [], []
        for i, (_, label, f) in enumerate(data):
            if i % 128 == 0:
                idle()
            logits = f @ w[:, j]
            x.append(f[logits.argmax()])
            y.append(1 if label == key else -1)
        x = np.array(x)
        y = np.array(y, dtype="f")
        weights = np.where(y > 0, 3., 1.).astype("f")
        weights *= rng.uniform(.75, 1.25, len(y))
        x = np.column_stack((x, np.ones(len(y), dtype="f")))
        xt = x.T * weights
        coef = np.linalg.solve(xt @ x + np.eye(x.shape[1], dtype="f") * .3, xt @ y)
        w[:, j] = coef[:-1]
        b[j] = coef[-1]


def refine(root, training, dev, center, spread, idle, status):
    rng = np.random.default_rng(817)
    best = -float("inf")
    with np.load(root / "transfer.npz", allow_pickle=False) as previous:
        seed = previous["w"]
    for width in (2, 3, 4, 5):
        train_rows, dev_rows = pooled(training, width), pooled(dev, width)
        w, b = seed.copy(), np.zeros(2, "f")
        for step in range(1, 13):
            hard_pass(train_rows, w, b, rng, idle)
            total = (width - 2) * 12 + step
            for margin in (0., .1, .2, .3):
                metrics = measure(dev_rows, w, b - margin)
                # Penalize every control alarm, without pooling easy and noisy cases.
                rates = [row[k][0]/row[k][1] for row in metrics.values() for k in KEYS]
                risk = max(row["negative"][0]/row["negative"][1] for row in metrics.values())
                score = np.mean(rates) + min(rates) - 2 * risk
                if passes(metrics, 5) or score > best:
                    best = score
                    best_metrics = metrics
                    np.savez(root / "pooled.npz", w=w, b=b-margin, center=center,
                             spread=spread, width=width, epoch=total)
                if passes(metrics, 5):
                    return total, width, w, b - margin
            status("validation", epoch=total, metrics=best_metrics, encoder="base-pooled")
    status("validation", epoch=total, metrics=best_metrics, encoder="base-pooled")
    return None


def train(root, idle, status):
    from corpus import collect
    if (root / "exam-used").exists():
        status("rejected", reason="fresh held-out data required")
        return
    status("loading_encoder")
    encode = embedder(root, idle)
    phrases = set()
    groups, counts, errors = collect(root / "audio", idle, status, phrases)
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
    width = 1
    if (root / "pooled-requested").exists():
        if (root / "expansion-requested").exists():
            from corpus import extra_training
            import json
            previous = json.loads((root / "pooled-result.json").read_text("utf8"))
            metrics = previous["metrics"]
            added = {key: 0 for key in KEYS}
            refined = None
            for page, clips in extra_training(root / "audio", idle, status, groups, phrases):
                more = []
                for i, (key, clip) in enumerate(clips):
                    if i % 10 == 0:
                        status("extract_train", done=i, page=page, added=added)
                    added[key] += 1
                    more.append(("quiet", key, encode(clip)))
                    cond = ("room", "both", "ai", "both")[i % 4]
                    mixed, bg = mix(clip, groups[0], cond, rng)
                    more.extend([(cond, key, encode(mixed)), (cond, "control", encode(bg))])
                scale(more, center, spread)
                training.extend(more)
                refined = refine(root, training, dev, center, spread, idle, status)
                if refined is not None:
                    break
                metrics = json.loads((root / "status.json").read_text("utf8"))["metrics"]
            if refined is None:
                status("rejected", reason="public training batches exhausted",
                       metrics=metrics, added=added, encoder="base-pooled")
                return
        else:
            refined = refine(root, training, dev, center, spread, idle, status)
            if refined is None:
                import json
                metrics = json.loads((root / "status.json").read_text("utf8"))["metrics"]
                status("rejected", reason="new training data required", epoch=48,
                       metrics=metrics, encoder="base-pooled")
                return
        epoch, width, w, b = refined
    for epoch in range(1, 201) if width == 1 else ():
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
    if width != 1:
        exam = pooled(exam, width)
    final = measure(exam, w, b)
    model = root / ("pooled.npz" if width != 1 else "transfer.npz")
    status("qualified" if passes(final) else "rejected", metrics=final, human=counts,
           sha256=hashlib.sha256(model.read_bytes()).hexdigest(), epoch=epoch)
