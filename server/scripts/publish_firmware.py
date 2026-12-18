"""Install an already signed release in the local server directory atomically."""
import argparse
from pathlib import Path
import os
import sys
import tempfile

from cryptography.hazmat.primitives.serialization import load_pem_public_key

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.firmware_ota import HEADER, KEY, PREFIX, ROLES, ROOT, unpack, writer


def publish(role, source, *, root=ROOT, keyfile=KEY, verify_only=False):
    key = load_pem_public_key(keyfile.read_bytes())
    with source.open("rb") as f:
        payload = f.read(PREFIX + ROLES[role][2] + 1)
    header, _, digest = unpack(role, payload, key)
    version = HEADER.unpack_from(header)[2]
    if verify_only:
        return version, digest
    with writer(root) as conn:
        if conn.execute("SELECT 1 FROM active").fetchone():
            raise ValueError("paired publishing is active, use ota_publish.py")
        _legacy_write(root, role, version, payload, key)
    return version, digest


def _legacy_write(root, role, version, payload, key):
    dest = root / (role + ".ota")
    temp = None
    try:
        if dest.exists():
            old, _, _ = unpack(role, dest.read_bytes(), key)
            if version <= HEADER.unpack_from(old)[2]:
                raise ValueError("use a higher release number")
        with tempfile.NamedTemporaryFile(dir=root, delete=False) as out:
            temp = Path(out.name)
            if out.write(payload) != len(payload):
                raise OSError("short release write")
            out.flush()
            os.fsync(out.fileno())
        if temp.read_bytes() != payload:
            raise OSError("release readback mismatch")
        os.replace(temp, dest)
        if os.name == "posix":
            directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("role", choices=ROLES)
    parser.add_argument("package", type=Path)
    parser.add_argument("--verify-only", action="store_true")
    args = parser.parse_args()
    print(args.role, *publish(args.role, args.package, verify_only=args.verify_only))
