import wave

import numpy as np

from app import music, voice
from tests.test_voice import FakeSession, call, content, make_client, msg


def write_wav(path, rate=44100, seconds=0.5, amp=0.8):
    t = np.arange(int(rate * seconds)) / rate
    pcm = (np.sin(2 * np.pi * 440 * t) * amp * 32767).astype("<i2")
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm.tobytes())


def test_song_is_resampled_to_24k_and_scaled_down(tmp_path, monkeypatch):
    monkeypatch.setenv("MUSIC_GAIN", "0.5")
    f = tmp_path / "a.wav"
    write_wav(f)
    pcm = music.load_pcm(f)
    assert abs(len(pcm) - 0.5 * music.OUT_RATE * 2) < 8
    peak = np.abs(np.frombuffer(pcm, dtype="<i2")).max()
    assert 0.35 * 32767 < peak < 0.45 * 32767  # 0.8 * 0.5


def test_song_is_cut_at_the_time_limit(tmp_path, monkeypatch):
    monkeypatch.setenv("MUSIC_MAX_SEC", "5")
    f = tmp_path / "long.wav"
    write_wav(f, rate=8000, seconds=9)
    assert len(music.load_pcm(f)) == 5 * music.OUT_RATE * 2


def test_pick_ignores_other_files_and_empty_folder(tmp_path):
    assert music.pick(tmp_path) is None
    (tmp_path / "notes.txt").write_text("x")
    assert music.pick(tmp_path) is None
    write_wav(tmp_path / "b.wav")
    assert music.pick(tmp_path).name == "b.wav"


def test_play_music_streams_the_song_after_the_reply(clock, tmp_path, monkeypatch):
    write_wav(tmp_path / "s.wav", rate=24000, seconds=0.4)
    monkeypatch.setattr(music, "MUSIC_DIR", tmp_path)
    monkeypatch.setattr(music, "pick", lambda: tmp_path / "s.wav")
    session = FakeSession(
        [[call("play_music")], [msg(server_content=content(turn_complete=True))]]
    )
    client = make_client(clock, session)
    with client.websocket_connect("/api/voice?deviceId=m1") as ws:
        assert ws.receive_json() == {"type": "ready"}
        got, done = [], 0
        while done < 2:
            m = ws.receive()
            if m.get("bytes") is not None:
                got.append(m["bytes"])
            elif '"turn_complete"' in m["text"]:
                done += 1
        ws.send_text('{"type": "end"}')
    assert sum(len(b) for b in got) == int(0.4 * 24000) * 2
    assert session.tool_responses[0][0].response["ok"] is True
    assert "m1" not in music.active


def test_play_music_with_no_songs_says_so(clock, monkeypatch):
    monkeypatch.setattr(music, "pick", lambda: None)
    session = FakeSession([[call("play_music")], [msg(server_content=content(turn_complete=True))]])
    client = make_client(clock, session)
    with client.websocket_connect("/api/voice?deviceId=m2") as ws:
        ws.receive_json()
        ws.receive()  # turn_complete
        ws.send_text('{"type": "end"}')
    assert session.tool_responses[0][0].response["ok"] is False


def test_stop_audio_from_the_board_ends_the_song(clock, tmp_path, monkeypatch):
    write_wav(tmp_path / "s.wav", rate=24000, seconds=20)
    monkeypatch.setattr(music, "pick", lambda: tmp_path / "s.wav")
    session = FakeSession([[call("play_music")], [msg(server_content=content(turn_complete=True))]])
    client = make_client(clock, session)
    with client.websocket_connect("/api/voice?deviceId=m3") as ws:
        ws.receive_json()
        seen_tc = 0
        while True:
            m = ws.receive()
            if m.get("bytes") is not None:
                break
            if '"turn_complete"' in m["text"]:
                seen_tc += 1
        ws.send_text('{"type": "stop_audio"}')
        saw_interrupt = False
        for _ in range(60):
            m = ws.receive()
            if m.get("text") and '"interrupted"' in m["text"]:
                saw_interrupt = True
                break
        ws.send_text('{"type": "end"}')
    assert saw_interrupt
    assert "m3" not in music.active
