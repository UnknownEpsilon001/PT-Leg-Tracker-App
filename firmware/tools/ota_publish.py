"""Verify two signed packages locally. Only --send contacts the production server."""
import argparse
import os
import sys
import time

import requests
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

import ota_release as local
from app import firmware_ota as ota
from app.ota_publish import PATH, check_credentials, intent, verify_pair

ORIGIN = "https://medflex.dpdns.org"


def credentials():
    config = local.FW.parent / "server/scripts/remote.env"
    values = {}
    if config.is_file():
        for line in config.read_text(encoding="utf-8-sig").splitlines():
            name, _, value = line.partition("=")
            values[name.strip()] = value.strip()
    def setting(name):
        return os.getenv(name) or values.get(name, "")
    if (setting("MEDFLEX_SERVER") or ORIGIN).rstrip("/") != ORIGIN:
        raise ValueError("unexpected server")
    token, admin = setting("MEDFLEX_API_TOKEN"), setting("MEDFLEX_ADMIN_KEY")
    if not token or not admin:
        raise ValueError("missing credentials")
    return token, admin


def prepare(version, sign_missing):
    if not 0 < version < 2**31:
        raise ValueError("invalid build")
    folder = local.FW / ".build" / "signed" / str(version)
    pair = []
    for role in ("controller", "display"):
        path = folder / (role + ".ota")
        if sign_missing and not path.exists():
            local.sign(role, version)
        with path.open("rb") as f:
            package = f.read(ota.PREFIX + ota.ROLES[role][2] + 1)
        if sign_missing:
            image = local.FW / ".build" / role / f"pt-leg-{role}.ino.bin"
            if image.read_bytes() != package[ota.PREFIX:]:
                raise ValueError("different build already signed for this version")
        pair.append(package)
    payload = b"".join(pair)
    _, receipt = verify_pair(payload, serialization.load_pem_public_key(ota.KEY.read_bytes()))
    if receipt["version"] != version:
        raise ValueError("version mismatch")
    return payload, receipt


def deliver(session, payload, receipt, token, admin, key, *, sleep=time.sleep):
    # A retry reuses exactly the original signed images. A different payload
    # with the same build number must never replace an accepted release.
    for attempt in range(5):
        stamp = int(time.time())
        signature = key.sign(intent(stamp, payload), ec.ECDSA(hashes.SHA256()))
        headers = {"Authorization": "Bearer " + token, "X-Admin-Key": admin,
                   "Content-Type": "application/octet-stream", "X-OTA-Time": str(stamp),
                   "X-OTA-Proof": signature.hex()}
        try:
            response = session.post(ORIGIN + PATH, data=payload, headers=headers,
                                    allow_redirects=False, timeout=(8, 100))
            if response.status_code == 200:
                if response.json() != receipt:
                    raise ValueError("receipt mismatch")
                return
            detail = response.json() if response.status_code == 409 else None
            busy = isinstance(detail, dict) and detail.get("detail") == "busy"
            if not busy and response.status_code not in (408, 429, 502, 503, 504, 530):
                raise RuntimeError(f"server rejected upload (HTTP {response.status_code})")
        except requests.exceptions.SSLError:
            raise
        except (requests.Timeout, requests.ConnectionError, requests.exceptions.ChunkedEncodingError):
            pass
        if attempt < 4:
            sleep(5 * 2**attempt)
    raise RuntimeError("delivery unconfirmed, retry the same signed pair")


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("version", type=int)
    parser.add_argument("--sign", action="store_true", help="sign missing packages from current builds")
    parser.add_argument("--send", action="store_true", help="publish both packages to production")
    args = parser.parse_args()
    payload, receipt = prepare(args.version, args.sign)
    print("Verified", receipt)
    if args.send:
        token, admin = credentials()
        packages, _ = verify_pair(payload, serialization.load_pem_public_key(ota.KEY.read_bytes()))
        check_credentials(packages, token)
        with requests.Session() as session:
            session.trust_env = False
            deliver(session, payload, receipt, token, admin, local.signing_key())
        print("Published", receipt)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, InvalidSignature, RuntimeError) as exc:
        # Never log request headers, response bodies or the signing environment.
        print(str(exc) if type(exc) is RuntimeError else
              f"Release stopped ({type(exc).__name__}). Check packages, keys and credentials.",
              file=sys.stderr)
        sys.exit(1)
