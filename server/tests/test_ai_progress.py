from fastapi.testclient import TestClient
from app import db, voice
from app.main import create_app
from app.service import SessionService


def test_sync_retry_restart_scope_and_midnight(clock, monkeypatch):
    clock.t = 1704132000  # 2024-01-02 01:00 Bangkok
    svc = SessionService(now=clock)
    client = TestClient(create_app(service=svc, voice_connect=lambda: None))
    monkeypatch.setenv("API_TOKEN", "private")
    def finish(machine, timestamp, reps):
        sid = db.create_session(timestamp, "device", machine)
        db.close_session(sid, timestamp, 60, reps)
        return sid
    finish("A", "2024-01-01T16:59:59+00:00", 3)
    finish("B", "2024-01-01T17:00:00+00:00", 99)
    sid = finish("A", "2024-01-01T17:00:00+00:00", 7)
    db.create_session("2024-01-01T17:20:00+00:00", "app", "A")
    svc.report_pain(0, "private words", "A")
    url = f"/api/sessions/{sid}/claim"
    def send(device="A", patient="secret", before=5):
        return client.post(url, json={"patientCode":patient,
            "scores":{"deviceId":device,"before":before,"after":0}})
    assert send().status_code == 401
    client.headers["Authorization"] = "Bearer private"
    assert send("B").status_code == 409
    assert send(before=True).status_code == 422
    assert send(before=11).status_code == 422
    for _ in range(20):
        assert send().json()["scoresSaved"]
    assert send(patient="other").status_code == send(before=2).status_code == 409
    assert not svc.claim(sid, "other")
    svc = SessionService(now=clock)
    result = voice.run_tool(svc, "A", "get_progress", {"days":1,"deviceId":"B"})
    assert result["previous"]["reps"] == 3
    row = result["current"]
    assert row["sessions"] == row["activeDays"] == row["appPairs"] == 1
    assert row["seconds"] == 60 and row["reps"] == 7
    assert row["avgBefore"] == 5 and row["avgAfter"] == row["avgVoiceScore"] == 0
    assert "secret" not in str(result) and "private words" not in str(result)
    assert "private words" not in str(voice.run_tool(svc,"A","get_history",{}))
    empty = voice.run_tool(svc,"C","get_progress",{})["current"]
    assert empty["avgBefore"] is None and empty["avgVoiceScore"] is None
    for days in (0, 91, True, 1.5, "1"):
        assert not voice.run_tool(svc,"A","get_progress",{"days":days})["ok"]
