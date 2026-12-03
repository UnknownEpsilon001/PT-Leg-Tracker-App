# [TH] เทสการตรวจโทเคนของคำขอที่มาทาง Cloudflare tunnel
# Token check for requests that come through the Cloudflare tunnel.
import re

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.main import create_app
from app.service import SessionService

TUNNEL = {"CF-Connecting-IP": "203.0.113.9"}


@pytest.fixture
def client(clock, monkeypatch):
    monkeypatch.setenv("API_TOKEN", "s3cret-token")
    return TestClient(create_app(service=SessionService(now=clock)))


def test_lan_requests_need_no_token(client):
    assert client.get("/api/sessions/current").status_code == 200
    assert client.get("/api/device/command").status_code == 200


def test_tunnel_request_without_token_is_refused(client):
    res = client.post("/api/sessions/start", headers=TUNNEL)
    assert res.status_code == 401
    # nothing was queued for the device
    assert client.get("/api/device/command").json()["command"] is None


def test_tunnel_request_with_wrong_token_is_refused(client):
    headers = {**TUNNEL, "Authorization": "Bearer nope"}
    assert client.get("/api/sessions/current", headers=headers).status_code == 401


def test_tunnel_request_with_token_passes(client):
    headers = {**TUNNEL, "Authorization": "Bearer s3cret-token"}
    assert client.get("/api/sessions/current", headers=headers).status_code == 200
    assert client.get("/api/sessions/current?token=s3cret-token", headers=TUNNEL).status_code == 200


def test_website_is_public_through_tunnel_but_api_is_not(client):
    page = client.get("/", headers=TUNNEL)
    assert page.status_code == 200
    assert "text/html" in page.headers["content-type"]
    # an unknown /api path is still locked, not served by the site
    assert client.get("/api/nope", headers=TUNNEL).status_code == 401
    # browsers must re-check, so an old script never meets a new media.json
    assert page.headers["cache-control"] == "no-cache"


def test_website_links_local_files_with_a_version(client):
    html = client.get("/").text
    assert re.search(r'src="script\.js\?v=[0-9a-f]+"', html)
    assert re.search(r'href="style\.css\?v=[0-9a-f]+"', html)
    assert re.search(r'src="img/logo\.png\?v=[0-9a-f]+"', html)
    # outside links are left alone
    assert 'href="https://fonts.googleapis.com"' in html
    # the versioned URL still serves the file
    assert client.get(re.search(r'src="(script\.js\?v=[0-9a-f]+)"', html).group(1)).status_code == 200


def test_website_path_windows_cannot_name_is_404_not_500(client):
    res = client.get("/media/https://github.com/x/med-flex.apk", headers=TUNNEL)
    assert res.status_code == 404


def test_401_still_carries_cors_headers(client):
    res = client.get("/api/sessions/current", headers={**TUNNEL, "Origin": "https://localhost"})
    assert res.status_code == 401
    assert res.headers["access-control-allow-origin"] == "*"


def test_preflight_passes_without_token(client):
    res = client.options(
        "/api/sessions/start",
        headers={
            **TUNNEL,
            "Origin": "https://localhost",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "authorization",
        },
    )
    assert res.status_code == 200


def test_tunnel_is_refused_when_no_token_is_configured(clock, monkeypatch):
    monkeypatch.delenv("API_TOKEN", raising=False)
    monkeypatch.setattr("app.main.load_env", lambda: None)  # ignore a real server/.env
    client = TestClient(create_app(service=SessionService(now=clock)))
    headers = {**TUNNEL, "Authorization": "Bearer "}
    assert client.get("/api/sessions/current", headers=headers).status_code == 401
    assert client.get("/api/sessions/current").status_code == 200


def test_voice_socket_through_tunnel_needs_token(client):
    with pytest.raises(WebSocketDisconnect) as closed:
        with client.websocket_connect("/api/voice", headers=TUNNEL):
            pass
    assert closed.value.code == 1008
