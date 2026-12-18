"""Read-only distribution. The release signing key never belongs on the server."""
import hashlib
import hmac
import os
import sqlite3
import struct
from contextlib import closing, contextmanager
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi import APIRouter, HTTPException, Request, Response

from . import admin

router = APIRouter(prefix="/api/firmware")
ROOT = Path(__file__).resolve().parents[1] / "ota-releases"
KEY = Path(__file__).with_name("ota_public.pem")
ROLES = {"controller": (1, 9, 0x300000), "display": (2, 0, 0x1E0000)}
HEADER = struct.Struct(">4sBII32s")
PREFIX = 120  # signed fields, one DER length byte, DER, zero padding
DATABASE = "releases.sqlite3"


@contextmanager
def writer(root):
    """Cross-process lock shared with the legacy USB workstation publisher."""
    root.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(root / DATABASE, timeout=2)) as conn, conn:
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("""CREATE TABLE IF NOT EXISTS active(
            id INTEGER PRIMARY KEY CHECK(id=1), version INTEGER NOT NULL,
            controller BLOB NOT NULL, display BLOB NOT NULL)""")
        conn.execute("BEGIN IMMEDIATE")
        yield conn


def verified_row(conn):
    """Only trust the version counter when both signed images agree with it."""
    row = conn.execute("SELECT version,controller,display FROM active WHERE id=1").fetchone()
    if row is None:
        return None
    try:
        key = serialization.load_pem_public_key(KEY.read_bytes())
        for role, package in zip(("controller", "display"), row[1:]):
            if not isinstance(package, bytes):
                raise ValueError("invalid blob")
            head, _, _ = unpack(role, package, key)
            if HEADER.unpack_from(head)[2] != row[0]:
                raise ValueError("version mismatch")
    except (InvalidSignature, ValueError, OSError) as exc:
        raise OSError("inconsistent stored release") from exc
    return row


def active_package(role):
    path = ROOT / DATABASE
    if path.exists():
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=rw", uri=True, timeout=2)) as conn:
            row = verified_row(conn)
            if row is not None:
                return row[{"controller": 1, "display": 2}[role]]
    with (ROOT / (role + ".ota")).open("rb") as f:
        return f.read(PREFIX + ROLES[role][2] + 1)


def authorized(headers, role):
    secret = os.getenv("API_TOKEN", "")
    if not secret or role not in ROLES:
        return False
    token = hmac.digest(secret.encode(), b"medflex-ota-read-v1/" + role.encode(), "sha256").hex()
    return hmac.compare_digest(headers.get("authorization", "").encode(), b"Bearer " + token.encode())


def metadata(role, version, image):
    code, chip, limit = ROLES[role]
    if not (0 < version < 2**31 and 65536 <= len(image) <= limit):
        raise ValueError("invalid version or size")
    marker = f"MedFlex-OTA-v1/{role}/{version}\0".encode()
    if image[0] != 0xE9 or int.from_bytes(image[12:14], "little") != chip or marker not in image:
        raise ValueError("wrong chip, build marker or image type")
    return HEADER.pack(b"MFO1", code, version, len(image), hashlib.sha256(image).digest())


def unpack(role, package, key):
    head, image = package[:PREFIX], package[PREFIX:]
    if len(head) != PREFIX:
        raise ValueError("short manifest")
    _, _, version, _, digest = HEADER.unpack_from(head)
    signed = metadata(role, version, image)
    n = head[HEADER.size]
    start = HEADER.size + 1
    if not 8 <= n <= 72 or any(head[start+n:]) or head[:HEADER.size] != signed:
        raise ValueError("invalid manifest")
    key.verify(head[start:start+n], signed, ec.ECDSA(hashes.SHA256()))
    return head, image, digest.hex()


@router.get("/{role}/{part}")
def download(role: str, part: str, request: Request):
    if not authorized(request.headers, role):
        raise HTTPException(401)
    if role not in ROLES:
        raise HTTPException(404)
    service = request.app.state.service
    if service.closing or admin.busy(service) or admin.pending_request():
        raise HTTPException(409)
    headers = {"Cache-Control": "private, no-store"}
    try:
        package = active_package(role)
    except FileNotFoundError:
        return Response(status_code=204, headers=headers)
    except (sqlite3.Error, OSError):
        raise HTTPException(503, "release unavailable") from None
    try:
        key = serialization.load_pem_public_key(KEY.read_bytes())
        manifest, image, digest = unpack(role, package, key)
    except (InvalidSignature, ValueError, OSError):
        raise HTTPException(503, "release unavailable") from None
    if part not in ("manifest", digest):
        raise HTTPException(404)
    return Response(manifest if part == "manifest" else image,
                    media_type="application/octet-stream", headers=headers)
