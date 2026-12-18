# [TH] เทสตัวกรองความถี่สูงผ่านของเสียงไมค์: ปิดแล้วเสียงต้องไม่เปลี่ยน เปิดแล้วต้องได้ผลเท่ากัน
#      ไม่ว่าลูกข่ายจะแบ่งข้อความอย่างไร และแต่ละบทสนทนาไม่ใช้สถานะร่วมกัน
# Mic high-pass filter: off leaves the audio byte-identical; on gives the same
# result however the client splits its messages, and conversations share no state.
import math
from array import array

from app import audio_filter

from tests.test_voice import FakeSession, make_client


def tone(hz: float, n: int, amp: int = 8000, dc: int = 0) -> bytes:
    return array("h", (int(dc + amp * math.sin(2 * math.pi * hz * i / 16000)) for i in range(n))).tobytes()


def peak(pcm: bytes) -> int:
    return max(abs(s) for s in array("h", pcm))


def relay(clock, messages) -> bytes:
    """Sends the messages through one conversation, returns what reached Gemini."""
    session = FakeSession([])
    client = make_client(clock, session)
    with client.websocket_connect("/api/voice?deviceId=d1") as ws:
        assert ws.receive_json() == {"type": "ready"}
        for m in messages:
            ws.send_bytes(m)
        ws.send_text('{"type": "end"}')
        assert ws.receive()["type"] == "websocket.close"
    return b"".join(session.audio)


AUDIO = tone(1000, 5000, dc=3000) + tone(50, 3001)  # odd sample count, ends mid-chunk


def uneven(data: bytes) -> list[bytes]:
    cuts = [0, 1, 333, 3201, 3202, 9999, len(data)]  # odd-byte splits included
    return [data[a:b] for a, b in zip(cuts, cuts[1:])]


def test_filter_off_forwards_audio_unchanged(clock, monkeypatch):
    monkeypatch.delenv("VOICE_SERVER_FILTER", raising=False)
    assert relay(clock, [AUDIO]) == AUDIO


def test_filter_on_is_the_same_however_messages_are_split(clock, monkeypatch):
    monkeypatch.setenv("VOICE_SERVER_FILTER", "1")
    whole = relay(clock, [AUDIO])
    assert len(whole) == len(AUDIO)  # end-of-stream flush still sends the tail
    assert whole != AUDIO
    # A second conversation starts from fresh filter state: same input, same output.
    assert relay(clock, uneven(AUDIO)) == whole


def test_highpass_cuts_rumble_and_keeps_speech():
    hp = audio_filter.HighPass()
    low = hp.process(tone(40, 16000))[16000:]  # skip the first half second
    hp = audio_filter.HighPass()
    speech = hp.process(tone(1000, 16000))[16000:]
    assert peak(low) < 8000 * 0.2
    assert peak(speech) > 8000 * 0.95


def test_highpass_removes_dc_and_clamps():
    out = audio_filter.HighPass().process(array("h", [20000] * 8000).tobytes())
    assert abs(array("h", out)[-1]) < 50
    loud = audio_filter.HighPass().process(array("h", [-32768, 32767] * 100).tobytes())
    assert len(loud) == 400  # clamped to int16, not overflowed


def test_highpass_carries_state_across_chunks():
    data = tone(300, 4000, dc=2000)
    whole = audio_filter.HighPass().process(data)
    hp = audio_filter.HighPass()
    assert hp.process(data[:1000]) + hp.process(data[1000:]) == whole


# --- Noise suppression (NOISE_FILTER) ---
# [TH] ตัวตัดเสียงรบกวน: rnnoise เป็นค่าเริ่มต้น ตัวที่โหลดไม่ได้ต้องส่งเสียงผ่านไปตามเดิม


def noisy_speech(seconds: float = 2.0) -> bytes:
    """Half a second of hiss, then a voiced-like tone burst under the same hiss."""
    import random

    rnd = random.Random(0)
    n = int(16000 * seconds)
    hiss = [rnd.gauss(0, 600) for _ in range(n)]
    voiced = tone(220, n - 8000, amp=6000)
    v = array("h", bytes(16000) + voiced)
    return array("h", (max(-32768, min(32767, int(h + s))) for h, s in zip(hiss, v))).tobytes()


def rms(pcm: bytes) -> float:
    s = array("h", pcm)
    return math.sqrt(sum(x * x for x in s) / max(len(s), 1))


