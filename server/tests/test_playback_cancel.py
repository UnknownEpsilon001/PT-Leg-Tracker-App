import asyncio
from pathlib import Path
from threading import Event

from app import music, playback_window, voice
from tests.test_voice import FakeSession, call, content, make_client, msg


def test_stop_audio_discards_blocked_reply_and_preserves_next(clock, monkeypatch):
    frame = b"a" * voice.OUT_FRAME_BYTES
    monkeypatch.setattr(playback_window, "IN_FLIGHT_BYTES", len(frame))
    resume = Event()

    class Delayed(FakeSession):
        async def receive(self):
            if not self.turns:
                await asyncio.Event().wait()
            self.turns.pop()
            yield msg(data=frame * 3)
            while not resume.is_set():
                await asyncio.sleep(.005)
            yield msg(data=b"old!")
            yield msg(server_content=content(turn_complete=True))
            yield msg(data=b"next")
            yield msg(server_content=content(turn_complete=True))

    with make_client(clock, Delayed([[]])).websocket_connect("/api/voice?pcmWindow=1") as ws:
        seq = ws.receive_json()["pcm_seq"]
        assert ws.receive_bytes() == frame
        ws.send_json({"type": "stop_audio"})
        ws.send_json({"type": "pcm_ack", "seq": seq, "rx": len(frame), "bytes": len(frame)})
        assert ws.receive().get("text") == '{"type":"interrupted"}'
        resume.set()
        assert ws.receive_json()["type"] == "turn_complete"
        assert ws.receive_bytes() == b"next"
        assert ws.receive_json()["type"] == "turn_complete"
        ws.send_json({"type": "end"})


def test_short_song_stoppable_while_sender_waits_for_credit(clock, monkeypatch):
    frame = bytes(voice.OUT_FRAME_BYTES)
    monkeypatch.setattr(playback_window, "IN_FLIGHT_BYTES", len(frame))
    monkeypatch.setattr(music, "pick", lambda: Path("unused.wav"))
    monkeypatch.setattr(music, "load_pcm", lambda path: frame * 4)
    session = FakeSession([[call("play_music")], [msg(server_content=content(turn_complete=True))]])
    with make_client(clock, session).websocket_connect("/api/voice?deviceId=short&pcmWindow=1") as ws:
        seq = ws.receive_json()["pcm_seq"]
        assert ws.receive_json()["type"] == "turn_complete"
        assert ws.receive_bytes() == frame
        ws.send_json({"type": "stop_audio"})
        ws.send_json({"type": "pcm_ack", "seq": seq, "rx": len(frame), "bytes": len(frame)})
        assert ws.receive().get("text") == '{"type":"interrupted"}'
        ws.send_json({"type": "end"})
    assert "short" not in music.active
