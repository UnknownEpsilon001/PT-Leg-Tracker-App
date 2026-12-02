# [TH] เทสการอัปเดตเซิร์ฟเวอร์จากระยะไกล: กุญแจแอดมิน ไม่อัปเดตระหว่างมีเซสชัน และการตรวจรีลีสทุกชั่วโมง
# Remote server update: the admin key, no update during a session, the hourly release check.
import io
import json
import subprocess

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


def test_no_update_while_a_voice_call_is_open(env, client, service):
    assert service.open_voice("d1", 1)
    assert client.post("/api/admin/update", headers=KEY).status_code == 409
    assert admin.auto_update_once(service) is None
    assert not env.exists()


def test_pending_update_blocks_new_remote_starts_and_voice(env, client, service):
    assert client.post("/api/admin/update", headers=KEY).status_code == 202
    assert client.post("/api/sessions/start").status_code == 409
    assert not service.open_voice("default", 1)


def test_supervisor_waits_if_device_starts_at_panel(env, client, service):
    local = TestClient(create_app(service=service), client=("127.0.0.1", 50400))
    assert client.get("/api/admin/update/ready").status_code == 404
    assert local.get("/api/admin/update/ready").json() == {"ready": False}
    assert local.post("/api/admin/update", headers=KEY).status_code == 202
    assert local.get("/api/admin/update/ready").json() == {"ready": True}
    # A running heartbeat can be the first thing we hear from the controller.
    service.handle_heartbeat("running", 1, 0)
    assert local.get("/api/admin/update/ready").json() == {"ready": False}
    service.handle_heartbeat("idle", 0, 0)
    assert local.get("/api/admin/update/ready").json() == {"ready": True}


def test_auto_update_rechecks_after_fetching_tags(env, service, monkeypatch):
    def fetch(fetch=True):
        assert service.open_voice("default", 1)
        return "v1.2.0"

    monkeypatch.setattr(admin, "latest_release", fetch)
    assert admin.auto_update_once(service) is None
    assert not env.exists()


@pytest.mark.parametrize("has_signature", [False, True])
def test_release_discovery_requires_published_assets(monkeypatch, has_signature):
    calls = []

    def git(*args, timeout=10):
        calls.append(args)
        origin = "https://github.com/example/project.git\n" if args[0] == "remote" else ""
        return subprocess.CompletedProcess(args, 0, stdout=origin)

    def release(request, timeout):
        assert request.full_url == "https://api.github.com/repos/example/project/releases/latest"
        assets = [{"name": "manifest.json", "state": "uploaded"}]
        if has_signature:
            assets.append({"name": "manifest.sig", "state": "uploaded"})
        return io.BytesIO(json.dumps({"tag_name": "v1.2.0", "assets": assets}).encode())

    monkeypatch.setattr(admin, "_git", git)
    monkeypatch.setattr(admin.http, "urlopen", release)
    assert admin.latest_release() == ("v1.2.0" if has_signature else None)
    if has_signature:
        assert ("rev-parse", "--verify", "refs/tags/v1.2.0^{commit}") in calls
    else:
        assert calls == [("remote", "get-url", "origin")]
