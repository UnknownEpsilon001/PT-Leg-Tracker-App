"""Only public Thai Common Voice and fixed synthetic phrases. No device inputs."""
import asyncio
import hashlib
import io
import json
import time
from urllib.parse import urlsplit

import numpy as np
import requests
import soundfile as sf
import soxr

WORDS = ("เจ็บ", "หยุด")
HF = "https://datasets-server.huggingface.co"
DATASET = "Porameht/processed-cv-17-th-130k"
VOICES = (
    ("th-TH-NiwatNeural", "en-US-AndrewMultilingualNeural", "en-US-AvaMultilingualNeural"),
    ("en-US-EmmaMultilingualNeural", "en-AU-WilliamMultilingualNeural"),
    ("th-TH-PremwadeeNeural", "en-US-BrianMultilingualNeural"),
)
PROMPTS = ("เจ็บ", "หยุด", "เจ็บมาก", "หยุดก่อน", "เจ็ด", "เก็บ", "จุด", "ชุด",
           "กำลังทำงานค่ะ กรุณารอสักครู่", "วันนี้เป็นอย่างไรบ้างคะ")


def decode(data):
    x, rate = sf.read(io.BytesIO(data), dtype="float32")
    if x.ndim > 1:
        x = x.mean(1)
    if rate != 16000:
        x = soxr.resample(x, rate, 16000)
    if not 1600 <= len(x) <= 192000 or not np.isfinite(x).all() or np.std(x) < 1e-5:
        raise ValueError("bad clip")
    return (x - x.mean()) / np.std(x)


async def synth(text, voice):
    import edge_tts
    stream = edge_tts.Communicate(text, voice).stream()
    return b"".join([item["data"] async for item in stream if item["type"] == "audio"])


def cached(root, key, fetch):
    path = root / (hashlib.sha256(key.encode()).hexdigest() + ".audio")
    if path.exists():
        return decode(path.read_bytes())
    data = fetch()
    x = decode(data)
    tmp = path.with_suffix(".part")
    tmp.write_bytes(data)
    tmp.replace(path)
    return x


def public_audio(url):
    if urlsplit(url).hostname != "datasets-server.huggingface.co" or not url.startswith(HF + "/cached-assets/"):
        raise ValueError("unexpected source")
    r = requests.get(url, timeout=25)
    r.raise_for_status()
    return r.content


def rows_for(root, split, label, params, idle):
    manifest = root / f"cv17-{split}-{label}.json"
    if manifest.exists():
        return json.loads(manifest.read_text("utf8")), manifest
    for attempt in range(4):
        idle()
        try:
            url = HF + ("/rows" if label == "room" else "/filter")
            result = requests.get(url, params=params, timeout=(12, 120))
            result.raise_for_status()
            rows = result.json()["rows"]
            if not rows:
                raise ValueError("empty split")
            return rows, manifest
        except (requests.RequestException, ValueError):
            if attempt == 3:
                raise
            time.sleep(3 * (2 ** attempt))


def collect(root, idle, status):
    root.mkdir(exist_ok=True)
    sets = [{k: [] for k in ("pain", "stop", "other", "room", "ai")} for _ in VOICES]
    errors = {}
    seen = set()
    phrases = set()

    def progress():
        status("collecting", counts=[{k: len(v) for k, v in g.items()} for g in sets], errors=errors)

    def failure(source, exc):
        key = source + ":" + type(exc).__name__
        if isinstance(exc, requests.HTTPError):
            key += str(exc.response.status_code)
        errors[key] = errors.get(key, 0) + 1

    def add(i, label, x):
        h = hashlib.sha256(x.tobytes()).digest()
        if h not in seen:
            seen.add(h)
            sets[i][label].append(x)

    # Reserve the official evaluation split for human speech. Validation
    # and training never reuse an evaluation clip or its transcript.
    for i, split in ((2, "test"), (1, "dev"), (0, "train")):
        for label, word in zip(("pain", "stop", "room"), (*WORDS, None)):
            idle()
            progress()
            params = dict(dataset=DATASET, config="default", split=split, length=100)
            if word:
                params["where"] = '"sentence" LIKE ' + "'%" + word + "%'"
            try:
                rows, manifest = rows_for(root, split, label, params, idle)
            except Exception as exc:
                failure("cv", exc)
                continue
            failures = 0
            accepted = []
            for row in rows:
                idle()
                try:
                    item = row["row"]
                    text = "".join(item["sentence"].split())
                    if text in phrases or any(w in text for w in WORDS if w != word):
                        continue
                    if word and word not in text:
                        continue
                    key = f"cv17-{split}-{row['row_idx']}"
                    x = cached(root, key, lambda: public_audio(item["audio"][0]["src"]))
                    add(i, label, x)
                    accepted.append({"row_idx": row["row_idx"],
                                     "sha256": hashlib.sha256(x.tobytes()).hexdigest(),
                                     "row": {"sentence": text}})
                    if "sha256" in row and row["sha256"] != accepted[-1]["sha256"]:
                        raise ValueError("audio changed")
                    phrases.add(text)
                    if len(sets[i][label]) % 10 == 0:
                        progress()
                    if len(sets[i][label]) >= (64 if i == 0 else 30):
                        break
                except Exception as exc:
                    failure("audio", exc)
                    failures += 1
                    if failures >= 4:
                        break
            if manifest.exists() and len(accepted) != len(rows):
                raise ValueError("incomplete manifest")
            if not manifest.exists() and accepted and not failures:
                tmp = manifest.with_suffix(".tmp")
                tmp.write_text(json.dumps(accepted), encoding="utf8")
                tmp.replace(manifest)
    human = [{key: len(g[key]) for key in ("pain", "stop", "room")} for g in sets]
    for i, voices in enumerate(VOICES):
        for voice in voices:
            progress()
            failures = 0
            for j, text in enumerate(PROMPTS):
                idle()
                try:
                    x = cached(root, voice + text, lambda: asyncio.run(asyncio.wait_for(synth(text, voice), 25)))
                    if j < 4:
                        # TTS targets are development data only, never human exam cases.
                        if i < 2:
                            add(i, ("pain", "stop")[j % 2], x)
                    elif j < 8:
                        add(i, "other", x)
                    else:
                        add(i, "ai", x)
                except Exception as exc:
                    failure("tts", exc)
                    failures += 1
                    if failures >= 2:
                        break
    progress()
    return sets, human, errors
