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
