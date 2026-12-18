"""Synthetic S3 WebSocket traffic. Uses no credentials or external services."""
import asyncio
import time
import threading
import json

from starlette.websockets import WebSocket

from app import voice, voice_watch
from tests.test_voice import FakeSession, make_client, msg


def test_pain_during_playback_bypasses_gemini(clock, monkeypatch):
    monkeypatch.setenv("VOICE_WATCH_MODEL", "fixture")
    monkeypatch.setattr(voice_watch, "load_detector", lambda: None)
    frame = b"ab" * 800
    heard = threading.Event()

    def detect(pcm):
        assert pcm == frame * 10
        heard.set()
        return voice_watch.classify("เจ็บ")

    monkeypatch.setattr(voice_watch, "recognize", detect)
    session = FakeSession([[msg(data=bytes(voice.OUT_FRAME_BYTES))]])
    client = make_client(clock, session)
    with client.websocket_connect("/api/voice?deviceId=playing") as ws:
        assert ws.receive_json()["guard_pcm"]
        assert ws.receive_bytes() == bytes(voice.OUT_FRAME_BYTES)
        for _ in range(10):
            ws.send_bytes(voice_watch.GUARD_TAG + frame)
        assert heard.wait(2)
        assert ws.receive_json() == {"type": "stop_motion"}
        ws.send_json({"type": "end"})
        assert ws.receive()["type"] == "websocket.close"
        assert not session.audio


def test_guard_boundary_late_results_and_timeout(monkeypatch):
    monkeypatch.setenv("VOICE_WATCH_MODEL", "fixture")
    monkeypatch.setattr(voice_watch, "load_detector", lambda: None)

    class Socket:
        def __init__(self):
            self.events = asyncio.Queue()

        async def send_json(self, data):
            self.events.put_nowait(data)

    async def run():
        socket = Socket()
        w = voice_watch.Watch(socket)
        monkeypatch.setattr(voice_watch, "recognize",
                            lambda b: "stop_motion" if b == b"a" * 8000 + b"b" * 8000 else None)
        await w.start(guard_only=True)
        w.feed(b"a" * 8000)
        await w.start()
        w.feed(b"b" * 8000)
        seen = []
        while "stop_motion" not in seen:
            seen.append((await asyncio.wait_for(socket.events.get(), 1))["type"])
        assert seen.count("watch_ready") == 1
        await w.reset()
        monkeypatch.setattr(voice_watch, "DETECT_TIMEOUT", 0.05)

        def slow(_):
            time.sleep(0.15)
            return "stop_motion"

        monkeypatch.setattr(voice_watch, "recognize", slow)
        await w.start(guard_only=True)
        w.feed(bytes(16000))
        assert await asyncio.wait_for(socket.events.get(), 1) == {"type": "guard_failed"}
        await w.reset()
        await asyncio.sleep(0.2)
        assert socket.events.empty()

    asyncio.run(run())


class Wire:
    """Real Starlette socket driven by ASGI frames, independent of TestClient shutdown."""
    def __init__(self, app):
        self.tx, self.rx = asyncio.Queue(), asyncio.Queue()
        self.ws = WebSocket({"type": "websocket", "app": app}, self.tx.get, self.rx.put)
        self.tx.put_nowait({"type": "websocket.connect"})

    def send(self, **data):
        self.tx.put_nowait({"type": "websocket.receive", "text": json.dumps(data)})

    async def begin(self, mode):
        await self.ws.accept()
        await self.rx.get()
        self.task = asyncio.create_task(voice._standby(self.ws, "switch"))
        self.send(type=mode, light=True)
        assert (await self.next())["light"]

    async def next(self):
        result = await asyncio.wait_for(self.rx.get(), 2)
        return json.loads(result["text"])

    async def drop(self):
        self.tx.put_nowait({"type": "websocket.disconnect", "code": 1006})
        await asyncio.wait_for(self.task, 2)


