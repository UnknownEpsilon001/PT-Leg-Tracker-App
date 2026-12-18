from types import SimpleNamespace as NS

import pytest
from starlette.websockets import WebSocketDisconnect

from app import livetap
from tests.test_voice import FakeSession, content, make_client, msg


def test_transcripts_require_admin_header(clock, monkeypatch):
    monkeypatch.setenv("ADMIN_TOKEN", "sample")
    client = make_client(clock, FakeSession([]))
    for suffix in ("", "&key=sample"):
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect("/api/admin/listen?stream=text" + suffix):
                pass


def test_transcripts_are_live_only_and_keep_thai_fragments(clock, monkeypatch):
    monkeypatch.setenv("ADMIN_TOKEN", "sample")
    session = FakeSession([[
        msg(server_content=content(input_transcription=NS(text="สวัส"))),
        msg(server_content=content(input_transcription=NS(text="ดีครับ"))),
        msg(server_content=content(output_transcription=NS(text="สวัสดีค่ะ"))),
        msg(server_content=content(turn_complete=True)),
    ]])
    client = make_client(clock, session)
    url = "/api/admin/listen?deviceId=board&stream=text"
    headers = {"X-Admin-Key": "sample"}
    livetap.publish("board", "text", {"text": "previous session"})
    with client.websocket_connect(url, headers=headers) as tap:
        assert tap.receive_json() == {"type": "format", "stream": "text"}
        livetap.publish("another", "text", {"text": "private"})
        livetap.publish_watch("board", bytes(1600))
        with client.websocket_connect("/api/voice?deviceId=board") as board:
            assert board.receive_json()["type"] == "ready"
            for role, text in [("user", "สวัส"), ("user", "ดีครับ"), ("ai", "สวัสดีค่ะ")]:
                event = {"type": "transcript", "role": role, "text": text}
                assert board.receive_json() == event
                assert tap.receive_json() == event
            assert tap.receive_json() == {"type": "turn_complete"}
            board.send_json({"type": "end"})
            assert tap.receive_json() == {"type": "session_end"}
    assert ("board", "text") not in livetap._taps


def test_slow_transcript_viewer_has_bounded_queue():
    q = livetap.subscribe("slow", "text")
    try:
        for i in range(q.maxsize + 1):
            livetap.publish("slow", "text", {"text": str(i)})
        assert q.get_nowait() == {"type": "gap"}
        assert q.get_nowait() == {"text": str(q.maxsize)}
    finally:
        livetap.unsubscribe("slow", "text", q)


def test_live_listener_reconnect_releases_both_subscriptions(clock, monkeypatch):
    monkeypatch.setenv("ADMIN_TOKEN", "sample")
    client = make_client(clock, FakeSession([]))
    headers = {"X-Admin-Key": "sample"}
    url = "/api/admin/listen?deviceId=reconnect&stream=in&watch=1"
    for _ in range(40):
        with client.websocket_connect(url, headers=headers) as tap:
            assert tap.receive_json()["stream"] == "in"
            tap.send_json({"type": "keep"})
            # Enqueue on the server's own event loop.
            tap.portal.call(livetap.publish_watch, "reconnect", b"pcm")
            tap.portal.call(livetap.publish, "reconnect", "in", b"second")
            assert tap.receive_bytes() == b"pcm"
        assert ("reconnect", "in") not in livetap._taps
        assert ("reconnect", "watch-in") not in livetap._taps
