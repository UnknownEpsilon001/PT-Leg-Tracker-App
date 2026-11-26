# [TH] เทสการอ่านอาการเจ็บที่ผู้ป่วยแจ้งผู้ช่วยเสียง ผ่าน GET /api/pain-reports
# Reading pain reports made to the voice assistant, via GET /api/pain-reports.
from fastapi.testclient import TestClient

from app.main import create_app
from app.service import SessionService


def test_reports_are_per_device_and_newest_first(clock):
    svc = SessionService(now=clock)
    session_id = svc.handle_event("started", 0, 0, "d1")
    svc.report_pain(6, "เจ็บเข่าขวา", "d1")
    clock.advance(60)
    svc.report_pain(None, "ปวดตึง", "d1")
    svc.report_pain(3, "อีกเครื่อง", "d2")

    client = TestClient(create_app(service=svc))
    res = client.get("/api/pain-reports?deviceId=d1")
    assert res.status_code == 200
    body = res.json()
    assert [r["note"] for r in body] == ["ปวดตึง", "เจ็บเข่าขวา"]
    assert body[1]["level"] == 6 and body[1]["sessionId"] == session_id
    assert body[0]["level"] is None
    assert set(body[0]) == {"id", "reportedAt", "level", "note", "sessionId"}


def test_no_reports_is_an_empty_list(clock):
    client = TestClient(create_app(service=SessionService(now=clock)))
    assert client.get("/api/pain-reports?deviceId=nobody").json() == []
