"""Optional high-pass filter for mic audio on its way to Gemini.

A second-order Butterworth high-pass cuts the low rumble a running motor puts
into the mic, below the range speech needs. It is not noise suppression: hiss
and voices pass through; the noise filters further down handle those.
VOICE_SERVER_FILTER=1 in server/.env turns it on.

Each conversation gets its own HighPass, because the filter carries state from
one chunk to the next.

[TH] ตัวกรองความถี่สูงผ่าน (high-pass) แบบเลือกเปิดได้ สำหรับเสียงไมค์ก่อนส่งให้ Gemini
     ตัดเสียงหึ่งความถี่ต่ำจากมอเตอร์ซึ่งต่ำกว่าช่วงที่เสียงพูดใช้ ไม่ใช่การตัดเสียงรบกวน
     เสียงซ่าและเสียงคนอื่นยังผ่านได้ ส่วนนั้นเป็นหน้าที่ของตัวตัดเสียงรบกวนด้านล่าง
     เปิดด้วย VOICE_SERVER_FILTER=1 ใน server/.env แต่ละบทสนทนาใช้ตัวกรองของตัวเอง
     เพราะตัวกรองจำค่าจากก้อนก่อนหน้า
"""

import logging
import math
import os
import sys
from array import array
from functools import lru_cache

CUTOFF_HZ = 120.0


def enabled() -> bool:
    return os.environ.get("VOICE_SERVER_FILTER") == "1"


class HighPass:
    """16-bit mono PCM in, same length out. Feed it whole samples only."""

    def __init__(self, rate: int = 16000, cutoff: float = CUTOFF_HZ):
        # RBJ audio EQ cookbook high-pass, Q = 1/sqrt(2) (Butterworth).
        w0 = 2 * math.pi * cutoff / rate
        cos_w0 = math.cos(w0)
        alpha = math.sin(w0) / math.sqrt(2)
        a0 = 1 + alpha
        self.b0 = (1 + cos_w0) / 2 / a0
        self.b1 = -(1 + cos_w0) / a0
        self.b2 = self.b0
        self.a1 = -2 * cos_w0 / a0
        self.a2 = (1 - alpha) / a0
        self.z1 = self.z2 = 0.0

    def process(self, pcm: bytes) -> bytes:
        samples = array("h", pcm)
        if sys.byteorder == "big":
            samples.byteswap()
        b0, b1, b2, a1, a2 = self.b0, self.b1, self.b2, self.a1, self.a2
        z1, z2 = self.z1, self.z2
        for i, x in enumerate(samples):
            y = b0 * x + z1  # direct form II transposed
            z1 = b1 * x - a1 * y + z2
            z2 = b2 * x - a2 * y
            samples[i] = max(-32768, min(32767, round(y)))
        self.z1, self.z2 = z1, z2
        if sys.byteorder == "big":
            samples.byteswap()
        return samples.tobytes()


# --- Noise suppression ---------------------------------------------------------
# NOISE_FILTER in server/.env picks one: "rnnoise" (default), "deepfilter", or
# "off". Both models run at 48 kHz, so the 16 kHz mic audio is resampled up and
# back. A filter whose library is missing logs once and passes audio through:
# a broken install must never stop the assistant.
# [TH] เลือกตัวตัดเสียงรบกวนด้วย NOISE_FILTER ใน server/.env: "rnnoise" (ค่าเริ่มต้น), "deepfilter" หรือ "off"
#      ทั้งสองแบบทำงานที่ 48 kHz จึงแปลงเสียงไมค์ 16 kHz ขึ้นแล้วแปลงกลับ
#      ถ้าไลบรารีไม่ได้ติดตั้ง จะบันทึก log ครั้งเดียวแล้วส่งเสียงผ่านไปตามเดิม ไม่ให้ผู้ช่วยเสียงใช้งานไม่ได้

log = logging.getLogger("uvicorn.error")
NOISE_RATE = 48000


def noise_filter_name() -> str:
    return os.environ.get("NOISE_FILTER", "rnnoise").strip().lower()


