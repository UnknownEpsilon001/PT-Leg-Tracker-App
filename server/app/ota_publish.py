"""Signed, atomic two-board releases. No route for unsigned files or arbitrary paths."""
import hashlib
import hmac
import os
import sqlite3
import threading
import time

import anyio
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi import APIRouter, HTTPException, Request
from starlette.requests import ClientDisconnect

from . import admin, firmware_ota as ota

router = APIRouter()
PATH = "/api/admin/firmware"
LIMIT = sum(size + ota.PREFIX for _, _, size in ota.ROLES.values())
_upload = threading.Lock()


def intent(stamp, payload):
    return b"MedFlex/publish-pair/v1\0" + str(stamp).encode("ascii") + b"\0" + hashlib.sha256(payload).digest()


def verify_pair(payload, key):
    if not 2 * (65536 + ota.PREFIX) <= len(payload) <= LIMIT:
        raise ValueError("size")
    split = ota.PREFIX + ota.HEADER.unpack_from(payload)[3]
    packages = (payload[:split], payload[split:])
    receipt = {}
    public = key.public_bytes(serialization.Encoding.PEM,
                              serialization.PublicFormat.SubjectPublicKeyInfo).strip()
    for role, package in zip(("controller", "display"), packages):
        head, image, digest = ota.unpack(role, package, key)
        if (image[23] != 1 or hashlib.sha256(image[:-32]).digest() != image[-32:]
                or public not in image):
            raise ValueError("invalid application checksum or update identity")
        version = ota.HEADER.unpack_from(head)[2]
        if receipt.setdefault("version", version) != version:
            raise ValueError("version mismatch")
        receipt[role] = digest
    return packages, receipt


def check_credentials(packages, token):
    for role, package in zip(("controller", "display"), packages):
        access = hmac.digest(token.encode(), b"medflex-ota-read-v1/" + role.encode(), "sha256").hex()
        if not token or access.encode() not in package[ota.PREFIX:]:
            raise ValueError("build credentials do not match this server")
        if role == "display" and token.encode() in package[ota.PREFIX:]:
            raise ValueError("unexpected controller credentials")


def idle(service):
    if service.closing or admin.busy(service) or admin.pending_request():
        raise HTTPException(409, "busy")


def install(payload, stamp, proof, service):
    key = serialization.load_pem_public_key(ota.KEY.read_bytes())
    key.verify(proof, intent(stamp, payload), ec.ECDSA(hashes.SHA256()))
    packages, receipt = verify_pair(payload, key)
    check_credentials(packages, os.getenv("API_TOKEN", ""))
    version = receipt["version"]
    with ota.writer(ota.ROOT) as conn:
        row = ota.verified_row(conn)
        if row:
            if row[0] == version and row[1:] == packages:
                return receipt
            if row[0] >= version:
                raise HTTPException(409, "version conflict")
        else:
            # Transition from the original local publisher without downgrading either board.
            for role, package in zip(("controller", "display"), packages):
                path = ota.ROOT / (role + ".ota")
                if path.exists():
                    with path.open("rb") as f:
                        old = f.read(ota.PREFIX + ota.ROLES[role][2] + 1)
                    head, _, _ = ota.unpack(role, old, key)
                    if old != package and ota.HEADER.unpack_from(head)[2] >= version:
                        raise HTTPException(409, "version conflict")
        conn.execute("INSERT OR REPLACE INTO active VALUES (1,?,?,?)", (version, *packages))
        stored = conn.execute("SELECT controller,display FROM active WHERE id=1").fetchone()
        if stored != packages:
            raise OSError("release verification failed")
        # Keep slow network reads, signature checks and large writes outside the control lock.
        conn.execute("PRAGMA busy_timeout=0")
        with service._lock:
            idle(service)
            if abs(time.time() - stamp) > 300:
                raise HTTPException(403, "expired")
            conn.commit()
    return receipt


@router.post(PATH)
async def publish(request: Request):
    headers = request.headers
    secret = os.getenv("API_TOKEN", "")
    if (request.url.query or not secret or len(headers.getlist("authorization")) != 1
            or len(headers.getlist("x-admin-key")) != 1
            or not hmac.compare_digest(headers["authorization"].encode(), ("Bearer " + secret).encode())):
        raise HTTPException(401, "credentials required")
    admin.require_admin(request)
    if (headers.get("content-type") != "application/octet-stream"
            or "content-encoding" in headers or "transfer-encoding" in headers):
        raise HTTPException(415)
    length = headers.get("content-length", "")
    if len(headers.getlist("content-length")) != 1 or not (length.isascii() and length.isdigit() and len(length) <= 8):
        raise HTTPException(411)
    size = int(length)
    if not 2 * (65536 + ota.PREFIX) <= size <= LIMIT:
        raise HTTPException(413)
    stamp = headers.get("x-ota-time", "")
    proof = headers.get("x-ota-proof", "")
    if (len(headers.getlist("x-ota-time")) != 1 or len(headers.getlist("x-ota-proof")) != 1
            or len(stamp) != 10 or not stamp.isascii() or not stamp.isdigit()
            or abs(time.time() - int(stamp)) > 300 or not 16 <= len(proof) <= 144):
        raise HTTPException(403, "invalid release authorization")
    if not _upload.acquire(blocking=False):
        raise HTTPException(409, "busy")
    try:
        service = request.app.state.service
        await anyio.to_thread.run_sync(idle, service)
        data = bytearray()
        with anyio.fail_after(90):
            async for part in request.stream():
                if len(data) + len(part) > size:
                    raise HTTPException(413)
                data.extend(part)
        if len(data) != size:
            raise HTTPException(400, "incomplete upload")
        return await anyio.to_thread.run_sync(install, bytes(data), int(stamp), bytes.fromhex(proof), service)
    except (TimeoutError, ClientDisconnect):
        raise HTTPException(408) from None
    except (InvalidSignature, ValueError):
        raise HTTPException(422, "invalid release") from None
    except (OSError, sqlite3.Error):
        raise HTTPException(503, "storage unavailable") from None
    finally:
        _upload.release()
