# [TH] เทสการอัปเดตเซิร์ฟเวอร์จากระยะไกล: กุญแจแอดมิน ไม่อัปเดตระหว่างมีเซสชัน และการตรวจรีลีสทุกชั่วโมง
# Remote server update: the admin key, no update during a session, the hourly release check.
import json

import pytest
from fastapi.testclient import TestClient

from app import admin
from app.main import create_app
from app.service import SessionService

KEY = {"X-Admin-Key": "admin-s3cret"}


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("ADMIN_TOKEN", "admin-s3cret")
    monkeypatch.setenv("PTLT_SUPERVISED", "1")
    monkeypatch.setattr(admin, "REQUEST_FILE", tmp_path / "update-request.json")
    monkeypatch.setattr(admin, "FAILED_FILE", tmp_path / "update-failed.json")
    monkeypatch.setattr(admin, "on_main", lambda ref: True)
    monkeypatch.setattr(admin, "latest_release", lambda fetch=True: "v1.2.0")
    monkeypatch.setattr(admin, "has_commit", lambda ref: False)
    return tmp_path / "update-request.json"


@pytest.fixture
def service(clock):
    return SessionService(now=clock)


@pytest.fixture
def client(service):
    return TestClient(create_app(service=service))


def start_session(client, service, clock):
    client.post("/api/device/heartbeat", json={"state": "idle", "elapsedSec": 0, "reps": 0})
    client.post("/api/sessions/start")
    client.get("/api/device/command")
    client.post("/api/device/event", json={"type": "started"})
    client.post("/api/device/heartbeat", json={"state": "running", "elapsedSec": 5, "reps": 0})


def test_update_needs_the_admin_key(env, client):
    assert client.post("/api/admin/update").status_code == 401
    assert client.post("/api/admin/update", headers={"X-Admin-Key": "wrong"}).status_code == 401
    assert client.get("/api/admin/version").status_code == 401
    assert not env.exists()


def test_no_admin_token_set_refuses_everyone(env, client, monkeypatch):
    monkeypatch.delenv("ADMIN_TOKEN")
    assert client.post("/api/admin/update", headers=KEY).status_code == 503


def test_update_writes_the_request_for_the_supervisor(env, client):
    res = client.post("/api/admin/update", headers=KEY)
    assert res.status_code == 202
    assert json.loads(env.read_text())["ref"] == "origin/main"
    # a second request while the first waits is refused
    assert client.post("/api/admin/update", headers=KEY).status_code == 409


def test_release_target_uses_the_newest_tag(env, client):
    res = client.post("/api/admin/update", headers=KEY, json={"target": "release"})
    assert res.status_code == 202
    assert json.loads(env.read_text())["ref"] == "v1.2.0"


def test_unsupervised_server_refuses(env, client, monkeypatch):
    monkeypatch.delenv("PTLT_SUPERVISED")
    assert client.post("/api/admin/update", headers=KEY).status_code == 503
    assert not env.exists()


def test_no_update_during_a_session(env, client, service, clock):
    start_session(client, service, clock)
    assert client.get("/api/sessions/current").json()["state"] == "running"
    assert client.post("/api/admin/update", headers=KEY).status_code == 409
    assert not env.exists()


def test_session_of_a_silent_device_does_not_block(env, client, service, clock):
    start_session(client, service, clock)
    clock.advance(600)
    assert not service.busy()
    assert client.post("/api/admin/update", headers=KEY).status_code == 202


def test_version_reports_release_state(env, client):
    body = client.get("/api/admin/version", headers=KEY).json()
    assert body["latestRelease"] == "v1.2.0"
    assert body["hasLatestRelease"] is False
    assert body["supervised"] is True
    assert body["pending"] is None
    assert "commit" in body["running"]


def test_auto_update_requests_a_new_release_when_idle(env, service):
    assert admin.auto_update_once(service) == "v1.2.0"
    assert json.loads(env.read_text())["by"] == "auto"


def test_auto_update_skips_when_current_or_busy(env, client, service, clock, monkeypatch):
    monkeypatch.setattr(admin, "has_commit", lambda ref: True)
    assert admin.auto_update_once(service) is None
    monkeypatch.setattr(admin, "has_commit", lambda ref: False)
    start_session(client, service, clock)
    assert admin.auto_update_once(service) is None
    assert not env.exists()


