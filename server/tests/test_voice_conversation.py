import asyncio
from types import SimpleNamespace as NS

from app import voice
from tests.test_voice import FakeSession, call, content, make_client, msg, read_until_turn_complete


def test_deadline_tracks_words_and_audio_already_queued(monkeypatch):
    now = [100.]
    monkeypatch.setattr(voice, "time", NS(monotonic=lambda: now[0]))
    timer = voice.ConversationIdle()
    assert timer.remaining() == 300
    now[0] += 299.999
    assert timer.remaining() > 0
    timer.activity()
    assert timer.remaining() == 300
    timer.activity(401.)
    now[0] = 700.999
    assert timer.remaining() > 0
    now[0] = 701.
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


def test_tool_only_stop_before_controller_session_sync(clock):
    session = FakeSession([[call("stop_session"), msg(server_content=content(turn_complete=True))]])
    client = make_client(clock, session)
    with client.websocket_connect("/api/voice?deviceId=local&standby=1") as ws:
        ws.send_json({"type": "begin", "light": True})
        assert ws.receive_json()["light"]
        assert ws.receive_json() == {"type": "stop_motion"}
        assert ws.receive_json() == {"type": "turn_complete"}
        ws.send_json({"type": "end"})
        assert ws.receive_json()["type"] == "light_closed"
    result = session.tool_responses[0][0].response
    assert not result["ok"] and "no session running" in result["reason"]


def test_stop_again_after_interruption_and_split_pain(clock):
    def words(text):
        return msg(server_content=content(input_transcription=NS(text=text)))

    session = FakeSession([[words("หยุด"), msg(server_content=content(interrupted=True)),
                            words("เจ็"), words("บแล้ว"), call("stop_session"),
                            msg(server_content=content(turn_complete=True))]])
    with make_client(clock, session).websocket_connect("/api/voice?deviceId=local") as ws:
        ws.receive_json()
        output = read_until_turn_complete(ws)
        ws.send_json({"type": "end"})
    assert output.count('{"type":"stop_motion"}') == 2


def test_pain_split_across_ai_interruption(clock):
    session = FakeSession([[
        msg(server_content=content(input_transcription=NS(text="เจ็"))),
        msg(server_content=content(interrupted=True)),
        msg(server_content=content(input_transcription=NS(text="บแล้ว"))),
        msg(server_content=content(turn_complete=True)),
    ]])
    with make_client(clock, session).websocket_connect("/api/voice?deviceId=local") as ws:
        ws.receive_json()
        output = read_until_turn_complete(ws)
        ws.send_json({"type": "end"})
    assert output.count('{"type":"stop_motion"}') == 1


def test_stop_tool_retains_fallback_on_socket_failure():
    from starlette.websockets import WebSocketDisconnect
    import pytest
    queued = []

    async def fail(message):
        assert message["type"] == "stop_motion"
        raise WebSocketDisconnect()

    session = FakeSession([[call("stop_session")]])
    with pytest.raises(WebSocketDisconnect):
        asyncio.run(voice._downlink(NS(send_json=fail), session, NS(queue_stop=queued.append), "early"))
    assert queued == ["early"]


def test_stop_wins_even_if_start_in_same_tool_batch(clock):
    for names in (("stop_session", "request_session_start"), ("request_session_start", "stop_session")):
        calls = [call(name, id=str(i)).tool_call.function_calls[0] for i, name in enumerate(names)]
        session = FakeSession([[msg(tool_call=NS(function_calls=calls)),
                                msg(server_content=content(turn_complete=True))]])
        client = make_client(clock, session)
        with client.websocket_connect("/api/voice?deviceId=d") as ws:
            ws.receive_json()
            assert ws.receive_json()["type"] == "stop_motion"
            read_until_turn_complete(ws)
            assert client.app.state.service.fetch_command("d") is None
            assert not session.tool_responses[0][names.index("request_session_start")].response["ok"]
            ws.send_json({"type": "end"})


def test_stop_queue_does_not_wait_for_stalled_socket():
    import threading
    for prompt in (call("stop_session"), msg(server_content=content(input_transcription=NS(text="เจ็บ")))):
        queued = threading.Event()
        observed = []

        async def stalled(message):
            observed.append(await asyncio.to_thread(queued.wait, 0.4))
            raise ConnectionError("stalled socket")

        async def run():
            try:
                await voice._downlink(NS(send_json=stalled), FakeSession([[prompt]]),
                                      NS(queue_stop=lambda device: queued.set()), "d")
            except ConnectionError:
                pass

        asyncio.run(run())
        assert observed == [True]


def test_bad_pain_tool_input_never_persists_or_aborts(clock):
    from app.service import SessionService
    svc = SessionService(now=clock)
    for level in ("oops", -1, 11, 4.5, True, [], {}):
        assert not voice.run_tool(svc, "d", "log_pain_report", {"level": level})["ok"]
    assert not voice.run_tool(svc, "d", "log_pain_report", {"note": []})["ok"]


def test_same_turn_stop_cannot_retarget_the_next_session(clock):
    session = FakeSession([[call("stop_session"), call("set_rep_target", {"reps": 2}),
                            msg(server_content=content(turn_complete=True))]])
    client = make_client(clock, session)
    with client.websocket_connect("/api/voice?deviceId=local") as ws:
        ws.receive_json()
        read_until_turn_complete(ws)
        assert not session.tool_responses[-1][0].response["ok"]
        assert client.app.state.service.fetch_target("local") is None
        ws.send_json({"type": "end"})
