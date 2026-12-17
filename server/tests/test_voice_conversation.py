import asyncio
from types import SimpleNamespace as NS

from app import voice
from tests.test_voice import FakeSession, content, make_client, msg


def test_deadline_tracks_words_and_audio_already_queued(monkeypatch):
    now = [100.]
    monkeypatch.setattr(voice, "time", NS(monotonic=lambda: now[0]))
    timer = voice.ConversationIdle()
    assert timer.remaining() == 45
    now[0] += 44.999
    assert timer.remaining() > 0
    timer.activity()
    assert timer.remaining() == 45
    timer.activity(146.)
    now[0] = 190.999
    assert timer.remaining() > 0
    now[0] = 191.
    assert timer.remaining() == 0


def test_two_questions_one_wake_then_close_to_standby(clock, monkeypatch):
    from google.genai import types  # import before the accelerated clock starts
    assert types.Blob
    monkeypatch.delenv("VOICE_WATCH_MODEL", raising=False)
    monkeypatch.setattr(voice, "CONVERSATION_IDLE_SEC", .5)
    monkeypatch.setattr(voice, "IDLE_SEC", .08)
    monkeypatch.setattr(voice.audio_filter, "make_noise_filter", lambda rate: None)

    class Conversation(FakeSession):
        async def receive(self):
            while len(self.audio) <= self.replies:
                await asyncio.sleep(.002)
            self.replies += 1
            yield msg(server_content=content(input_transcription=NS(text="คำถาม")))
            yield msg(data=b"ab" * 960)
            yield msg(server_content=content(turn_complete=True))

    session = Conversation([])
    session.replies = 0
    client = make_client(clock, session)
    with client.websocket_connect("/api/voice?deviceId=followup&standby=1") as ws:
        ws.send_json({"type": "monitor"})
        assert ws.receive_json()["light"]
        ws.send_json({"type": "watch"})
        assert ws.receive_json()["type"] == "watch_ready"
        ws.send_bytes(bytes(voice.IN_CHUNK_BYTES))
        ws.send_json({"type": "resume"})
        for _ in range(2):
            ws.send_bytes(bytes(voice.IN_CHUNK_BYTES))
            assert ws.receive_json()["type"] == "transcript"
            assert ws.receive_bytes() == b"ab" * 960
            assert ws.receive_json()["type"] == "turn_complete"
            voice.time.sleep(.12)
        assert ws.receive_json()["type"] == "light_closed"
        ws.send_json({"type": "capabilities"})
        assert ws.receive_json()["light"]
    assert len(session.audio) == session.replies == 2


def test_silent_packets_do_not_extend_deadline():
    async def run():
        timer = voice.ConversationIdle()
        timer.until = voice.time.monotonic() + .05
        received = []

        async def receive():
            await asyncio.sleep(.003)
            return {"type": "websocket.receive", "bytes": bytes(voice.IN_CHUNK_BYTES)}

        ws = NS(receive=receive, state=NS(conversation_idle=timer))
        buf = bytearray()

        async def flush(n):
            received.append(n)
            del buf[:n]

        try:
            await asyncio.wait_for(voice._uplink_loop(ws, buf, flush, "quiet"), 1)
            assert received and not timer.remaining()
        finally:
            voice._last_rx.pop("quiet", None)

    asyncio.run(run())