def test_auto_update_off_without_supervisor(env, service, monkeypatch):
    monkeypatch.delenv("PTLT_SUPERVISED")
    assert admin.start_auto_update(service) is None


def test_auto_update_does_not_retry_a_failed_release(env, service):
    admin.FAILED_FILE.write_text(json.dumps({"ref": "v1.2.0"}))
    assert admin.auto_update_once(service) is None
    assert not env.exists()


def test_manual_update_clears_the_failed_mark(env, client):
    admin.FAILED_FILE.write_text(json.dumps({"ref": "v1.2.0"}))
    assert client.post("/api/admin/update", headers=KEY, json={"target": "release"}).status_code == 202
    assert not admin.FAILED_FILE.exists()


def test_tag_not_on_main_is_never_installed(env, client, service, monkeypatch):
    monkeypatch.setattr(admin, "on_main", lambda ref: False)
    assert admin.auto_update_once(service) is None
    res = client.post("/api/admin/update", headers=KEY, json={"target": "release"})
    assert res.status_code == 409
    assert not env.exists()


def test_no_update_while_a_voice_call_is_open(env, client, service, monkeypatch):
    monkeypatch.setattr(admin.voice, "_open", {"d1"})
    assert client.post("/api/admin/update", headers=KEY).status_code == 409
    assert admin.auto_update_once(service) is None
    assert not env.exists()


def test_a_session_started_during_the_release_lookup_cancels_the_update(
    env, client, service, clock, monkeypatch
):
    def slow_lookup(fetch=True):
        start_session(client, service, clock)  # someone starts while git fetch runs
        return "v1.2.0"

    monkeypatch.setattr(admin, "latest_release", slow_lookup)
    assert admin.auto_update_once(service) is None
    assert not env.exists()
    assert service.closing is False


def test_no_new_start_once_an_update_is_handed_over(env, client, service):
    assert admin.auto_update_once(service) == "v1.2.0"
    assert client.post("/api/sessions/start").status_code == 409


def test_logs_and_status_need_the_admin_key(env, client):
    assert client.get("/api/admin/logs").status_code == 401
    assert client.get("/api/admin/status").status_code == 401


def test_logs_returns_recent_lines_and_status_reports_the_server(env, client):
    import logging

    logging.getLogger("uvicorn.error").warning("hello from the test")
    lines = client.get("/api/admin/logs?lines=50", headers=KEY).json()["lines"]
    assert any("hello from the test" in line for line in lines)
    body = client.get("/api/admin/status", headers=KEY).json()
    assert body["running"]["name"] == "server"
    assert body["voiceOpen"] == [] and body["closing"] is False and body["busy"] is False


def test_status_shows_where_public_settings_come_from(env, client, tmp_path, monkeypatch):
    from app import voice

    f = tmp_path / ".env"
    f.write_text("NOISE_FILTER=deepfilter\nGEMINI_API_KEY=secret-do-not-show\n# VOICE_RECORD=1\n")
    monkeypatch.setenv("NOISE_FILTER", "rnnoise")  # a real variable beats the file
    rep = voice.env_report(f)
    assert rep["settings"]["NOISE_FILTER"] == {"inFile": "deepfilter", "inProcess": "rnnoise"}
    assert "GEMINI_API_KEY" not in str(rep) and "secret-do-not-show" not in str(rep)
    assert "VOICE_RECORD" not in rep["settings"] or rep["settings"]["VOICE_RECORD"]["inFile"] is None
    assert "env" in client.get("/api/admin/status", headers=KEY).json()


def test_failed_update_write_reopens_service(env, client, service, monkeypatch):
    def fail(*args, **kwargs):
        raise OSError("write failed")

    monkeypatch.setattr(type(env), "replace", fail)
    assert client.post("/api/admin/update", headers=KEY).status_code == 503
    assert not service.closing
    assert not env.exists()
    assert not list(env.parent.glob(".update-*"))
    service.queue_start()


def test_update_admission_rechecks_after_lookup(env, service):
    first = admin.close_and_request(service, "origin/main", "admin")
    assert first
    assert admin.close_and_request(service, "v1.2.0", "auto") is None
    assert json.loads(env.read_text()) == first
    assert service.closing


def test_update_refused_during_stop_delivery(env, client, service):
    service.queue_start()
    service.fetch_command()
    service.queue_stop()
    assert client.post("/api/admin/update", headers=KEY).status_code == 409
    assert service.fetch_command() == "stop"
    assert not env.exists()