def test_noise_filter_defaults_to_rnnoise(monkeypatch):
    monkeypatch.delenv("NOISE_FILTER")
    assert audio_filter.noise_filter_name() == "rnnoise"


def test_noise_filter_off_and_unknown_give_none(monkeypatch):
    for name in ("off", "", "bogus"):
        monkeypatch.setenv("NOISE_FILTER", name)
        assert audio_filter.make_noise_filter() is None


def test_missing_library_falls_back_to_none(monkeypatch):
    monkeypatch.setenv("NOISE_FILTER", "rnnoise")

    def broken(rate):
        raise ImportError("no rnnoise here")

    monkeypatch.setattr(audio_filter, "RNNoiseFilter", broken)
    assert audio_filter.make_noise_filter() is None


def test_rnnoise_cuts_hiss_and_never_grows_the_stream(monkeypatch):
    monkeypatch.setenv("NOISE_FILTER", "rnnoise")
    monkeypatch.setenv("NOISE_MIX", "1")  # full suppression
    f = audio_filter.make_noise_filter()
    data = noisy_speech()
    out = b"".join(f.process(data[i : i + 1600]) for i in range(0, len(data), 1600))
    assert len(out) <= len(data) and len(out) % 2 == 0
    assert len(out) > len(data) - 3200  # lag stays under one 100 ms chunk
    assert rms(out[2000:14000]) < rms(data[2000:14000]) * 0.3  # hiss-only lead-in


def test_default_mix_keeps_more_of_the_voice_than_full_suppression(monkeypatch):
    monkeypatch.setenv("NOISE_FILTER", "rnnoise")
    data = noisy_speech()

    def level(mix):
        monkeypatch.setenv("NOISE_MIX", mix)
        f = audio_filter.make_noise_filter()
        out = b"".join(f.process(data[i : i + 3200]) for i in range(0, len(data), 3200))
        return rms(out[2000:14000])

    assert level("1") < level("0.5") < level("0")


def test_relay_with_rnnoise_sends_filtered_audio(clock, monkeypatch):
    monkeypatch.setenv("NOISE_FILTER", "rnnoise")
    data = noisy_speech()
    sent = relay(clock, [data])
    assert sent and sent != data


def test_deepfilter_that_cannot_load_falls_back_to_rnnoise(monkeypatch):
    monkeypatch.setenv("NOISE_FILTER", "deepfilter")

    def broken(self, rate=16000):
        raise ImportError("No module named 'df'")

    monkeypatch.setattr(audio_filter.DeepFilter, "__init__", broken)
    f = audio_filter.make_noise_filter()
    inner = getattr(f, "_inner", f)
    assert isinstance(inner, audio_filter.RNNoiseFilter)


def test_voice_resampling_preserves_onsets_and_bandwidth():
    import numpy as np

    def convert(parts):
        up = audio_filter._VoiceRate(True)
        down = audio_filter._VoiceRate(False)
        return np.concatenate([down.resample_chunk(up.resample_chunk(x)) for x in parts])

    impulse = np.zeros(800, dtype=np.int16)
    impulse[0] = 12000
    assert np.argmax(convert([impulse])) == 64
    for hz in (250, 1000, 4000, 6500, 7000):
        x = np.frombuffer(tone(hz, 8000), dtype="<i2")
        y = convert(np.split(x, 10))
        assert len(y) == len(x)
        assert np.max(np.abs(y.astype(int) - convert([x]))) <= 1
        gain = np.linalg.norm(y[200:]) / np.linalg.norm(x[136:-64])
        assert 0.9 < gain < 1.02


def test_phrase_end_needs_sustained_speech_then_a_pause():
    detector = audio_filter.PhraseEnd()
    speech, room = tone(500, 800, 6000), tone(100, 800, 700)
    for _ in range(40):
        assert not detector.feed(room, [0.1] * 5)
    for _ in range(12):
        assert not detector.feed(speech, [0.9] * 5)
    for _ in range(10):
        assert not detector.feed(room, [0.2] * 5)
    for _ in range(6):
        assert not detector.feed(speech, [0.9] * 5)
    assert sum(detector.feed(room, [0.2] * 5) for _ in range(50)) == 1
    detector.reset()
    for _ in range(30):
        assert not detector.feed(speech, [0.9] * 5)


