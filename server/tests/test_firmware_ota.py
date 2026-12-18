import hashlib
import hmac
import random

import pytest
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient

from app import firmware_ota as ota
from app.main import create_app
from app.service import ConflictError, SessionService


def signed(key, role, version=2):
    image = bytearray(65536)
    image[0] = 0xe9
    image[12] = ota.ROLES[role][1]
    tag = f"MedFlex-OTA-v1/{role}/{version}\0".encode()
    image[256:256+len(tag)] = tag
    image = bytes(image)
    head = ota.metadata(role, version, image)
    sig = key.sign(head, ec.ECDSA(hashes.SHA256()))
    return (head + bytes([len(sig)]) + sig).ljust(ota.PREFIX, b"\0") + image


@pytest.mark.parametrize("role", ota.ROLES)
def test_signed_release(role, monkeypatch, tmp_path, clock):
    svc = SessionService(now=clock)
    client = TestClient(create_app(service=svc, voice_connect=lambda: None))
    monkeypatch.setenv("API_TOKEN", "test-only")
    monkeypatch.setattr(ota, "ROOT", tmp_path)
    monkeypatch.setattr(ota, "KEY", tmp_path / "pub")
    monkeypatch.setattr(ota.admin, "pending_request", lambda: False)
    priv = ec.generate_private_key(ec.SECP256R1())
    ota.KEY.write_bytes(priv.public_key().public_bytes(serialization.Encoding.PEM,
                                                       serialization.PublicFormat.SubjectPublicKeyInfo))
    url = "/api/firmware/" + role + "/"
    token = hmac.digest(b"test-only", b"medflex-ota-read-v1/" + role.encode(), "sha256").hex()
    headers = {"Authorization": "Bearer " + token, "CF-Connecting-IP": "local"}
    def get(part="manifest"):
        return client.get(url + part, headers=headers)
    assert client.get(url+"manifest").status_code == 401
    other = "controller" if role == "display" else "display"
    assert client.get("/api/firmware/"+other+"/manifest", headers=headers).status_code == 401
    assert client.get(url+"manifest?token=test-only").status_code == 401
    assert get().status_code == 204
    path = tmp_path / (role + ".ota")
    package = signed(priv, role)
    path.write_bytes(package)
    assert get().content == package[:ota.PREFIX]
    digest = hashlib.sha256(package[ota.PREFIX:]).hexdigest()
    assert get(digest).content == package[ota.PREFIX:]
    assert get("0"*64).status_code == 404
    svc.queue_start()
    assert get().status_code == get(digest).status_code == 409
    svc.queue_stop()
    svc.handle_heartbeat("idle", 0, 0, start_block="updating")
    for cmd in ("start", "voice_start"):
        with pytest.raises(ConflictError):
            svc.queue_start(command=cmd)
    assert get().status_code == 200
    path.write_bytes(signed(priv, role, 3))
    assert get(digest).status_code == 404
    path.write_bytes(signed(ec.generate_private_key(ec.SECP256R1()), role))
    assert get().status_code == 503
    path.write_bytes(signed(priv, "controller" if role == "display" else "display"))
    assert get().status_code == 503
    monkeypatch.setenv("API_TOKEN", "")
    assert get().status_code == 401


def test_package_integrity_stress():
    rng = random.Random(20261218)
    key = ec.generate_private_key(ec.SECP256R1())
    pub = key.public_key()
    for role in ota.ROLES:
        package = signed(key, role)
        for i in range(1000):
            copy = bytearray(package)
            if i % 2:
                copy[rng.randrange(len(copy))] ^= 1 << rng.randrange(8)
            else:
                del copy[rng.randrange(len(copy)):]
            with pytest.raises((InvalidSignature, ValueError)):
                ota.unpack(role, bytes(copy), pub)


def test_interrupted_publish_keeps_previous_signed_release(tmp_path, monkeypatch):
    from scripts import publish_firmware as stage
    key = ec.generate_private_key(ec.SECP256R1())
    pub = tmp_path / "key"
    pub.write_bytes(key.public_key().public_bytes(serialization.Encoding.PEM,
                                                 serialization.PublicFormat.SubjectPublicKeyInfo))
    source = tmp_path / "source"
    target = tmp_path / "feed"
    source.write_bytes(signed(key, "display", 4))
    def promote():
        return stage.publish("display", source, root=target, keyfile=pub)
    assert promote()[0] == 4
    saved = (target / "display.ota").read_bytes()
    for version in (3, 4):
        source.write_bytes(signed(key, "display", version))
        with pytest.raises(ValueError):
            promote()
    source.write_bytes(signed(key, "display", 5))
    def power_loss(*args):
        raise OSError("interrupted before atomic rename")
    with monkeypatch.context() as patch:
        patch.setattr(stage.os, "replace", power_loss)
        with pytest.raises(OSError):
            promote()
    assert (target / "display.ota").read_bytes() == saved
    original = type(target).read_bytes
    def damaged_read(path):
        result = original(path)
        if path.parent == target and path.name != "display.ota":
            return result[:-1]
        return result
    with monkeypatch.context() as patch:
        patch.setattr(type(target), "read_bytes", damaged_read)
        with pytest.raises(OSError, match="readback"):
            promote()
    assert (target / "display.ota").read_bytes() == saved
    assert promote()[0] == 5
