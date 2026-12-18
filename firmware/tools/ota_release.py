"""Offline release workstation. No network, publication or device access."""
import argparse
import base64
import hmac
import re
import os
from pathlib import Path
import subprocess
import sys

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

FW = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(FW.parent / "server"))
from app.firmware_ota import KEY, PREFIX, ROLES, metadata, unpack

PRIVATE = FW / ".signing" / "ota.dpapi"


def protect(data, operation):
    if os.name != "nt":
        raise RuntimeError("Use the Windows release workstation")
    # Pass key material via pipes only. DPAPI binds the file to this user.
    command = ("Add-Type -AssemblyName System.Security; $ErrorActionPreference='Stop'; "
               "$b=[Convert]::FromBase64String([Console]::ReadLine()); "
               f"[Convert]::ToBase64String([Security.Cryptography.ProtectedData]::{operation}"
               "($b,$null,[Security.Cryptography.DataProtectionScope]::CurrentUser))")
    out = subprocess.check_output(["powershell.exe", "-NoProfile", "-NonInteractive",
                                   "-Command", command], input=base64.b64encode(data)+b"\n")
    return base64.b64decode(out.strip(), validate=True)


def init():
    include = FW / "pt-leg-controller" / "ota_key.h"
    if PRIVATE.exists() or KEY.exists() or include.exists():
        raise RuntimeError("Existing signing identity. Refusing replacement.")
    key = ec.generate_private_key(ec.SECP256R1())
    secret = key.private_bytes(serialization.Encoding.DER, serialization.PrivateFormat.PKCS8,
                               serialization.NoEncryption())
    blob = protect(secret, "Protect")
    if protect(blob, "Unprotect") != secret:
        raise RuntimeError("DPAPI failed")
    PRIVATE.parent.mkdir(exist_ok=True)
    with PRIVATE.open("xb") as f:
        f.write(blob)
    public = key.public_key().public_bytes(serialization.Encoding.PEM,
                                           serialization.PublicFormat.SubjectPublicKeyInfo)
    KEY.write_bytes(public)
    include.write_bytes(b'#pragma once\nstatic const char OTA_KEY[] = R"KEY(' + public + b')KEY";\n')


def sign(role, version):
    image = (FW / ".build" / role / f"pt-leg-{role}.ino.bin").read_bytes()
    head = metadata(role, version, image)
    config = (FW / "pt-leg-controller" / "secrets.h").read_bytes()
    token = re.search(rb'(?m)^\s*#define\s+SERVER_TOKEN\s+"([^"]+)"', config)
    if not token:
        raise ValueError("missing server credential")
    access = hmac.digest(token[1], f"medflex-ota-read-v1/{role}".encode(), "sha256").hex()
    if role == "display" and token[1] in image:
        raise ValueError("display contains controller credential")
    if access.encode() not in image or KEY.read_text(encoding="ascii").strip().encode() not in image:
        raise ValueError("stale signing identity or OTA credential, rebuild with flash.ps1")
    key = serialization.load_der_private_key(protect(PRIVATE.read_bytes(), "Unprotect"), None)
    signature = key.sign(head, ec.ECDSA(hashes.SHA256()))
    package = (head + bytes([len(signature)]) + signature).ljust(PREFIX, b"\0") + image
    _, _, digest = unpack(role, package, serialization.load_pem_public_key(KEY.read_bytes()))
    dest = FW / ".build" / "signed" / str(version)
    dest.mkdir(parents=True, exist_ok=True)
    with (dest / (role + ".ota")).open("xb") as f:
        f.write(package)
    print(role, version, digest)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["init", *ROLES])
    parser.add_argument("version", nargs="?", type=int)
    args = parser.parse_args()
    if args.action == "init":
        init()
    elif args.version:
        sign(args.action, args.version)
    else:
        parser.error("a positive version is required")
