import hashlib
import hmac
import importlib
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
import requests
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient

from app import firmware_ota as ota, ota_publish as api
from app.main import create_app
from scripts import publish_firmware as legacy


def package(key, role, version, fill=1, token=b"device-token", damaged=False):
    _, chip, _ = ota.ROLES[role]
    image = bytearray([fill]) * 65536
    image[0] = 0xe9
    image[12:14] = chip.to_bytes(2, "little")
    label = f"MedFlex-OTA-v1/{role}/{version}\0".encode()
    image[64:64+len(label)] = label
    image[23] = 1
    public = key.public_key().public_bytes(serialization.Encoding.PEM,
                                            serialization.PublicFormat.SubjectPublicKeyInfo)
    image[256:256+len(public)] = public
    image[512:576] = hmac.digest(token, b"medflex-ota-read-v1/"+role.encode(),"sha256").hex().encode()
    image[-32:] = hashlib.sha256(image[:-32]).digest()
    if damaged:
        image[-1] ^= 1
    head = ota.metadata(role, version, image)
    signature = key.sign(head, ec.ECDSA(hashes.SHA256()))
    return (head + bytes([len(signature)]) + signature).ljust(ota.PREFIX, b"\0") + image


@pytest.fixture
def feed(tmp_path, monkeypatch):
    key = ec.generate_private_key(ec.SECP256R1())
    monkeypatch.setattr(ota, "ROOT", tmp_path / "feed")
    monkeypatch.setattr(ota, "KEY", tmp_path / "public")
    monkeypatch.setattr(api.admin, "pending_request", lambda: False)
    monkeypatch.setenv("API_TOKEN", "device-token")
    monkeypatch.setenv("ADMIN_TOKEN", "admin-token")
    ota.KEY.write_bytes(key.public_key().public_bytes(serialization.Encoding.PEM,
                                                       serialization.PublicFormat.SubjectPublicKeyInfo))
    app = create_app(voice_connect=lambda: None)
    client = TestClient(app)
    def make(version, fill=1):
        return b"".join(package(key, role, version, fill) for role in ota.ROLES)
    def headers(payload, timestamp=None):
        stamp = int(time.time()) if timestamp is None else timestamp
        proof = key.sign(api.intent(stamp, payload), ec.ECDSA(hashes.SHA256()))
        return {"Authorization":"Bearer device-token", "X-Admin-Key":"admin-token",
                "Content-Type":"application/octet-stream", "X-OTA-Time":str(stamp),
                "X-OTA-Proof":proof.hex()}
    def send(payload, auth=None):
        return client.post(api.PATH, headers=auth if auth is not None else headers(payload), content=payload)
    return key, make, headers, send, client


def test_security_and_replay(feed, monkeypatch):
    key, make, headers, send, client = feed
    pair = make(4)
    auth = headers(pair)
    for header in ("Authorization","X-Admin-Key","X-OTA-Proof","X-OTA-Time"):
        assert send(pair,{k:v for k,v in auth.items() if k!=header}).status_code in (401,403)
    assert send(pair, headers(pair,int(time.time())-301)).status_code == 403
    assert send(pair, headers(pair,int(time.time())+301)).status_code == 403
    assert send(pair,{**auth,"Content-Length":str(api.LIMIT+1)}).status_code == 413
    assert send(pair,{**auth,"Content-Length":str(len(pair)+1)}).status_code == 400
    assert send(pair,{**auth,"Content-Length":str(len(pair)-1)}).status_code == 413
    assert send(pair,{**auth,"Content-Encoding":"gzip"}).status_code == 415
    assert client.post(api.PATH+"?token=device-token",headers=auth,content=pair).status_code==401
    assert send(make(5),auth).status_code == 422
    assert send(pair[:-1]+b"x").status_code == 422
    for bad in ({"token":b"retired-token"}, {"damaged": True}):
        assert send(package(key,"controller",4)+package(key,"display",4,**bad)).status_code == 422
    assert send(package(key,"controller",5)+package(key,"display",4)).status_code == 422
    assert send(package(key,"display",4)+package(key,"controller",4)).status_code == 422
    assert not ota.ROOT.exists()
    receipt = send(pair,auth).json()
    assert receipt["version"] == 4
    assert send(pair).json()==receipt
    assert send(make(4,2)).status_code==send(make(3)).status_code==409
    for role in ota.ROLES:
        url = "/api/firmware/"+role+"/"
        token = hmac.digest(b"device-token",b"medflex-ota-read-v1/"+role.encode(),"sha256").hex()
        reader = {"Authorization":"Bearer "+token}
        assert send(pair,{**auth,**reader}).status_code==401
        assert client.get(url+"manifest",headers=reader).content==ota.active_package(role)[:ota.PREFIX]
        image = client.get(url+receipt[role],headers=reader).content
        assert hashlib.sha256(image).hexdigest()==receipt[role]
    monkeypatch.setenv("ADMIN_TOKEN","")
    assert send(make(5)).status_code==503


