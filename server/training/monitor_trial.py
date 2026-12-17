"""Run the monitor decoder on public and synthesized sound. No live sockets."""
import json
import os
import time

import numpy as np
import soxr

if __package__:
    from . import corpus, echo_trial, recipe
else:
    import corpus
    import echo_trial
    import recipe


def pcm(x):
    return np.clip(np.rint(x * 1311), -32768, 32767).astype("<i2").tobytes()


def detect(module, audio, speaker, idle, times):
    ref = soxr.resample(speaker.astype("f"), 16000, 24000) if speaker is not None else None
    # End a two-second window every 500 ms. Simulate a 200 ms playback queue.
    for end in range(8000, len(audio)+8000, 8000):
        idle()
        frame = np.pad(audio[max(0, end-32000):end], (0, max(0, end-len(audio))))
        reference = None
        if ref is not None:
            right = min(len(ref), (end+3200)*3//2)
            reference = pcm(ref[max(0, right-96000):right])
        start = time.monotonic()
        action = module.recognize(pcm(frame), reference)
        elapsed = time.monotonic()-start
        times.append(elapsed)
        if elapsed > module.DETECT_TIMEOUT:
            return "timeout"
        if action == "stop_motion":
            return action
    return None


def run(root, idle, status):
    if (root / "exam-used").exists():
        status("rejected", reason="fresh held-out data required")
        return
    previous = json.loads((root / "echo-result.json").read_text("utf8"))
    status("loading_encoder")
    # Only this worker sees the test configuration.
    models = list((root / "encoder").glob("models--Systran--faster-whisper-base/snapshots/*/model.bin"))
    if not models:
        from faster_whisper.utils import download_model
        model_dir = download_model("base", cache_dir=str(root / "encoder"), local_files_only=True)
    else:
        model_dir = str(max(models, key=lambda p: p.stat().st_mtime).parent)
    os.environ["VOICE_WATCH_MODEL"] = model_dir
    module = echo_trial.monitor_module()
    module.load_detector()
    groups, human, errors = corpus.collect(root / "audio", idle, status)
    if errors:
        status("insufficient_data", human=human, errors=errors)
        return
    group = groups[1]
    examples = []
    for key in recipe.KEYS:
        examples.extend(("human_"+key, x) for x in group[key][:human[1][key]])
        examples.extend(("tts_"+key, x) for x in group[key][human[1][key]:])
    examples.extend(("negative", x) for key in ("other", "ai", "room") for x in group[key])
    times, metrics = [], {}
    rng = np.random.default_rng(791)
    for condition in recipe.CONDITIONS:
        row = metrics[condition] = {"timeouts": 0}
        for i, (kind, x) in enumerate(examples):
            if i % 4 == 0:
                status("monitor_trial", condition=condition, done=i, total=len(examples), monitor=metrics)
            source = []
            audio, _ = recipe.mix(x, group, condition, rng, playback=source)
            outcome = detect(module, audio, source[0] if source else None, idle, times)
            tally = row.setdefault(kind, [0, 0])
            tally[0] += int(outcome == "stop_motion")
            tally[1] += 1
            row["timeouts"] += int(outcome == "timeout")
    status("rejected", reason="offline monitor diagnostics only", monitor=metrics,
           windows=len(times), p95_ms=round(1000*np.percentile(times, 95)),
           metrics=previous["metrics"], comparison=previous["comparison"])
