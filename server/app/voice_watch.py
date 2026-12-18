"""Light sleep. Local recognition and opt-in admin preview only, never Gemini."""
import asyncio
import logging
import os
import threading
import time

log = logging.getLogger("uvicorn.error")
DETECT_TIMEOUT = 2.0
GUARD_TAG = b"MFG1\x00"
_model = None
_lock = threading.Lock()
# Avoid broad conversation matches such as "จุด" during background monitoring.
DANGER = ("หยุด", "เจ็บ", "ปวด", "โอ๊ย", "ไม่ไหว", "ช่วยด้วย", "พอแล้ว", "พอก่อน", "stop")
WAKE = ("น้องmedflex", "น้องเมดเฟล็กซ์", "น้องเมดเฟล็ก", "น้องเมดเฟลก")


async def deliver_stop(ws, fallback):
    """Start both delivery paths even when the socket stalls or fails."""
    direct, queued = await asyncio.gather(
        asyncio.wait_for(ws.send_json({"type": "stop_motion"}), timeout=1.0),
        asyncio.to_thread(fallback),
        return_exceptions=True,
    )
    if isinstance(direct, BaseException):
        raise direct
    if isinstance(queued, BaseException):
        raise queued
    return queued


def classify(text):
    normalized = "".join(text.lower().split())
    # Thai Whisper sometimes drops the silent ห on an isolated หยุด.
    # Do not search for this shorter spelling inside other words.
    if normalized.strip(".,!?…") == "ยุด" or any(word in normalized for word in DANGER):
        return "stop_motion"
    if any(word in normalized for word in WAKE):
        return "wake"
    return None


def load_detector():
    global _model
    with _lock:
        if _model is None:
            from faster_whisper import WhisperModel
            import numpy as np

            class MonitorModel(WhisperModel):
                def encode(self, features):
                    # Watch holds at most two seconds. Limit the encoder's
                    # trailing padding instead of processing 30 s per window.
                    return super().encode(np.ascontiguousarray(features[..., :1000]))

            _model = MonitorModel(os.environ["VOICE_WATCH_MODEL"], device="cpu",
                                  compute_type="int8", cpu_threads=2, local_files_only=True)
            if "th" not in _model.supported_languages:
                _model = None
                raise ValueError("VOICE_WATCH_MODEL must support Thai")
    return _model


def preload():
    """Load once in the background. Watch.start can retry a failed preload."""
    try:
        load_detector()
    except Exception:
        log.exception("[VOICE] monitor preload failed")


class PlaybackReference:
    """Keep enough history for the send window and two seconds of mic audio."""
    def __init__(self, seconds=4):
        self.capacity = seconds * 24000 * 2
        self.data = bytearray()
        self.last_audio = None

    def add(self, pcm):
        self.last_audio = time.monotonic()
        self.data.extend(pcm)
        del self.data[:-self.capacity]

    def recent(self):
        return self.last_audio is not None and time.monotonic() - self.last_audio <= self.capacity / 48000