# Noise suppression also removes some of the speaker's own voice, mostly quiet
# or distant speech, and a speech recogniser then mishears. NOISE_MIX blends the
# unfiltered audio back in: 1.0 = filtered only (strongest suppression), 0.0 =
# unfiltered. NOISE_MAKEUP_DB adds gain after the blend to bring the level back.
# [TH] การตัดเสียงรบกวนตัดเสียงผู้พูดไปด้วยบางส่วน โดยเฉพาะเสียงเบาหรือไกลไมค์ ทำให้ AI ฟังผิด
#      NOISE_MIX ผสมเสียงต้นฉบับกลับเข้าไป: 1.0 = เสียงที่กรองแล้วล้วน 0.0 = ไม่กรอง
#      NOISE_MAKEUP_DB เพิ่มความดังหลังผสม
def noise_mix() -> float:
    try:
        return max(0.0, min(1.0, float(os.environ.get("NOISE_MIX", "0.5"))))
    except ValueError:
        return 0.5


def noise_makeup_db() -> float:
    try:
        return max(0.0, min(12.0, float(os.environ.get("NOISE_MAKEUP_DB", "0"))))
    except ValueError:
        return 0.0


def clean_gain_db() -> float:
    """Desired total speech boost in dB, including any existing makeup."""
    try:
        value = float(os.environ.get("VOICE_CLEAN_GAIN_DB", "9"))
        return max(0.0, min(12.0, value)) if math.isfinite(value) else 9.0
    except ValueError:
        return 9.0


def make_noise_filter(rate: int = 16000):
    """A fresh noise filter for one conversation, or None when off or unavailable."""
    name = noise_filter_name()
    # deepfilter that cannot load (no Windows wheel for Python 3.13, no model) falls
    # back to rnnoise, so a broken install never means no filtering at all.
    # [TH] ถ้า deepfilter โหลดไม่ได้ จะถอยไปใช้ rnnoise แทน ไม่ปล่อยให้ไม่มีการกรองเลย
    for candidate in ("deepfilter", "rnnoise") if name == "deepfilter" else (name,):
        try:
            if candidate in ("rnnoise", "deepfilter"):
                inner = RNNoiseFilter(rate) if candidate == "rnnoise" else DeepFilter(rate)
                mix, makeup = noise_mix(), max(noise_makeup_db(), clean_gain_db())
                log.info("[VOICE] noise filter %s on, mix %.2f, makeup %.0f dB", candidate, mix, makeup)
                if mix >= 1.0 and makeup == 0.0:
                    return inner
                return Blend(inner, mix, makeup, inner.lag)
        except Exception as exc:  # ImportError, a missing DLL or model download
            if candidate == "deepfilter":
                log.warning("[VOICE] noise filter deepfilter unavailable, using rnnoise: %s", exc)
                continue
            log.warning("[VOICE] noise filter %s unavailable, sending audio as is: %s", candidate, exc)
            return None
    if name not in ("off", ""):
        log.warning("[VOICE] unknown NOISE_FILTER %r, sending audio as is", name)
    return None


class PhraseEnd:
    """One endpoint per S3 listening turn, based on 50 ms CLEAN frames."""

    def __init__(self):
        self.reset()

    def reset(self):
        self.levels = []
        self.tail = []
        self.sent = False

    def feed(self, chunk, probabilities):
        if self.sent or len(chunk) != 1600 or len(probabilities) != 5:
            return False
        import numpy as np

        x = np.frombuffer(chunk, dtype="<i2").astype(np.float32)
        rms = float(np.sqrt(np.mean(x * x)))
        speech = sorted(probabilities)[2] >= 0.65
        if speech and rms >= 120:
            self.levels.append(rms)
            self.levels = sorted(self.levels, reverse=True)[:4]
        if len(self.levels) < 4:
            return False
        # Use sustained speech as reference. Ignore brief ticks in a pause,
        # but don't treat a single loud impact as the end of a sentence.
        reference = self.levels[-1]
        self.tail.append((rms, speech))
        self.tail = self.tail[-18:]
        if len(self.tail) < 18:
            return False

        def quiet(frame):
            level, voiced = frame
            return level < reference * (0.22 if voiced else 0.42)

        if sum(map(quiet, self.tail)) < 16 or not all(map(quiet, self.tail[-4:])):
            return False
        self.sent = True
        return True