@pytest.mark.parametrize("damage", ["version=1", "display=X'00'", "display=controller"])
def test_corrupt_pair_blocks_both_read_and_replacement(feed, damage):
    _, make, _, send, client = feed
    assert send(make(7)).status_code == 200
    with ota.writer(ota.ROOT) as conn:
        conn.execute("UPDATE active SET " + damage)
    token = hmac.digest(b"device-token", b"medflex-ota-read-v1/controller", "sha256").hex()
    response = client.get("/api/firmware/controller/manifest", headers={"Authorization":"Bearer "+token})
    assert response.status_code == 503
    assert send(make(6)).status_code == 503
    assert send(make(8)).status_code == 503


def test_transaction_abort_and_recovery(feed, monkeypatch):
    key, make, headers, send, client = feed
    pair = make(4)
    assert send(pair).status_code == 200
    old = [ota.active_package(role) for role in ota.ROLES]
    for error, status in ((sqlite3.OperationalError("disk full"),503),(api.HTTPException(409,"busy"),409)):
        calls = []
        def late_failure(service):
            calls.append(True)
            if len(calls)==2:
                raise error
        with monkeypatch.context() as patch:
            patch.setattr(api,"idle", late_failure)
            assert send(make(5)).status_code==status
        assert len(calls)==2
        assert [ota.active_package(role) for role in ota.ROLES]==old
    assert send(make(5)).status_code==200


def test_process_exit_with_uncommitted_flash_images(feed):
    _, make, _, send, _ = feed
    pair = make(4)
    assert send(pair).status_code == 200
    # Force dirty pages out to the temporary test DB. Exit before commit,
    # bypassing Python cleanup, then recover through the normal download path.
    crash = """
import os, sqlite3, sys
conn = sqlite3.connect(sys.argv[1])
conn.execute('PRAGMA cache_size=8')
conn.execute('BEGIN IMMEDIATE')
conn.execute('UPDATE active SET version=9,controller=zeroblob(3000000),display=zeroblob(1800000)')
os._exit(19)
"""
    child = subprocess.run([sys.executable, "-c", crash, str(ota.ROOT / ota.DATABASE)], timeout=30)
    assert child.returncode == 19
    assert b"".join(ota.active_package(r) for r in ota.ROLES) == pair
    assert send(make(5)).status_code == 200


def test_busy_and_partial_uploads_never_replace_live_pair(feed, monkeypatch):
    _, make, headers, send, client = feed
    old = make(4)
    assert send(old).status_code == 200
    new = make(5)
    with monkeypatch.context() as patch:
        patch.setattr(api.admin,"pending_request",lambda: True)
        assert send(new).status_code == 409
    auth = {**headers(new), "Content-Length":str(len(new))}
    for cut in range(0,len(new),4096):
        assert send(new[:cut],auth).status_code == 400
        assert b"".join(ota.active_package(r) for r in ota.ROLES) == old
    assert send(new,auth).status_code == 200