def residual(samples, reference):
    """Find a delayed, scaled copy of playback. Leave unmatched mic audio alone."""
    import numpy as np

    ref = np.frombuffer(reference, dtype="<i2")
    if len(ref) < 6000 or len(samples) < 4000:
        return None
    # Mirror the board's 24 -> 16 kHz reference conversion.
    groups = ref[:len(ref) // 3 * 3].astype(np.float32).reshape(-1, 3) / 32768
    speaker = np.column_stack((groups[:, 0], (groups[:, 1] + groups[:, 2]) / 2)).ravel()
    n = len(samples) + len(speaker) - 1
    fft_size = 1 << (n - 1).bit_length()
    cross = np.fft.rfft(samples, fft_size) * np.fft.rfft(speaker[::-1], fft_size)
    correlation = np.fft.irfft(cross, fft_size)[:n]
    lag = int(np.argmax(np.abs(correlation))) - len(speaker) + 1
    start, offset = max(0, lag), max(0, -lag)
    matched = speaker[offset:offset + len(samples) - start]
    mic = samples[start:start + len(matched)]
    if len(mic) < 4000:
        return None
    energy = np.dot(matched, matched)
    product = np.dot(mic, matched)
    if energy < 1e-4 or abs(product) <= 0.17 * np.linalg.norm(mic) * np.sqrt(energy):
        return None
    result = samples.copy()
    result[start:start + len(matched)] -= np.clip(product / energy, -2, 2) * matched
    return result


def _remove_playback(samples, reference):
    # Fit the direct speaker path and at most one wall reflection. Each
    # pass independently checks correlation. Never iterate to convergence.
    clean = residual(samples, reference)
    if clean is None:
        return None
    second = residual(clean, reference)
    return second if second is not None else clean


def recognize_wake(pcm, reference=None):
    from . import wake_kws
    if reference:
        import numpy as np
        samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768
        clean = _remove_playback(samples, reference)
        if clean is not None:
            pcm = np.clip(np.rint(clean * 32768), -32768, 32767).astype("<i2").tobytes()
    return wake_kws.recognize(pcm)


def recognize(pcm, reference=None):
    import numpy as np
    samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768
    if not samples.size or np.max(np.abs(samples)) < 0.01:
        return None
    cleaned = _remove_playback(samples, reference) if reference else None
    if cleaned is not None:
        # Avoid feeding stationary background hiss left after subtracting playback
        # into a decoder prompted with pain words. Never gate the board's STOP.
        rms = np.sqrt(np.mean(cleaned[:len(cleaned) // 160 * 160].reshape(-1, 160) ** 2, axis=1))
        if np.max(rms) < max(0.008, 1.8 * np.percentile(rms, 20)):
            return None
    # Only one decoder call fits the guard deadline. Decoding the raw
    # speaker mix first could time out or mask a stop with a wake.
    return _decode(cleaned if cleaned is not None else samples)


def _decode(samples):
    segments, _ = load_detector().transcribe(
        samples, language="th", beam_size=1, condition_on_previous_text=False,
        without_timestamps=True, temperature=0.0, chunk_length=3,
        max_new_tokens=24,
        hotwords="เจ็บ ปวด หยุด ไม่ไหว ช่วยด้วย น้องเมดเฟล็กซ์",
    )
    return classify("".join(s.text for s in segments if s.no_speech_prob < 0.5))


class Watch:
    def __init__(self, ws, on_stop=None, reference=None):
        self.reference = reference
        self.on_stop = on_stop
        self.ws = ws
        self.guard_only = False
        self.loaded = False
        self.active = False
        self.task = None
        self.pcm = bytearray()
        self.after_wake = None
        self.updated = asyncio.Event()
        self.new_bytes = 0
        self.total_bytes = 0

    async def reset(self):
        self.active = False
        self.after_wake = None
        self.loaded = False
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None
        self.pcm.clear()
        self.total_bytes = 0
        self.updated.clear()
        self.new_bytes = 0

    async def start(self, guard_only=False, *, wake_kws=False):
        # Keep the tail of a word spoken across the last frame of a reply.
        if self.guard_only and self.task and not self.task.done() and not guard_only:
            self.guard_only = False
            if not self.loaded:
                return
            await self.ws.send_json({"type": "watch_ready", "audio": True})
            return
        await self.reset()
        self.guard_only = guard_only
        self.active = True
        # Only updated boards explicitly requesting wake-only mode use this
        # fallback. It cannot provide playback protection or detect pain.
        self.kws = wake_kws and not guard_only and not os.getenv("VOICE_WATCH_MODEL")
        if self.kws or os.getenv("VOICE_WATCH_MODEL"):
            self.task = asyncio.create_task(self.run())
        elif guard_only:
            await self.ws.send_json({"type": "guard_failed"})
        else:
            await self.ws.send_json({"type": "watch_ready", "audio": False})

    def confirmed_audio(self):
        # Only release new frames after the board acknowledges with resume.
        return bytes(self.after_wake or b"")

    def feed(self, data):
        if self.after_wake is not None:
            if len(data) % 2 == 0:
                self.after_wake.extend(data)
                del self.after_wake[:-16000]  # at most 500 ms of round-trip delay
            return
        if not self.task or self.task.done() or len(data) % 2:
            return
        # One rolling 2 s window, never a backlog of inference jobs.
        self.pcm.extend(data)
        del self.pcm[:-64000]
        self.new_bytes += len(data)
        self.total_bytes += len(data)
        # Retain the original 250 ms checkpoints. The 20 ms FFT grid
        # otherwise loses its alternate 10 ms phase on 100 ms ticks.
        checkpoint = self.total_bytes % 8000 < len(data)
        interval = 3200 if self.kws else 16000
        if self.new_bytes >= interval or (self.kws and checkpoint):
            self.updated.set()

    async def run(self):
        try:
            detector = recognize
            loader = load_detector
            if self.kws:
                from . import wake_kws
                loader, detector = wake_kws.weights, recognize_wake
            await asyncio.wait_for(asyncio.to_thread(loader), DETECT_TIMEOUT)
            self.loaded = True
            if not self.guard_only:
                await self.ws.send_json({"type": "watch_ready", "audio": True})
            while True:
                await self.updated.wait()
                self.updated.clear()
                self.new_bytes = 0
                guard_only = self.guard_only
                args = [bytes(self.pcm)]
                if ((guard_only or self.kws) and self.reference
                        and len(self.reference.data) >= 12000 and self.reference.recent()):
                    args.append(bytes(self.reference.data))
                action = await asyncio.wait_for(
                    asyncio.to_thread(detector, *args), DETECT_TIMEOUT
                )
                if guard_only and action == "wake":
                    continue
                if action:
                    if action == "wake":
                        # Never copy the detector window or playback guard.
                        self.after_wake = bytearray()
                    if action == "stop_motion" and self.on_stop:
                        await deliver_stop(self.ws, self.on_stop)
                    else:
                        await self.ws.send_json({"type": action})
                    # Keep PCM received during recognition or a slow socket write.
                    consumed = max(0, len(self.pcm) - self.new_bytes)
                    del self.pcm[:consumed]
                    if action == "wake":
                        return
        except Exception as exc:
            self.after_wake = None
            log.warning("[VOICE] local monitor unavailable (%s)", type(exc).__name__)
            if self.guard_only:
                await self.ws.send_json({"type": "guard_failed"})
            else:
                await self.ws.send_json({"type": "watch_ready", "audio": False, "failed": True})