class Blend:
    """Mixes a filter's output with the original audio, delayed to line up.

    The filter chain delays the audio by `lag` samples (the resamplers), so the
    original is delayed the same amount before mixing; otherwise the two copies
    would comb-filter each other. Output length always equals the filter's.
    """

    def __init__(self, inner, mix: float, makeup_db: float, lag: int):
        import numpy as np

        self._np, self._inner, self._mix = np, inner, mix
        self._gain = 10 ** (makeup_db / 20)
        self._dry = np.zeros(lag, dtype=np.int16)
        self._hold = 0
        self._room_gain = 1.0
        self.speech_probabilities = ()

    def process(self, pcm: bytes) -> bytes:
        np = self._np
        wet = np.frombuffer(self._inner.process(pcm), dtype="<i2").astype(np.float32)
        self._dry = np.concatenate([self._dry, np.frombuffer(pcm, dtype="<i2")])
        dry = self._dry[: len(wet)].astype(np.float32)
        self._dry = self._dry[len(wet) :]
        # RNNoise already suppresses room sound on the wet path. Avoid
        # amplifying it again through the dry blend between phrases.
        probabilities = getattr(self._inner, "speech_probabilities", ())
        self.speech_probabilities = probabilities
        if probabilities and self._mix and len(wet) == 160 * len(probabilities):
            for i, probability in enumerate(probabilities):
                if probability >= 0.65:
                    self._hold = 25  # 250 ms for quiet endings
                target = 1.0 if self._hold else max(0.15, self._room_gain - 0.08)
                self._hold = max(0, self._hold - 1)
                if self._room_gain != 1.0 or target != 1.0:
                    block = dry[i * 160:(i + 1) * 160]
                    if target == self._room_gain:
                        block *= target
                    else:
                        block *= np.linspace(self._room_gain, target, 160, dtype=np.float32)
                self._room_gain = target
        out = (self._mix * wet + (1 - self._mix) * dry) * self._gain
        # Linear gain for ordinary speech, smooth peaks above -3 dBFS.
        # No per-frame normalization, no added delay or gain jumps at boundaries.
        if self._gain > 1:
            peaks = np.abs(out) > 23000
            if peaks.any():
                loud = out[peaks]
                out[peaks] = np.copysign(23000 + 9000 * np.tanh((np.abs(loud) - 23000) / 9000), loud)
        return np.clip(out, -32768, 32767).astype("<i2").tobytes()


