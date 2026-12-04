"""Release manifest for over-the-air updates.

The release workflow runs this after the builds. It writes manifest.json beside
the release files: the version, and for each image its role, chip, size and
SHA-256. The workflow then signs manifest.json, and a board trusts an image only
when the signature checks out and the bytes hash to the listed value.

    python make-manifest.py version-code 1.3.0       -> 10300 (Android versionCode)
    python make-manifest.py build 1.3.0 abc1234 out/ -> out/manifest.json
    python make-manifest.py test                     -> self-check

[TH] สร้าง manifest.json สำหรับอัปเดตผ่าน Wi-Fi ระบุเวอร์ชัน และของแต่ละไฟล์: หน้าที่ ชิป ขนาด และ SHA-256
     เวิร์กโฟลว์จะเซ็นไฟล์นี้ บอร์ดเชื่อไฟล์เฟิร์มแวร์ก็ต่อเมื่อลายเซ็นถูกและแฮชตรงกับที่ระบุ
"""

import hashlib
import json
import re
import sys
import tempfile
from pathlib import Path

# Asset names stay the same every release, so .../releases/latest/download/<name>
# always points at the newest one.
# [TH] ชื่อไฟล์คงที่ทุกรีลีส ลิงก์ latest/download จึงชี้ไฟล์ล่าสุดเสมอ
IMAGES = {
    "med-flex-display.bin": {"role": "display", "chip": "esp32"},
    "med-flex-controller.bin": {"role": "controller", "chip": "esp32s3"},
}
APK = "med-flex.apk"

SEMVER = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")


def version_code(version: str) -> int:
    m = SEMVER.match(version)
    if not m:
        raise ValueError(f"version must look like 1.2.3, got {version!r}")
    major, minor, patch = (int(x) for x in m.groups())
    if minor > 99 or patch > 99:
        raise ValueError("minor and patch must stay below 100 to fit the version code")
    return major * 10000 + minor * 100 + patch


def describe(path: Path) -> dict:
    data = path.read_bytes()
    return {"file": path.name, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}


def build(version: str, commit: str, folder: Path) -> dict:
    manifest = {
        "schema": 1,
        "version": version,
        "version_code": version_code(version),
        "commit": commit,
        "images": [],
    }
    for name, meta in IMAGES.items():
        path = folder / name
        if not path.is_file():
            raise FileNotFoundError(f"missing release image {path}")
        manifest["images"].append({**meta, **describe(path)})
    apk = folder / APK
    if not apk.is_file():
        raise FileNotFoundError(f"missing {apk}")
    manifest["apk"] = describe(apk)
    # Compact and key-sorted: the signature covers these exact bytes.
    text = json.dumps(manifest, sort_keys=True, separators=(",", ":"))
    (folder / "manifest.json").write_text(text, encoding="ascii", newline="")
    return manifest


def self_test() -> None:
    assert version_code("1.3.0") == 10300
    assert version_code("0.1.9") == 109
    for bad in ("v1.3.0", "1.3", "1.100.0", "1.3.0-rc1"):
        try:
            version_code(bad)
        except ValueError:
            continue
        raise AssertionError(f"accepted {bad}")
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp)
        (d / "med-flex-display.bin").write_bytes(b"\xe9display")
        (d / "med-flex-controller.bin").write_bytes(b"\xe9controller")
        (d / APK).write_bytes(b"PK apk")
        m = build("1.3.0", "abc1234", d)
        assert m["images"][1]["role"] == "controller" and m["images"][1]["chip"] == "esp32s3"
        assert m["images"][0]["role"] == "display" and m["images"][0]["chip"] == "esp32"
        assert m["images"][0]["sha256"] == hashlib.sha256(b"\xe9display").hexdigest()
        assert m["images"][0]["size"] == 8
        assert json.loads((d / "manifest.json").read_text()) == m
        (d / APK).unlink()
        try:
            build("1.3.0", "abc1234", d)
        except FileNotFoundError:
            pass
        else:
            raise AssertionError("built without the APK")
    print("make-manifest self-test ok")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "version-code" and len(sys.argv) == 3:
        print(version_code(sys.argv[2]))
    elif cmd == "build" and len(sys.argv) == 5:
        print(json.dumps(build(sys.argv[2], sys.argv[3], Path(sys.argv[4])), indent=2))
    elif cmd == "test":
        self_test()
    else:
        sys.exit(__doc__)