def test_rapid_reconnects_clear_session_and_standby(clock):
    app = make_client(clock, FakeSession([])).app

    async def run():
        for n in range(100):
            wire = Wire(app)
            await wire.begin("monitor" if n % 2 else "begin")
            wire.send(type="watch")
            assert (await wire.next())["type"] == "watch_ready"
            if n % 3:
                wire.send(type="resume")
            wire.tx.put_nowait({"type": "websocket.receive", "bytes": bytes(300)})
            await wire.drop()
            assert "switch" not in voice._open
            assert "switch" not in voice._standby_ws
            assert "switch" not in voice._holder
            assert not [t for t in asyncio.all_tasks() if t != asyncio.current_task()]

    asyncio.run(run())


def test_wifi_takeover_does_not_wait_for_dead_peer(clock):
    app = make_client(clock, FakeSession([])).app

    async def run():
        old = Wire(app)
        await old.begin("begin")
        for _ in range(50):
            new = Wire(app)
            await new.begin("begin")
            await asyncio.wait_for(old.task, 2)
            assert voice._holder["switch"] is new.ws
            old = new
        await old.drop()
        assert "switch" not in voice._holder

    asyncio.run(run())


def test_noisy_stream_is_bounded_and_never_leaks_on_reconnect(monkeypatch):
    monkeypatch.setenv("VOICE_WATCH_MODEL", "fixture")
    monkeypatch.setattr(voice_watch, "load_detector", lambda: None)
    monkeypatch.setattr(voice_watch, "recognize", lambda data: "wake")

    class Sink:
        async def send_json(self, data):
            raise AssertionError("speaker echo must not wake the assistant")

    async def run():
        w = voice_watch.Watch(Sink())
        for i in range(100):
            await w.start(guard_only=True)
            for _ in range(200):
                w.feed(bytes([i]) * 1600)
                assert len(w.pcm) <= 64000
            await asyncio.sleep(0)
            await w.reset()
            assert not w.pcm and not w.active and w.task is None

    asyncio.run(run())


def test_reference_bounded_per_socket_and_rejects_unrelated_sound():
    import numpy as np

    a = voice_watch.PlaybackReference()
    b = voice_watch.PlaybackReference()
    a.add(bytes(24000 * 2 * 6))
    assert len(a.data) == 24000 * 2 * 4
    assert not b.data
    rng = np.random.default_rng(147)
    speaker = rng.integers(-15000, 15000, size=24000, dtype="<i2")
    b.add(speaker.tobytes())
    assert not any(a.data)
    mic = rng.normal(0, 0.01, size=32000).astype(np.float32)
    assert voice_watch.residual(mic, b.data) is None
    speech = mic.copy()
    group = speaker.astype(np.float32).reshape(-1, 3) / 32768
    playback = np.column_stack((group[:, 0], group[:, 1:].mean(axis=1))).ravel()
    mic[527:16527] += playback * 0.38
    cleaned = voice_watch.residual(mic, b.data)
    assert cleaned is not None and np.max(np.abs(speech - cleaned)) < 0.001
    assert voice_watch.residual(mic, a.data) is None


def test_isolated_stop_transcription_only():
    assert voice_watch.classify(" ยุ ด! ") == "stop_motion"
    assert voice_watch.classify("ยุด") == "stop_motion"
    assert voice_watch.classify("ประยุด") is None


def test_reflected_speaker_alone_does_not_trigger_stop(monkeypatch):
    import numpy as np

    # One direct path and a quieter copy reflected 37.5 ms later.
    rng = np.random.default_rng(894)
    source = rng.integers(-4500, 4500, size=24000, dtype="<i2")
    source[:12000] = 0
    groups = source.astype("f").reshape(-1, 3)
    voice_pcm = np.column_stack((groups[:, 0], groups[:, 1:].mean(1))).ravel()
    mic = np.zeros(32000, dtype="f")
    mic[2400:18400] += voice_pcm
    mic[3000:19000] += .23 * voice_pcm
    calls = []

    def decode(samples):
        calls.append(samples)
        return "stop_motion"

    monkeypatch.setattr(voice_watch, "_decode", decode)
    from app import wake_kws
    captured = []
    monkeypatch.setattr(wake_kws, "recognize", lambda data: captured.append(np.frombuffer(data, "<i2")))
    voice_watch.recognize_wake(mic.astype("<i2").tobytes(), source.tobytes())
    assert np.linalg.norm(captured[0]) < .05 * np.linalg.norm(mic)
    assert voice_watch.recognize(mic.astype("<i2").tobytes(), source.tobytes()) is None
    assert not calls
    mic[4500:9000] += rng.normal(0, 600, 4500)
    assert voice_watch.recognize(mic.astype("<i2").tobytes(), source.tobytes()) == "stop_motion"


