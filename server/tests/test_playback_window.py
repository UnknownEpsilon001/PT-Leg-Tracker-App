import asyncio
from types import SimpleNamespace as NS

from app import voice
from app.playback_window import IN_FLIGHT_BYTES, WINDOW_BYTES, PlaybackWindow
from tests.test_voice import FakeSession, content, make_client, msg


def test_window_on_wire_keeps_frame_order_and_final_short_packet(clock):
    data = bytes(range(256)) * 1000 + b"ab"
    session = FakeSession([[msg(data=data), msg(server_content=content(turn_complete=True))]])
    with make_client(clock, session).websocket_connect("/api/voice?pcmWindow=1") as ws:
        seq = ws.receive_json()["pcm_seq"]
        got = bytearray()
        while len(got) < len(data):
            got.extend(ws.receive_bytes())
            if len(got) % (8 * voice.OUT_FRAME_BYTES) == 0:
                ws.send_json({"type": "pcm_ack", "seq": seq, "rx": len(got),
                              "bytes": max(0, len(got) - 120000)})
        assert bytes(got) == data
        assert ws.receive_json() == {"type": "turn_complete"}
        ws.send_json({"type": "end"})


def test_window_rejects_bad_credits_and_releases_only_consumed_data():
    async def run():
        w = PlaybackWindow(1)
        size = voice.OUT_FRAME_BYTES
        for _ in range(IN_FLIGHT_BYTES // size):
            assert await w.reserve(size, lambda: False)
        blocked = asyncio.create_task(w.reserve(size, lambda: False))
        await asyncio.sleep(0)
        for seq, rx, n in [(2, 20, 0), (1, w.sent+2, 0), (1, 20, 22),
                           (True, 20, 0), (1, 20, -2), (1, "10", 0), (1, 3, 0)]:
            w.acknowledge({"seq": seq, "rx": rx, "bytes": n})
        assert not blocked.done() and w.received == w.retired == 0
        w.acknowledge({"seq": 1, "rx": w.sent, "bytes": 0})
        assert await asyncio.wait_for(blocked, 1)
        while w.sent < WINDOW_BYTES:
            w.acknowledge({"seq": 1, "rx": w.sent, "bytes": 0})
            assert await w.reserve(size, lambda: False)
        w.acknowledge({"seq": 1, "rx": w.sent, "bytes": 0})
        blocked = asyncio.create_task(w.reserve(size, lambda: False))
        await asyncio.sleep(0)
        assert not blocked.done()
        w.acknowledge({"seq": 1, "rx": w.sent, "bytes": size})
        assert await asyncio.wait_for(blocked, 1)
        assert w.sent - w.retired == WINDOW_BYTES

    asyncio.run(run())


def test_stop_and_interrupt_bypass_full_window(clock, monkeypatch):
    from app import playback_window
    monkeypatch.setattr(playback_window, "IN_FLIGHT_BYTES", voice.OUT_FRAME_BYTES)
    frame = bytes(voice.OUT_FRAME_BYTES)

    class Interrupted(FakeSession):
        async def receive(self):
            if not self.turns:
                await asyncio.Event().wait()
            self.turns.pop()
            yield msg(data=frame * 4)
            await asyncio.sleep(0.05)
            yield msg(server_content=content(input_transcription=NS(text="เจ็บ")))
            yield msg(server_content=content(interrupted=True))
            yield msg(data=b"OK")
            yield msg(server_content=content(turn_complete=True))

    with make_client(clock, Interrupted([[]])).websocket_connect("/api/voice?pcmWindow=1") as ws:
        seq = ws.receive_json()["pcm_seq"]
        assert ws.receive_bytes() == frame
        assert ws.receive_json()["type"] == "stop_motion"
        assert ws.receive_json()["type"] == "transcript"
        assert ws.receive_json()["type"] == "interrupted"
        ws.send_json({"type": "pcm_ack", "seq": seq, "rx": len(frame), "bytes": len(frame)})
        assert ws.receive_bytes() == b"OK"
        assert ws.receive_json()["type"] == "turn_complete"
        ws.send_json({"type": "end"})


def test_legacy_and_reused_socket():
    ws = NS(state=NS(), query_params={})
    assert "pcm_seq" not in voice._ready(False, ws)
    ws.state.pcm_enabled = True
    first = voice._ready(True, ws)["pcm_seq"]
    second = voice._ready(True, ws)["pcm_seq"]
    assert first != second and ws.state.pcm_window.sent == 0