def test_pause_flushes_once_per_wake_and_keeps_later_audio(clock, monkeypatch):
    class Filter:
        def process(self, data):
            self.speech_probabilities = [0.95 if peak(data) > 2000 else 0.1] * 5
            return data

    class Session(FakeSession):
        def __init__(self):
            super().__init__([])
            self.ends = []

        async def send_realtime_input(self, audio=None, text=None, audio_stream_end=False):
            if audio_stream_end:
                self.ends.append(len(self.audio))
            await super().send_realtime_input(audio, text)

    monkeypatch.setattr(audio_filter, "make_noise_filter", lambda rate: Filter())
    session = Session()
    client = make_client(clock, session)
    speech, room = tone(400, 800, 5000), tone(80, 800, 800)
    with client.websocket_connect("/api/voice?deviceId=noisy&standby=1") as ws:
        ws.send_json({"type": "begin", "light": True})
        assert ws.receive_json()["light"]
        for _ in range(2):
            ws.send_bytes(speech * 8 + room * 30 + speech)
            ws.send_json({"type": "watch"})
            assert ws.receive_json()["type"] == "watch_ready"
            ws.send_json({"type": "resume"})
        ws.send_json({"type": "end"})
        assert ws.receive_json()["type"] == "light_closed"
    # 16 quiet frames in an 18-frame window, repeated after resume.
    assert session.ends == [24, 63]
    assert session.audio == ([speech] * 8 + [room] * 30 + [speech]) * 2


def test_room_noise_recedes_without_muting_the_wet_speech(monkeypatch):
    import numpy as np
    monkeypatch.setenv("NOISE_FILTER", "rnnoise")
    monkeypatch.setenv("NOISE_MIX", "0.8")
    monkeypatch.setenv("VOICE_CLEAN_GAIN_DB", "9")
    f = audio_filter.make_noise_filter()
    noise = np.random.default_rng(18).normal(0, 200, 32000).astype("<i2")
    frames = [f.process(part.tobytes()) for part in noise.reshape(-1, 800)]
    assert all(len(frame) == 1600 for frame in frames)
    assert rms(b"".join(frames[-10:])) < 50
    assert f._inner.lag == 384

    class Speech:
        speech_probabilities = [0.0] * 5

        def process(self, pcm):
            return pcm

    inner = Speech()
    blend = audio_filter.Blend(inner, 0.8, 0, 0)
    frame = np.full(800, 1000, dtype="<i2").tobytes()
    for _ in range(8):
        result = blend.process(frame)
    assert 800 <= rms(result) < 850
    inner.speech_probabilities = [0.9] * 5
    assert blend.process(frame)[320:] == frame[320:]


def test_filter_produces_every_50ms_frame(monkeypatch):
    monkeypatch.setenv("NOISE_FILTER", "rnnoise")
    f = audio_filter.make_noise_filter()
    for _ in range(10):
        assert len(f.process(tone(600, 800))) == 1600


def test_clean_gain_preserves_pcm_and_limits_loud_peaks(monkeypatch):
    import numpy as np

    class Identity:
        lag = 0
        def __init__(self, rate):
            pass

        def process(self, pcm):
            return pcm

    monkeypatch.setattr(audio_filter, "RNNoiseFilter", Identity)
    monkeypatch.setenv("NOISE_FILTER", "rnnoise")
    monkeypatch.delenv("VOICE_CLEAN_GAIN_DB", raising=False)
    monkeypatch.setenv("NOISE_MAKEUP_DB", "0")
    raw = np.array([-32768, -12000, -2000, 0, 2000, 12000, 32767], dtype="<i2").tobytes()
    clean = audio_filter.make_noise_filter().process(raw)
    y = np.frombuffer(clean, dtype="<i2").astype(int)
    assert len(clean) == len(raw) and y[3] == 0
    assert 5635 <= y[4] <= 5638 and y[2] == -y[4]
    assert max(abs(y)) <= 32000 and np.all(np.diff(y) > 0)
    monkeypatch.setenv("NOISE_MAKEUP_DB", "6")
    assert audio_filter.make_noise_filter().process(raw) == clean
    monkeypatch.setenv("NOISE_MAKEUP_DB", "0")
    monkeypatch.setenv("VOICE_CLEAN_GAIN_DB", "0")
    assert audio_filter.make_noise_filter().process(raw) == raw