def test_wake_uses_only_recent_playback(monkeypatch):
    from app import wake_kws
    from types import SimpleNamespace

    monkeypatch.delenv("VOICE_WATCH_MODEL", raising=False)
    monkeypatch.setattr(wake_kws, "weights", lambda: None)
    reference = voice_watch.PlaybackReference()
    reference.add(bytes(12000))
    seen = asyncio.Queue()
    monkeypatch.setattr(voice_watch, "recognize_wake",
                        lambda pcm, ref=None: "wake" if ref else "missing_reference")

    async def run():
        watch = voice_watch.Watch(SimpleNamespace(send_json=seen.put), reference=reference)
        await watch.start(wake_kws=True)
        try:
            watch.feed(bytes(64000))
            assert (await asyncio.wait_for(seen.get(), 2))["type"] == "watch_ready"
            assert (await asyncio.wait_for(seen.get(), 2))["type"] == "wake"
        finally:
            await watch.reset()
        reference.last_audio -= 7
        assert not reference.recent()

    asyncio.run(run())


def test_guard_wake_on_raw_audio_does_not_hide_clean_stop(monkeypatch):
    import numpy as np

    speech = np.zeros(16000, dtype="f")
    speech[4000:8000] = .08
    monkeypatch.setattr(voice_watch, "residual", lambda x, ref: speech if x is not speech else None)
    calls = []

    def decode(x):
        calls.append(x)
        return "stop_motion" if x is speech else "wake"

    monkeypatch.setattr(voice_watch, "_decode", decode)
    assert voice_watch.recognize(bytes([0, 20]) * 16000, bytes(24000)) == "stop_motion"
    assert len(calls) == 1
    monkeypatch.setattr(voice_watch, "residual", lambda x, ref: None)
    assert voice_watch.recognize(bytes([0, 20]) * 16000, bytes(24000)) == "wake"
    assert len(calls) == 2


def test_detector_signal_survives_socket_write_failure(monkeypatch):
    monkeypatch.setenv("VOICE_WATCH_MODEL", "fixture")
    monkeypatch.setattr(voice_watch, "load_detector", lambda: None)
    monkeypatch.setattr(voice_watch, "recognize", lambda pcm: "stop_motion")

    class Failing:
        async def send_json(self, event):
            if event["type"] == "stop_motion":
                raise ConnectionError("lost during stop")

    async def run():
        fallback = asyncio.Event()
        watch = voice_watch.Watch(Failing(), fallback.set)
        await watch.start(guard_only=True)
        watch.feed(bytes(16000))
        await asyncio.wait_for(fallback.wait(), 2)
        await watch.reset()

    asyncio.run(run())


def test_reconnecting_board_releases_old_monitor_even_when_close_stalls(clock):
    app = make_client(clock, FakeSession([])).app

    async def run():
        old, new = Wire(app), Wire(app)
        await old.begin("monitor")

        async def stalled_close():
            await asyncio.Event().wait()

        old.ws.close = stalled_close
        try:
            await new.begin("begin")
            assert old.task.done()
            assert voice._holder["switch"] is new.ws
        finally:
            for wire in (old, new):
                wire.tx.put_nowait({"type": "websocket.disconnect", "code": 1006})
                if not wire.task.done():
                    wire.task.cancel()
                await asyncio.gather(wire.task, return_exceptions=True)

    asyncio.run(run())