def test_migration_and_concurrent_publishers(feed, tmp_path):
    key, make, headers, send, client = feed
    path = tmp_path/"local.ota"
    path.write_bytes(package(key,"controller",7))
    def manual():
        legacy.publish("controller",path,root=ota.ROOT,keyfile=ota.KEY)
    manual()
    assert send(make(6)).status_code==409
    assert ota.active_package("controller")==path.read_bytes()
    data = [make(i) for i in range(8,24)]
    with ThreadPoolExecutor(max_workers=6) as pool:
        results=list(pool.map(send,data))
    assert all(r.status_code in (200,409) for r in results)
    assert any(r.status_code==200 for r in results)
    top=max(r.json()["version"] for r in results if r.status_code==200)
    assert b"".join(ota.active_package(r) for r in ota.ROLES)==data[top-8]
    with pytest.raises(ValueError,match="paired"):
        manual()


def test_client_lost_ack_and_redirect(feed, monkeypatch, tmp_path):
    key, make, headers, send, client = feed
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]/"firmware/tools"))
    uploader = importlib.import_module("ota_publish")
    monkeypatch.setattr(uploader.local, "FW", tmp_path)
    folder = tmp_path/".build/signed/4"
    folder.mkdir(parents=True)
    for role in ota.ROLES:
        (folder/(role+".ota")).write_bytes(package(key,role,4))
    payload, receipt = uploader.prepare(4,False)
    calls=[]
    class Network:
        def post(self,url,*,headers,data,allow_redirects,timeout):
            assert not allow_redirects and url=="https://medflex.dpdns.org/api/admin/firmware"
            calls.append(url)
            result=send(data,headers)
            if len(calls)==1:
                raise requests.Timeout()
            if len(calls)==2:
                raise requests.exceptions.ChunkedEncodingError()
            return result
    def run(session):
        uploader.deliver(session,payload,receipt,"device-token","admin-token",key,sleep=lambda _:None)
    run(Network())
    assert len(calls)==3
    class BadConflict:
        def post(self,*args,**kwargs):
            return type("Result", (), {"status_code":409, "json":lambda self: []})()
    with pytest.raises(RuntimeError,match="409"):
        run(BadConflict())
    class Redirect:
        def post(self,*args,**kwargs):
            response=requests.Response()
            response.status_code=307
            return response
    with pytest.raises(RuntimeError,match="307"):
        run(Redirect())
    class WrongReceipt:
        def post(self,*args,**kwargs):
            return type("Result", (), {"status_code":200, "json":lambda self: {"version":4}})()
    with pytest.raises(ValueError,match="receipt"):
        run(WrongReceipt())
    class Busy:
        def post(self,*args,**kwargs):
            calls.append("busy")
            return type("Result", (), {"status_code":409, "json":lambda self: {"detail":"busy"}})()
    with pytest.raises(RuntimeError,match="unconfirmed"):
        run(Busy())
    assert calls.count("busy")==5
    monkeypatch.setenv("MEDFLEX_SERVER","http://other.example")
    with pytest.raises(ValueError, match="unexpected server"):
        uploader.credentials()


def test_signing_retry_never_overwrites_a_package(feed, monkeypatch, tmp_path):
    key, _, _, _, _ = feed
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]/"firmware/tools"))
    uploader = importlib.import_module("ota_publish")
    monkeypatch.setattr(uploader.local, "FW", tmp_path)
    monkeypatch.setattr(uploader.local, "KEY", ota.KEY)
    monkeypatch.setattr(uploader.local, "signing_key", lambda: key)
    config = tmp_path/"pt-leg-controller"
    config.mkdir()
    (config/"secrets.h").write_text('#define SERVER_TOKEN "device-token"')
    for role in ota.ROLES:
        directory = tmp_path/".build"/role
        directory.mkdir(parents=True)
        image = directory/f"pt-leg-{role}.ino.bin"
        image.write_bytes(package(key,role,7)[ota.PREFIX:])
    payload, receipt = uploader.prepare(7,True)
    assert uploader.prepare(7,True)==(payload,receipt)
    image.write_bytes(package(key,"display",7,2)[ota.PREFIX:])
    with pytest.raises(ValueError,match="already signed"):
        uploader.prepare(7,True)
    assert uploader.prepare(7,False)==(payload,receipt)
    image.write_bytes(package(key,"display",8,damaged=True)[ota.PREFIX:])
    with pytest.raises(ValueError,match="checksum"):
        uploader.local.sign("display",8)
    assert not (tmp_path/".build/signed/8/display.ota").exists()
