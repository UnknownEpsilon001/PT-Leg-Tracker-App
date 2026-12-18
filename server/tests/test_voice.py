# [TH] เทสตัวกลางผู้ช่วยเสียง: ใช้ Gemini ปลอม ตรวจการรวมก้อนเสียง การแบ่งเฟรม การคุมจังหวะ
#      การเรียกฟังก์ชัน และคำสั่ง voice_start โดยไม่ต่ออินเทอร์เน็ต
# Voice relay tests: a fake Gemini session checks audio chunking, frame splitting,
# pacing, tool calls and the voice_start command without any network.
import asyncio
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace as NS

import pytest
from fastapi.testclient import TestClient

from app import db, voice
from app.main import create_app
from app.service import ConflictError, SessionService


def content(**kw):
    fields = dict(
        input_transcription=None,
        output_transcription=None,
        interrupted=False,
        turn_complete=False,
    )
    fields.update(kw)
    return NS(**fields)


def msg(data=None, tool_call=None, server_content=None):
    return NS(data=data, tool_call=tool_call, server_content=server_content)


def call(name, args=None, id="c1"):
    return msg(tool_call=NS(function_calls=[NS(name=name, args=args or {}, id=id)]))


class FakeSession:
    """Replays scripted turns, records what the relay sent to Gemini."""

    def __init__(self, turns):
        self.turns = list(turns)
        self.audio = []
        self.tool_responses = []
        self.texts = []

    async def send_realtime_input(self, audio=None, text=None):
        if audio is not None:
            self.audio.append(audio.data)
        if text is not None:
            self.texts.append(text)

    async def send_tool_response(self, function_responses):
        self.tool_responses.append(function_responses)

    async def receive(self):
        if not self.turns:
            await asyncio.sleep(3600)  # a quiet Gemini: wait for the client
        for m in self.turns.pop(0):
            yield m


def make_client(clock, session=None, fail=False):
    @asynccontextmanager
    async def connect():
        if fail:
            raise RuntimeError("no key")
        yield session

    return TestClient(create_app(service=SessionService(now=clock), voice_connect=connect))


def read_until_turn_complete(ws):
    out = []
    while True:
        m = ws.receive()
        if m.get("bytes") is not None:
            out.append(m["bytes"])
        else:
            out.append(m["text"])
            if '"turn_complete"' in m["text"]:
                return out


def test_tool_call_audio_frames_and_mic_chunks(clock):
    reply = bytes(range(256)) * 12  # 3072 bytes: one full frame plus a remainder
    session = FakeSession(
        [
            [call("get_session_status")],
            [
                msg(data=reply),
                msg(server_content=content(output_transcription=NS(text="ยังไม่เริ่มค่ะ"))),
                msg(server_content=content(turn_complete=True)),
            ],
        ]
    )
    client = make_client(clock, session)
    with client.websocket_connect("/api/voice?deviceId=d1") as ws:
        assert ws.receive_json() == {"type": "ready"}
        ws.send_bytes(b"\x01\x00" * 1700)  # 3400 bytes: two 50 ms chunks + 200 left
        out = read_until_turn_complete(ws)
        ws.send_text('{"type": "end"}')
        assert ws.receive()["type"] == "websocket.close"

    frames = [o for o in out if isinstance(o, bytes)]
    assert [len(f) for f in frames] == [voice.OUT_FRAME_BYTES, len(reply) - voice.OUT_FRAME_BYTES]
    assert b"".join(frames) == reply
    assert '{"type":"transcript","role":"ai","text":"ยังไม่เริ่มค่ะ"}' in [
        o.replace(" ", "") for o in out if isinstance(o, str)
    ]
    assert [len(a) for a in session.audio] == [1600, 1600, 200]
    status = session.tool_responses[0][0]
    assert status.id == "c1"
    assert status.response["state"] == "idle"