@lru_cache(maxsize=8)
def _resampler_lag(rate: int) -> int:
    """Samples at `rate` that an up-and-back resample delays an impulse by."""
    import numpy as np
    import soxr

    up = soxr.ResampleStream(rate, NOISE_RATE, 1, dtype="int16")
    down = soxr.ResampleStream(NOISE_RATE, rate, 1, dtype="int16")
    x = np.zeros(rate, dtype=np.int16)
    x[rate // 2] = 20000
    out = np.concatenate([down.resample_chunk(up.resample_chunk(x[i : i + 1600])) for i in range(0, rate, 1600)])
    return max(0, int(np.argmax(np.abs(out))) - rate // 2)


@lru_cache(maxsize=1)
def _voice_kernel():
    """48 kHz low-pass for 16 kHz speech, 2 ms of delay per direction."""
    import numpy as np

    ticks = np.arange(-96, 97)
    kernel = np.sinc(ticks * (2 * 7400 / NOISE_RATE)) * np.kaiser(len(ticks), 8)
    return (kernel / kernel.sum()).astype(np.float32)


class _VoiceRate:
    """Exact 3:1 conversion without waiting for a second network frame."""

    def __init__(self, up):
        import numpy as np

        self.up = up
        self.kernel = _voice_kernel() * (3 if up else 1)
        self.history = np.zeros(len(self.kernel) - 1, dtype=np.float32)

    def resample_chunk(self, samples):
        import numpy as np

        if not len(samples):
            return samples
        if self.up:
            expanded = np.zeros(len(samples) * 3, dtype=np.float32)
            expanded[::3] = samples
            samples = expanded
        else:
            # RNNoise emits whole 480-sample frames.
            if len(samples) % 3:
                raise ValueError("incomplete 48 kHz frame")
        x = np.concatenate((self.history, samples))
        self.history[:] = x[-len(self.history):]
        y = np.convolve(x, self.kernel, mode="valid")
        if not self.up:
            y = y[::3]
        return np.clip(np.rint(y), -32768, 32767).astype(np.int16)


class _Resampled:
    """16-bit mono PCM at `rate` in, same out, through a 48 kHz `_process`.
    Streaming resamplers keep their state between chunks, so output may lag
    input by a few ms; it is never longer than what came in.
    """

    def __init__(self, rate: int):
        import numpy as np
        import soxr

        self._np = np
        self.lag = _resampler_lag(rate)
        self._up = soxr.ResampleStream(rate, NOISE_RATE, 1, dtype="int16")
        self._down = soxr.ResampleStream(NOISE_RATE, rate, 1, dtype="int16")

    def process(self, pcm: bytes) -> bytes:
        np = self._np
        x = np.frombuffer(pcm, dtype="<i2").astype(np.int16)
        hi = self._process(self._up.resample_chunk(x))
        return self._down.resample_chunk(hi).astype("<i2").tobytes()


class RNNoiseFilter(_Resampled):
    """RNNoise: small and fast, good on steady noise (fans, hum, hiss)."""

    def __init__(self, rate: int = 16000):
        if rate == 16000:
            import numpy as np

            self._np = np
            self._up = _VoiceRate(True)
            self._down = _VoiceRate(False)
            # This RNNoise build emits speech two 10 ms frames behind
            # the input. Align the dry copy with it before mixing.
            self.lag = (len(_voice_kernel()) - 1) // 3 + 320
            self.speech_probabilities = []
        else:
            super().__init__(rate)
        from pyrnnoise import rnnoise

        self._rn = rnnoise
        self._state = rnnoise.create()
        self._pending = self._np.zeros(0, dtype=self._np.int16)

    def _process(self, x):
        np = self._np
        buf = np.concatenate([self._pending, x])
        n = len(buf) - len(buf) % self._rn.FRAME_SIZE
        out = []
        probabilities = []
        for i in range(0, n, self._rn.FRAME_SIZE):
            frame, probability = self._rn.process_mono_frame(self._state, buf[i:i + self._rn.FRAME_SIZE])
            out.append(frame)
            probabilities.append(probability)
        if hasattr(self, "speech_probabilities"):
            self.speech_probabilities = probabilities
        self._pending = buf[n:]
        return np.concatenate(out) if out else np.zeros(0, dtype=np.int16)

    def __del__(self):
        state = getattr(self, "_state", None)
        if state:
            self._rn.destroy(state)


_df_model = None  # one DeepFilterNet model per process: loading takes seconds


class DeepFilter(_Resampled):
    """DeepFilterNet3: heavier, better on changing noise (chatter, a TV).

    The model runs on a sliding window: each chunk is enhanced together with
    the last DF_CONTEXT_SEC before it, and only the new part is kept. That gives
    its recurrent layers context without sharing state between conversations.
    """

    DF_CONTEXT_SEC = 0.5

    def __init__(self, rate: int = 16000):
        super().__init__(rate)
        global _df_model
        import torch
        from df.enhance import ModelParams, enhance, init_df
        from libdf import DF

        if _df_model is None:
            _df_model = init_df(log_level="WARNING")[0]
        p = ModelParams()
        self._torch, self._enhance, self._p, self._DF = torch, enhance, p, DF
        self._history = self._np.zeros(0, dtype=self._np.float32)

    def _process(self, x):
        np = self._np
        if len(x) == 0:
            return x
        p = self._p
        new = x.astype(np.float32) / 32768
        win = np.concatenate([self._history, new])
        state = self._DF(
            sr=p.sr, fft_size=p.fft_size, hop_size=p.hop_size,
            nb_bands=p.nb_erb, min_nb_erb_freqs=p.min_nb_freqs,
        )
        with self._torch.no_grad():
            out = self._enhance(_df_model, state, self._torch.from_numpy(win)[None]).numpy()[0]
        self._history = win[-int(self.DF_CONTEXT_SEC * NOISE_RATE) :]
        return np.clip(out[-len(new) :] * 32768, -32768, 32767).astype(np.int16)