def test_reply_audio_is_paced(clock, monkeypatch):
    monkeypatch.setattr(voice, "OUT_LEAD_SEC", 0.1)
    half_second = b"\x00\x00" * (voice.OUT_RATE // 2)
    session = FakeSession(
        [[msg(data=half_second), msg(server_content=content(turn_complete=True))]]
    )
    client = make_client(clock, session)
    with client.websocket_connect("/api/voice") as ws:
        ws.receive_json()
        started = time.monotonic()
        read_until_turn_complete(ws)
        took = time.monotonic() - started
        ws.send_text('{"type": "end"}')
        assert ws.receive()["type"] == "websocket.close"
    # 0.5 s of audio with a 0.1 s lead cannot go out in much under 0.4 s
    assert took >= 0.3


def test_interrupted_is_forwarded(clock):
    session = FakeSession(
        [[msg(server_content=content(interrupted=True)), msg(server_content=content(turn_complete=True))]]
    )
    client = make_client(clock, session)
    with client.websocket_connect("/api/voice") as ws:
        ws.receive_json()
        assert ws.receive_json() == {"type": "interrupted"}
        assert ws.receive_json() == {"type": "turn_complete"}
        ws.send_text('{"type": "end"}')
        assert ws.receive()["type"] == "websocket.close"


def test_gemini_unavailable_tells_client(clock):
    client = make_client(clock, fail=True)
    with client.websocket_connect("/api/voice") as ws:
        assert ws.receive_json() == {"type": "ready"}  # sent before Gemini is reached
        assert ws.receive_json() == {"type": "error", "code": "ai_unavailable"}


def test_second_conversation_for_a_device_is_busy(clock):
    session = FakeSession([])  # stays quiet, so the first conversation stays open
    client = make_client(clock, session)
    with client.websocket_connect("/api/voice?deviceId=d1") as first:
        first.receive_json()
        with client.websocket_connect("/api/voice?deviceId=d1") as second:
            assert second.receive_json() == {"type": "error", "code": "busy"}
        with client.websocket_connect("/api/voice?deviceId=d2") as other:
            assert other.receive_json() == {"type": "ready"}
            other.send_text('{"type": "end"}')
        first.send_text('{"type": "end"}')
    # closed conversations free their slot
    with client.websocket_connect("/api/voice?deviceId=d1") as again:
        assert again.receive_json() == {"type": "ready"}
        again.send_text('{"type": "end"}')


def test_idle_client_is_dropped_and_frees_its_slot(clock, monkeypatch):
    monkeypatch.setattr(voice, "IDLE_SEC", 0.2)
    client = make_client(clock, FakeSession([]))
    with client.websocket_connect("/api/voice?deviceId=d1") as ws:
        ws.receive_json()
        assert ws.receive()["type"] == "websocket.close"  # sent nothing, got dropped
    with client.websocket_connect("/api/voice?deviceId=d1") as ws:
        assert ws.receive_json() == {"type": "ready"}
        ws.send_text('{"type": "end"}')
        assert ws.receive()["type"] == "websocket.close"


def test_hung_gemini_connect_times_out(clock, monkeypatch):
    monkeypatch.setattr(voice, "CONNECT_TIMEOUT_SEC", 0.2)

    @asynccontextmanager
    async def hang():
        await asyncio.sleep(3600)
        yield None

    client = TestClient(create_app(service=SessionService(now=clock), voice_connect=hang))
    with client.websocket_connect("/api/voice") as ws:
        assert ws.receive_json() == {"type": "ready"}  # sent before Gemini is reached
        assert ws.receive_json() == {"type": "error", "code": "ai_unavailable"}


# --- tools ---

def test_start_tool_queues_voice_start_and_reports_conflict(clock):
    svc = SessionService(now=clock)
    assert voice.run_tool(svc, "d1", "request_session_start", {}) ["ok"] is True
    assert svc.poll_command("d1")["command"] == "voice_start"
    again = voice.run_tool(svc, "d1", "request_session_start", {})
    assert again == {"ok": False, "reason": "start already queued"}


def test_start_tool_refuses_when_device_reports_a_block(clock):
    svc = SessionService(now=clock)
    svc.handle_heartbeat("idle", 0, 0, 10, "d1", start_block="no_display")
    res = voice.run_tool(svc, "d1", "request_session_start", {})
    assert res["ok"] is False and "screen" in res["reason"]
    assert svc.poll_command("d1")["command"] is None
    svc.handle_heartbeat("idle", 0, 0, 10, "d1", start_block="")
    assert voice.run_tool(svc, "d1", "request_session_start", {})["ok"] is True


def test_heartbeat_endpoint_carries_start_block(clock):
    svc = SessionService(now=clock)
    client = TestClient(create_app(service=svc))
    body = {"state": "idle", "deviceId": "d1", "startBlock": "fault"}
    assert client.post("/api/device/heartbeat", json=body).status_code == 200
    assert svc.start_block("d1") == "fault"


def test_stop_words_match_sound_alikes_and_spaced_text():
    for heard in ("หยุด ๆ", "จุด ๆ", "Stop", "พอ แค่ นี้", "พอแล้วครับ"):
        assert voice.is_stop_words(heard), heard
    for heard in ("สวัสดีครับ", "พอดีเลย", "ทำอะไรอยู่"):
        assert not voice.is_stop_words(heard), heard


def test_stop_tool_cancels_unfetched_voice_start(clock):
    svc = SessionService(now=clock)
    svc.queue_start("d1", command="voice_start")
    assert voice.run_tool(svc, "d1", "stop_session", {})["ok"] is True
    assert svc.poll_command("d1")["command"] is None


def test_stop_tool_stops_a_fetched_voice_start(clock):
    # The device may already be counting down, so it needs a stop.
    svc = SessionService(now=clock)
    svc.queue_start("d1", command="voice_start")
    svc.poll_command("d1")
    voice.run_tool(svc, "d1", "stop_session", {})
    assert svc.poll_command("d1")["command"] == "stop"


def test_pain_tool_records_report_against_running_session(clock):
    svc = SessionService(now=clock)
    session_id = svc.handle_event("started", 0, 0, "d1")
    assert voice.run_tool(svc, "d1", "log_pain_report", {"level": 6, "note": "เจ็บเข่า"}) == {"ok": True}
    [row] = db.list_pain_reports("d1")
    assert (row["session_id"], row["level"], row["note"]) == (session_id, 6, "เจ็บเข่า")


def test_unknown_tool_is_refused(clock):
    svc = SessionService(now=clock)
    assert voice.run_tool(svc, "d1", "launch", {})["ok"] is False


# --- voice_start in the session service ---

def test_voice_start_shows_starting_and_blocks_app_start(clock):
    svc = SessionService(now=clock)
    svc.queue_start("d1", command="voice_start")
    assert svc.current("d1")["state"] == "starting"
    with pytest.raises(ConflictError):
        svc.queue_start("d1")


def test_started_event_clears_pending_voice_start(clock):
    svc = SessionService(now=clock)
    svc.queue_start("d1", command="voice_start")
    svc.handle_event("started", 0, 0, "d1")
    assert svc.poll_command("d1")["command"] is None


# --- knowledge, rep target, history ---

def test_prompt_carries_the_app_articles():
    knowledge = voice.load_knowledge()
    assert "ข้อเข่าเสื่อมคืออะไร" in knowledge
    assert knowledge in voice.SYSTEM


def test_missing_knowledge_file_still_gives_a_prompt(tmp_path):
    assert voice.load_knowledge(tmp_path / "nope.json") == ""
    assert voice.build_prompt("") == voice.BASE_PROMPT


def test_rep_target_tool_sets_target_within_limits(clock):
    svc = SessionService(now=clock)
    assert voice.run_tool(svc, "d1", "set_rep_target", {"reps": 12}) == {"ok": True, "targetReps": 12}
    assert svc.current("d1")["targetReps"] == 12
    for bad in (0, 100, -3, "lots", None):
        assert voice.run_tool(svc, "d1", "set_rep_target", {"reps": bad})["ok"] is False
    assert svc.current("d1")["targetReps"] == 12


def test_history_tool_covers_30_days_of_this_machine(clock):
    svc = SessionService(now=clock)
    day = 86400
    clock.advance(40 * day)
    svc.handle_event("started", 0, 0, "d1")
    svc.handle_event("stopped", 600, 9, "d1")  # 40 days before "now": dropped
    clock.advance(20 * day)
    svc.handle_event("started", 0, 0, "d1")
    svc.handle_event("stopped", 900, 15, "d1")
    svc.handle_event("started", 0, 0, "d2")
    svc.handle_event("stopped", 300, 5, "d2")  # another machine: dropped
    svc.report_pain(4, "ตึงเข่า", "d1")
    clock.advance(20 * day)

    h = voice.run_tool(svc, "d1", "get_history", {})
    assert h["sessionCount"] == 1 and h["totalReps"] == 15
    assert h["sessions"][0]["minutes"] == 15.0
    assert [p["level"] for p in h["painReports"]] == [4]
    assert h["days"] == 30


# --- after-session check-in ---

def test_checkin_opens_with_a_system_message_about_the_session(clock):
    svc = SessionService(now=clock)
    svc.handle_event("started", 0, 0, "d1")
    clock.advance(600)
    svc.handle_event("stopped", 600, 12, "d1")
    session = FakeSession([])
    client = TestClient(create_app(service=svc, voice_connect=_connect(session)))
    with client.websocket_connect("/api/voice?deviceId=d1&checkin=1") as ws:
        assert ws.receive_json() == {"type": "ready"}
        ws.send_text('{"type": "end"}')
        assert ws.receive()["type"] == "websocket.close"
    [opening] = session.texts
    assert opening.startswith("[ข้อความจากระบบ")
    assert "12 รอบ" in opening and "10 นาที" in opening


def test_plain_conversation_sends_no_opening(clock, monkeypatch):
    monkeypatch.setenv("VOICE_GREETING", "")  # the greeting has its own tests
    session = FakeSession([])
    client = make_client(clock, session)
    with client.websocket_connect("/api/voice?deviceId=d1") as ws:
        ws.receive_json()
        ws.send_text('{"type": "end"}')
        ws.receive()
    assert session.texts == []


def test_report_after_session_links_to_it_for_15_minutes(clock):
    svc = SessionService(now=clock)
    sid = svc.handle_event("started", 0, 0, "d1")
    svc.handle_event("stopped", 300, 5, "d1")
    clock.advance(14 * 60)
    svc.report_pain(3, "ตึงนิดหน่อย", "d1")
    clock.advance(2 * 60)
    svc.report_pain(2, "ช่วงเย็น", "d1")
    first, second = db.list_pain_reports("d1")
    assert first["session_id"] == sid
    assert second["session_id"] is None
    assert svc.last_session_summary("d1") is None  # 16 min later: too old


def _connect(session):
    @asynccontextmanager
    async def connect():
        yield session

    return connect


def test_tool_log_lines_carry_no_patient_words():
    assert voice._log_summary({"ok": True}) == "ok"
    assert voice._log_summary({"ok": False, "reason": "no session running"}) == "refused: no session running"
    history = {"sessionCount": 3, "painReports": [{"note": "เจ็บเข่า"}], "sessions": []}
    assert voice._log_summary(history) == "3 sessions, 1 pain reports"


def test_checkin_without_a_recent_session_claims_no_exercise():
    message = voice.checkin_message(None)
    assert "ออกกำลังกายเสร็จ" not in message
    assert "ปวดเข่าระดับเท่าไหร่" in message
    assert "12 รอบ" in voice.checkin_message({"reps": 12, "minutes": 10})


@pytest.mark.parametrize(
    ("words", "server_has_session"),
    [(("หยุด",), True), (("เจ็บ",), True), (("เจ็", "บ"), True), (("เ", "จ็", "บ"), True), (("เจ็บ",), False)],
)
def test_stop_word_is_sent_before_the_reply_audio_finishes(clock, monkeypatch, words, server_has_session):
    monkeypatch.setattr(voice, "OUT_LEAD_SEC", 0.1)
    one_second = b"\x00\x00" * voice.OUT_RATE
    svc = SessionService(now=clock)
    if server_has_session:
        svc.handle_event("started", 0, 0, "d1", uid="u1")
    queued_at = []
    real_stop = svc.queue_stop

    def stop(device_id):
        queued_at.append(time.monotonic())
        real_stop(device_id)

    monkeypatch.setattr(svc, "queue_stop", stop)
    session = FakeSession(
        [
            [
                msg(data=one_second),
                *(msg(server_content=content(input_transcription=NS(text=word))) for word in words),
                msg(server_content=content(turn_complete=True)),
            ]
        ]
    )

    @asynccontextmanager
    async def connect():
        yield session

    client = TestClient(create_app(service=svc, voice_connect=connect))
    with client.websocket_connect("/api/voice?deviceId=d1") as ws:
        ws.receive_json()
        began = time.monotonic()
        output = read_until_turn_complete(ws)
        ws.send_text('{"type": "end"}')
    stop = '{"type":"stop_motion"}'
    heard = f'{{"type":"transcript","role":"user","text":"{words[-1]}"}}'
    assert output.count(stop) == 1
    assert output.index(stop) < output.index(heard)
    assert queued_at and queued_at[0] - began < 0.3


def test_uvicorn_log_lines_lose_their_query_string():
    import logging

    from app.main import QueryRedactor

    record = logging.LogRecord(
        "uvicorn.access", logging.INFO, "", 0, '%s - "%s %s"', ("1.2.3.4", "GET", "/api/voice?token=s3cret"), None
    )
    QueryRedactor().filter(record)
    assert "s3cret" not in record.getMessage()


def test_a_silent_old_conversation_is_taken_over_not_refused(clock, monkeypatch):
    class Stale:
        closed = False

        async def close(self):
            self.closed = True

    stale = Stale()
    monkeypatch.setattr(voice, "_open", {"d1"})
    monkeypatch.setattr(voice, "_holder", {"d1": stale})
    monkeypatch.setattr(voice, "_last_rx", {"d1": time.monotonic() - 60})
    client = make_client(clock, FakeSession([]))
    with client.websocket_connect("/api/voice?deviceId=d1") as ws:
        assert ws.receive_json() == {"type": "ready"}
        ws.send_text('{"type": "end"}')
    assert stale.closed


def test_a_live_old_conversation_still_gets_busy(clock, monkeypatch):
    monkeypatch.setattr(voice, "_open", {"d1"})
    monkeypatch.setattr(voice, "_holder", {"d1": object()})
    monkeypatch.setattr(voice, "_last_rx", {"d1": time.monotonic()})
    client = make_client(clock, FakeSession([]))
    with client.websocket_connect("/api/voice?deviceId=d1") as ws:
        assert ws.receive_json() == {"type": "error", "code": "busy"}


def test_recorder_saves_what_the_board_sent_when_enabled(clock, monkeypatch, tmp_path):
    from app import recorder

    monkeypatch.setattr(recorder, "DIR", tmp_path)
    monkeypatch.setattr(recorder, "enabled", lambda: True)
    session = FakeSession([])
    client = make_client(clock, session)
    with client.websocket_connect("/api/voice?deviceId=d1") as ws:
        ws.receive_json()
        ws.send_bytes(b"\x01\x00" * 1700)
        ws.send_text('{"type": "end"}')
    files = sorted(tmp_path.glob("*.wav"))
    assert [f.name.split("_", 1)[1] for f in files] == ["d1_in.wav", "d1_sent.wav"]
    for f in files:
        data = f.read_bytes()
        assert data[:4] == b"RIFF" and len(data) == 44 + 3400


def test_recorder_is_off_by_default(clock, monkeypatch, tmp_path):
    from app import recorder

    monkeypatch.setattr(recorder, "DIR", tmp_path)
    # Not the env var: create_app() reloads server/.env, which on a server PC may set it.
    monkeypatch.setattr(recorder, "enabled", lambda: False)
    client = make_client(clock, FakeSession([]))
    with client.websocket_connect("/api/voice?deviceId=d1") as ws:
        ws.receive_json()
        ws.send_bytes(b"\x01\x00" * 1700)
        ws.send_text('{"type": "end"}')
    assert list(tmp_path.glob("*.wav")) == []


def test_vad_config_is_valid_and_tuned():
    cfg = voice.vad_config().automatic_activity_detection
    assert cfg.silence_duration_ms == voice.VAD_SILENCE_MS
    assert "HIGH" in str(cfg.end_of_speech_sensitivity)
    assert "LOW" in str(cfg.start_of_speech_sensitivity)


@pytest.mark.parametrize("stream", ["in", "sent"])
def test_sleep_preview_is_opt_in_and_never_sent_to_ai(clock, monkeypatch, stream):
    monkeypatch.setenv("ADMIN_TOKEN", "test-key")
    monkeypatch.setenv("VOICE_WATCH_MODEL", "fixture")
    monkeypatch.setattr(voice.voice_watch, "load_detector", lambda: None)
    monkeypatch.setattr(voice.voice_watch, "recognize", lambda data: "wake")
    session = FakeSession([])
    client = make_client(clock, session)
    url = "/api/admin/listen?deviceId=preview&stream=" + stream
    with client.websocket_connect("/api/voice?deviceId=preview&standby=1") as board:
        board.send_json({"type": "monitor"})
        assert board.receive_json()["light"]
        board.send_json({"type": "watch"})
        assert board.receive_json()["audio"]
        with client.websocket_connect(url + "&watch=1&mode=1", headers={"x-admin-key": "test-key"}) as tap:
            assert tap.receive_json()["stream"] == stream
            normal = voice.livetap.subscribe("preview", stream)
            try:
                board.send_bytes(bytes(16000))
                assert board.receive_json()["type"] == "wake"
                assert tap.receive_json() == {"type": "mode", "watch": True}
                assert tap.receive_bytes() == bytes(16000)
                assert normal.empty()
                assert not session.audio
                board.send_json({"type": "resume"})
                board.send_bytes(bytes(voice.IN_CHUNK_BYTES))
                assert tap.receive_json() == {"type": "mode", "watch": False}
                assert tap.receive_bytes() == bytes(voice.IN_CHUNK_BYTES)
                assert normal.get_nowait() == bytes(voice.IN_CHUNK_BYTES)
            finally:
                voice.livetap.unsubscribe("preview", stream, normal)
        board.send_json({"type": "end"})
        assert board.receive_json()["type"] == "light_closed"
        assert session.audio == [bytes(voice.IN_CHUNK_BYTES)]


def test_admin_can_listen_live_and_others_cannot(clock, monkeypatch):
    monkeypatch.setenv("ADMIN_TOKEN", "admin-s3cret")
    client = make_client(clock, FakeSession([]))
    with client.websocket_connect("/api/voice?deviceId=d1") as board:
        assert board.receive_json() == {"type": "ready"}
        with client.websocket_connect(
            "/api/admin/listen?deviceId=d1&stream=in", headers={"x-admin-key": "admin-s3cret"}
        ) as tap:
            assert tap.receive_json() == {"type": "format", "rate": 16000, "stream": "in"}
            board.send_bytes(b"\x07\x00" * 1700)  # two 50 ms chunks plus change
            assert tap.receive_bytes() == b"\x07\x00" * 1700  # as received, unbatched
        board.send_text('{"type": "end"}')


def test_live_listen_refuses_a_wrong_key_and_a_bad_stream(clock, monkeypatch):
    from starlette.websockets import WebSocketDisconnect

    monkeypatch.setenv("ADMIN_TOKEN", "admin-s3cret")
    client = make_client(clock, FakeSession([]))
    for url, headers in (
        ("/api/admin/listen?deviceId=d1", {"x-admin-key": "nope"}),
        ("/api/admin/listen?deviceId=d1&stream=bogus", {"x-admin-key": "admin-s3cret"}),
        ("/api/admin/listen?deviceId=d1", {}),
    ):
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect(url, headers=headers):
                pass


def test_noise_blend_lines_up_and_mixes():
    import numpy as np

    from app.audio_filter import Blend

    class Delay3:  # a stand-in filter: halves the level and delays by 3 samples
        def __init__(self):
            self.mem = np.zeros(3, dtype=np.int16)

        def process(self, pcm):
            x = np.frombuffer(pcm, dtype="<i2")
            y = np.concatenate([self.mem, x])
            self.mem = y[len(x):]
            return (y[: len(x)] // 2).astype("<i2").tobytes()

    sig = (np.arange(1, 9) * 1000).astype("<i2")
    only_wet = Blend(Delay3(), 1.0, 0.0, 3).process(sig.tobytes())
    half = Blend(Delay3(), 0.5, 0.0, 3).process(sig.tobytes())
    assert np.frombuffer(only_wet, dtype="<i2").tolist() == [0, 0, 0, 500, 1000, 1500, 2000, 2500]
    # delayed original is [0,0,0,1000,...,5000]; half-way between it and the wet copy
    assert np.frombuffer(half, dtype="<i2").tolist() == [0, 0, 0, 750, 1500, 2250, 3000, 3750]


def test_noise_mix_env_is_clamped(monkeypatch):
    from app import audio_filter

    monkeypatch.setenv("NOISE_MIX", "7")
    assert audio_filter.noise_mix() == 1.0
    monkeypatch.setenv("NOISE_MIX", "junk")
    assert audio_filter.noise_mix() == 0.5


def test_assistant_greets_when_the_conversation_opens(clock, monkeypatch):
    monkeypatch.delenv("VOICE_GREETING", raising=False)
    session = FakeSession([])
    client = make_client(clock, session)
    with client.websocket_connect("/api/voice?deviceId=g1") as ws:
        assert ws.receive_json() == {"type": "ready"}
        ws.send_text('{"type": "end"}')
    assert len(session.texts) == 1 and "น้องเมดเฟล็กซ์มาแล้วค่ะ" in session.texts[0]
    assert session.texts[0].startswith("(ผู้ใช้เพิ่งปลุกคุณ)")


def test_empty_greeting_setting_turns_it_off(clock, monkeypatch):
    monkeypatch.setenv("VOICE_GREETING", "")
    session = FakeSession([])
    client = make_client(clock, session)
    with client.websocket_connect("/api/voice?deviceId=g2") as ws:
        ws.receive_json()
        ws.send_text('{"type": "end"}')
    assert session.texts == []


def test_bangkok_time_is_thai_and_buddhist_year():
    from datetime import datetime, timezone
    from app import voice

    # 2026-12-11 07:05 UTC is 14:05 in Bangkok, a Friday.
    text = voice.bangkok_now_text(datetime(2026, 12, 11, 7, 5, tzinfo=timezone.utc))
    assert "วันศุกร์ที่ 11 ธันวาคม พ.ศ. 2569 เวลา 14:05" in text


def test_time_tool_and_college_facts_reach_the_model(clock):
    from app import voice

    assert "get_current_time" in str(voice.TOOLS)
    assert voice.run_tool(None, "d", "get_current_time", {})["now"].startswith("วัน")
    assert "วิทยาลัยการอาชีพฝาง" in voice.SYSTEM and "210 ไร่" in voice.SYSTEM


def test_pain_and_stop_words_stop_the_machine():
    from app import voice

    for w in ("หยุดก่อน", "เจ็บ", "ปวดเข่า", "โอ๊ย", "ไม่ไหวแล้ว", "it hurt", "pain"):
        assert voice.is_stop_words(w), w
    assert not voice.is_stop_words("วันนี้อากาศดี")


def test_prompt_knows_the_team_and_the_honest_limit():
    from app import voice

    for name in ("คมกฤช เปไธสง", "ปภังกร ปาวงค์", "ธนุรเวท อายุมั่น", "จารึก ไชยวงค์"):
        assert name in voice.SYSTEM, name
    assert "ห้ามอ้างว่ารักษาโรคได้" in voice.SYSTEM
    # No ID numbers, phones or addresses from the contest forms.
    for private in ("095-0583985", "1508700077848", "khmkvch"):
        assert private not in voice.SYSTEM


def test_idle_asks_for_goodbye_then_closes(monkeypatch):
    """Board says idle -> AI is cued -> after its turn the server sends close."""
    import asyncio

    from app import voice

    sent = []

    class Session:
        async def send_realtime_input(self, **kw):
            sent.append(kw)

    async def run():
        calls = []

        async def flush(n):
            pass

        class WS:
            def __init__(self):
                self.msgs = [
                    {"type": "websocket.receive", "text": '{"type":"idle"}'},
                    {"type": "websocket.disconnect"},
                ]

            async def receive(self):
                return self.msgs.pop(0)

        async def on_idle():
            voice._closing.add("d1")
            await Session().send_realtime_input(text=voice.IDLE_CUE)
            calls.append(1)

        await voice._uplink_loop(WS(), bytearray(), flush, "d1", on_idle)
        return calls

    assert asyncio.run(run()) == [1]
    assert "d1" in voice._closing
    voice._closing.discard("d1")
    assert "ขออนุญาตจบบทสนทนา" in voice.SYSTEM


def test_converse_uses_the_warm_session_and_falls_back_when_it_fails():
    """A warm session saves the connect; one that dies on first use costs only time."""
    import asyncio

    from app import voice

    class FakeWS:
        def __init__(self):
            self.sent = []
            self.app = type("A", (), {"state": type("S", (), {})()})()
            self.app.state.service = None
            self.msgs = [{"type": "websocket.disconnect"}]

        async def send_json(self, m):
            self.sent.append(m)

        async def receive(self):
            await asyncio.sleep(0)
            return self.msgs[0]

        async def close(self):
            pass

    opened = []

    class Cold:
        async def __aenter__(self):
            opened.append("cold")
            return type("Sess", (), {"send_realtime_input": lambda s, **k: asyncio.sleep(0)})()

        async def __aexit__(self, *a):
            opened.append("cold-closed")

    class Pool:
        def __init__(self, session):
            self.session = session
            self.released = False

        async def take(self):
            return self.session, lambda: setattr(self, "released", True)

    class Bad:
        async def send_realtime_input(self, **k):
            raise RuntimeError("socket closed")

    async def run(session):
        ws = FakeWS()
        ws.app.state.voice_connect = Cold
        ws.app.state.voice_warm = Pool(session)
        orig = voice._downlink

        async def idle_down(*a, **k):
            await asyncio.sleep(0.05)

        voice._downlink = idle_down
        try:
            await voice._converse(ws, "dw", False)
        finally:
            voice._downlink = orig
        return ws.app.state.voice_warm

    pool = asyncio.run(run(Bad()))
    assert pool.released and opened == ["cold", "cold-closed"]



def test_standby_socket_takes_no_slot_and_serves_two_conversations(clock):
    session = FakeSession([[], []])
    client = make_client(clock, session)
    with client.websocket_connect("/api/voice?deviceId=sb&standby=1") as ws:
        assert "sb" not in voice._open  # waiting costs no conversation slot
        for _ in range(2):
            ws.send_text('{"type": "begin"}')
            assert ws.receive_json() == {"type": "ready"}
            assert "sb" in voice._open
            ws.send_text('{"type": "end"}')
            for _ in range(50):  # the slot frees once the conversation ends
                if "sb" not in voice._open:
                    break
                time.sleep(0.02)
            assert "sb" not in voice._open
    assert "sb" not in voice._standby_ws


def test_plain_connection_still_closes_after_the_conversation(clock):
    client = make_client(clock, FakeSession([[]]))
    with client.websocket_connect("/api/voice?deviceId=pl") as ws:
        assert ws.receive_json() == {"type": "ready"}
        ws.send_text('{"type": "end"}')
        assert ws.receive()["type"] == "websocket.close"


@pytest.mark.parametrize(("words", "action"), [
    ("น้อง MedFlex", "wake"), ("น้องเมดเฟล็กซ์", "wake"),
    ("น้อง MedFlex เจ็บ", "stop_motion"), ("หยุด", "stop_motion"),
    ("ช่วยด้วย", "stop_motion"), ("ไม่ไหว", "stop_motion"),
    ("วันนี้กินข้าวกันไหม", None), ("จุดนัดพบ", None),
])
def test_monitor_keywords(words, action):
    assert voice.voice_watch.classify(words) == action


def test_monitor_blocks_room_audio_and_resumes_same_session(clock, monkeypatch):
    monitor = voice.voice_watch
    monkeypatch.setenv("VOICE_WATCH_MODEL", "fixture")
    monkeypatch.setenv("VOICE_GREETING", "hello")
    monkeypatch.setattr(monitor, "load_detector", lambda: None)
    results = iter(["stop_motion", "wake"])
    monkeypatch.setattr(monitor, "recognize", lambda pcm: next(results))
    session = FakeSession([])
    client = make_client(clock, session)
    with client.websocket_connect("/api/voice?deviceId=watch&standby=1") as ws:
        ws.send_json({"type": "capabilities"})
        assert ws.receive_json() == {"type": "capabilities", "light": True}
        ws.send_json({"type": "monitor"})
        assert ws.receive_json() == {"type": "ready", "light": True, "guard_pcm": True}
        ws.send_json({"type": "watch"})
        assert ws.receive_json() == {"type": "watch_ready", "audio": True}
        ws.send_bytes(bytes(16000))
        assert ws.receive_json() == {"type": "stop_motion"}
        ws.send_json({"type": "keep"})
        ws.send_bytes(bytes(16000))
        assert ws.receive_json() == {"type": "wake"}
        assert session.audio == [] and session.texts == []
        ws.send_json({"type": "resume"})
        question = b"x" * voice.IN_CHUNK_BYTES
        ws.send_bytes(question)
        ws.send_json({"type": "watch"})
        assert ws.receive_json() == {"type": "watch_ready", "audio": True}
        assert session.audio == [question]
        ws.send_json({"type": "end"})
        assert ws.receive_json() == {"type": "light_closed"}


def test_wake_only_requires_opt_in_and_stays_local(clock, monkeypatch):
    from app import wake_kws
    assert wake_kws.recognize(bytes(64000)) is None
    monkeypatch.setattr(wake_kws, "recognize", lambda data: "wake")
    session = FakeSession([])
    client = make_client(clock, session)
    with client.websocket_connect("/api/voice?deviceId=kws&standby=1") as ws:
        ws.send_json({"type": "monitor"})
        assert ws.receive_json() == {"type": "ready", "light": True}
        for _ in range(2):
            ws.send_json({"type": "watch", "wake_kws": True})
            assert ws.receive_json() == {"type": "watch_ready", "audio": True}
            ws.send_bytes(bytes(8000))
            assert ws.receive_json()["type"] == "wake"
            assert not session.audio
            ws.send_json({"type": "resume"})
        ws.send_json({"type": "end"})
        assert ws.receive_json()["type"] == "light_closed"


def test_wake_transition_preserves_only_post_detection_frames(clock, monkeypatch):
    from app import wake_kws

    monkeypatch.setattr(wake_kws, "recognize", lambda pcm: "wake")
    session = FakeSession([])
    client = make_client(clock, session)
    with client.websocket_connect("/api/voice?deviceId=transition&standby=1") as board:
        board.send_json({"type": "monitor"})
        assert board.receive_json()["light"]
        expected = []
        for marker in (1, 2):
            board.send_json({"type": "watch", "wake_kws": True})
            assert board.receive_json()["audio"]
            board.send_bytes(bytes(3200))
            assert board.receive_json()["type"] == "wake"
            onset = bytes([marker]) * voice.IN_CHUNK_BYTES
            live = bytes([marker + 2]) * voice.IN_CHUNK_BYTES
            board.send_bytes(onset)
            assert session.audio == expected
            board.send_json({"type": "resume"})
            board.send_bytes(live)
            expected.extend((onset, live))
            board.send_json({"type": "watch", "wake_kws": True})
            assert board.receive_json()["audio"]
            assert session.audio == expected
        board.send_bytes(bytes(3200))
        assert board.receive_json()["type"] == "wake"
        board.send_bytes(b"x" * voice.IN_CHUNK_BYTES)
        board.send_json({"type": "end"})
        assert board.receive_json()["type"] == "light_closed"
        assert session.audio == expected


def test_wake_keeps_alternate_fft_phase():
    watch = voice.voice_watch.Watch(None)
    watch.task = NS(done=lambda: False)
    watch.kws = True
    checks = []
    for i in range(1, 11):
        watch.feed(bytes(1600))
        if watch.updated.is_set():
            checks.append(i * 50)
            watch.updated.clear()
            watch.new_bytes = 0
    assert checks == [100, 200, 250, 350, 450, 500]


def test_wake_transition_bounded_and_reset():
    async def run():
        watch = voice.voice_watch.Watch(None)
        watch.after_wake = bytearray()
        watch.feed(b"a" * 16000)
        watch.feed(b"b" * 1600)
        assert watch.confirmed_audio() == b"a" * 14400 + b"b" * 1600
        await watch.reset()
        assert not watch.confirmed_audio()

    asyncio.run(run())


@pytest.mark.parametrize("word", ["เจ็บ", "หยุด"])
def test_listening_stop_without_gemini_reply(clock, monkeypatch, word):
    monitor = voice.voice_watch
    monkeypatch.setenv("VOICE_WATCH_MODEL", "fixture")
    monkeypatch.setattr(monitor, "load_detector", lambda: None)
    monkeypatch.setattr(monitor, "recognize", lambda pcm: monitor.classify(word))
    session = FakeSession([])
    client = make_client(clock, session)
    with client.websocket_connect("/api/voice?deviceId=direct&standby=1") as ws:
        ws.send_json({"type": "begin", "light": True})
        assert ws.receive_json()["guard_pcm"]
        data = b"ab" * 8000
        ws.send_bytes(data[:103])
        ws.send_bytes(data[103:])
        assert ws.receive_json() == {"type": "stop_motion"}
        ws.send_json({"type": "end"})
        assert ws.receive_json()["type"] == "light_closed"
        assert b"".join(session.audio) == data


def test_monitor_without_local_model_never_forwards_audio(clock, monkeypatch):
    monkeypatch.delenv("VOICE_WATCH_MODEL", raising=False)
    session = FakeSession([])
    client = make_client(clock, session)
    with client.websocket_connect("/api/voice?deviceId=quiet&standby=1") as ws:
        ws.send_json({"type": "begin", "light": True})
        assert ws.receive_json()["light"]
        ws.send_json({"type": "watch"})
        assert ws.receive_json() == {"type": "watch_ready", "audio": False}
        ws.send_bytes(bytes(16000))
        ws.send_json({"type": "end"})
        assert ws.receive_json()["type"] == "light_closed"
        assert not session.audio


def test_light_sleep_danger_does_not_require_gemini(clock, monkeypatch):
    monitor = voice.voice_watch
    monkeypatch.setenv("VOICE_WATCH_MODEL", "fixture")
    monkeypatch.setattr(monitor, "load_detector", lambda: None)
    monkeypatch.setattr(monitor, "recognize", lambda pcm: monitor.classify("เจ็บ"))
    client = make_client(clock, fail=True)
    with client.websocket_connect("/api/voice?deviceId=nokey&standby=1") as ws:
        ws.send_json({"type": "monitor"})
        assert ws.receive_json()["light"]
        ws.send_json({"type": "watch"})
        assert ws.receive_json()["audio"]
        ws.send_bytes(bytes(16000))
        assert ws.receive_json() == {"type": "stop_motion"}
        assert "nokey" not in voice._open
        ws.send_json({"type": "end"})
        assert ws.receive_json()["type"] == "light_closed"


def test_monitor_model_failure_keeps_local_wake_available(clock, monkeypatch):
    def fail():
        raise RuntimeError("model missing")
    monkeypatch.setenv("VOICE_WATCH_MODEL", "missing")
    monkeypatch.setattr(voice.voice_watch, "load_detector", fail)
    client = make_client(clock, FakeSession([]))
    with client.websocket_connect("/api/voice?deviceId=missing&standby=1") as ws:
        ws.send_json({"type": "monitor"})
        assert ws.receive_json()["light"]
        ws.send_json({"type": "watch"})
        assert ws.receive_json() == {"type": "watch_ready", "audio": False, "failed": True}
        ws.send_json({"type": "resume"})
        ws.send_json({"type": "end"})
        assert ws.receive_json()["type"] == "light_closed"


@pytest.mark.parametrize("block", ["panel_required", "fault"])
def test_motion_stop_withdraws_remote_start_and_blocks_replay(clock, block):
    svc = SessionService(now=clock)
    svc.queue_start("d1")
    assert svc.poll_command("d1")["command"] == "start"
    svc.handle_heartbeat("idle", 0, 0, 10, "d1", start_block=block)
    assert svc.poll_command("d1")["command"] is None
    assert not voice.run_tool(svc, "d1", "request_session_start", {})["ok"]
    with pytest.raises(ConflictError, match="panel"):
        svc.queue_start("d1")
    svc.handle_heartbeat("idle", 0, 0, 10, "d1", start_block="")
    assert svc.poll_command("d1")["command"] is None

def test_one_board_frame_reaches_ai_before_the_next_read(clock, monkeypatch):
    monkeypatch.setenv("NOISE_FILTER", "off")
    session = FakeSession([])
    frame = bytes(1600)

    class Socket:
        count = 0

        async def receive(self):
            self.count += 1
            if self.count == 1:
                return {"type": "websocket.receive", "bytes": frame}
            assert session.audio == [frame]
            return {"type": "websocket.disconnect"}

    asyncio.run(voice._uplink(Socket(), session, "single-frame"))


def test_interrupt_drops_frame_that_already_left_queue(clock, monkeypatch):
    monkeypatch.setattr(voice, "OUT_LEAD_SEC", 0.0)
    old = b"a" * voice.OUT_FRAME_BYTES
    new = b"b" * voice.OUT_FRAME_BYTES

    class InterruptedSession(FakeSession):
        async def receive(self):
            if not self.turns:
                await asyncio.sleep(3600)
                return
            self.turns.pop()
            yield msg(data=old * 3)
            # Let sender send frame one and wait on the second frame.
            await asyncio.sleep(0.01)
            yield msg(server_content=content(interrupted=True))
            yield msg(data=new)
            yield msg(server_content=content(turn_complete=True))

    client = make_client(clock, InterruptedSession([[]]))
    with client.websocket_connect("/api/voice") as ws:
        ws.receive_json()
        output = read_until_turn_complete(ws)
        ws.send_json({"type": "end"})
    assert [x for x in output if isinstance(x, bytes)] == [old, new]


@pytest.mark.parametrize("boundary", ["pause", "turn"])
def test_downlink_keeps_playback_lead_bounded(monkeypatch, boundary):
    # Simulate an empty device after a long stall, or queued PCM across turns.
    now = [100.]
    sent = []
    frame = b"a" * voice.OUT_FRAME_BYTES
    duration = len(frame) / (2 * voice.OUT_RATE)
    monkeypatch.setattr(voice, "time", NS(monotonic=lambda: now[0]))
    monkeypatch.setattr(voice, "OUT_LEAD_SEC", 0.)

    async def sleep(seconds):
        now[0] += seconds
        await asyncio.sleep(0)

    class Clock:
        def __getattr__(self, name):
            return getattr(asyncio, name)

    clock = Clock()
    clock.sleep = sleep
    monkeypatch.setattr(voice, "asyncio", clock)

    async def run():
        done = asyncio.Event()

        async def send_bytes(data):
            sent.append(now[0])
            if len(sent) == 3:
                done.set()

        async def send_json(data):
            pass

        async def receive():
            yield msg(data=frame)
            if boundary == "pause":
                await asyncio.sleep(0)
                now[0] += 2
            if boundary == "turn":
                yield msg(server_content=content(turn_complete=True))
            yield msg(data=frame * 2)
            await asyncio.Event().wait()

        task = asyncio.create_task(voice._downlink(
            NS(send_bytes=send_bytes, send_json=send_json), NS(receive=receive), None, "pace"))
        try:
            await asyncio.wait_for(done.wait(), 2)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())
    assert sent[2] - sent[1] == pytest.approx(duration)
    if boundary == "turn":
        assert sent[1] - sent[0] == pytest.approx(duration)


def test_downlink_send_failure_cancels_idle_receiver():
    async def run():
        closed = asyncio.Event()

        async def receive():
            try:
                yield msg(data=bytes(voice.OUT_FRAME_BYTES))
                await asyncio.Event().wait()
            finally:
                closed.set()

        async def fail(data):
            raise ConnectionError("socket closed")

        with pytest.raises(ConnectionError, match="socket closed"):
            await asyncio.wait_for(voice._downlink(
                NS(send_bytes=fail), NS(receive=receive), None, "broken"), 2)
        assert closed.is_set()

    asyncio.run(run())


def test_monitor_preserves_audio_arriving_during_stop_notification(monkeypatch):
    monitor = voice.voice_watch
    monkeypatch.setenv("VOICE_WATCH_MODEL", "fixture")
    monkeypatch.setattr(monitor, "load_detector", lambda: None)
    windows = []

    def recognize(pcm):
        windows.append(pcm)
        return "stop_motion" if len(windows) == 1 else "wake"

    monkeypatch.setattr(monitor, "recognize", recognize)

    async def run():
        actions = []

        async def send_json(message):
            actions.append(message["type"])
            if message["type"] == "stop_motion":
                watch.feed(b"b" * 16000)
                await asyncio.sleep(0)

        watch = monitor.Watch(NS(send_json=send_json))
        await watch.start()
        try:
            watch.feed(b"a" * 64000)
            await asyncio.wait_for(watch.task, 2)
            assert actions == ["watch_ready", "stop_motion", "wake"]
            assert windows == [b"a" * 64000, b"b" * 16000]
        finally:
            await watch.reset()

    asyncio.run(run())
