# Over-the-air updates: design

Date: 2026-11-27. Branch `feature/ota-update`, cut from `feature/voice-assistant` at `7442917`.
Boards: CYD display, controller (classic ESP32 today, ESP32-S3 N16R8 next), server, app.

## Goal

A new version reaches every part of the system without a USB cable or a remote
desktop session. You tag a release on GitHub, and then:

- the machine offers **[ Update Firmware ]** in the CYD settings and installs it over Wi-Fi;
- the server updates itself when asked, or on its own when a release appears;
- the app offers the new APK.

## Decisions (user, 2026-11-13)

| Question | Decision |
|---|---|
| Who builds releases | GitHub Actions, on a version tag (`v1.2.3`). Nothing builds on push to main. |
| Firmware trigger | A button in the CYD settings, idle only. No automatic firmware install. |
| Board order | One version number for both boards. The CYD updates first, then the controller. |
| CYD download path | The CYD downloads its own image in a lean update mode, not through the UART link. |
| Server protection | A secret admin key the server PC keeps out of git. |
| Server triggers | A script on any PC, a button in the app settings, and an hourly check that updates when idle. |
| App | The app checks for a newer release and offers the APK. Android still asks the user to install. |

The repository is public, so release assets download without a token. The live
server runs from a git checkout of `main` on a Windows PC, reached over Tailscale
(see `server/scripts/update-server.ps1`).

## Facts checked on 2026-11-27

**Partition tables** (core 3.3.11):

| Scheme | App slots | NVS |
|---|---|---|
| `huge_app` (CYD and classic controller today) | one 3 MB slot, no OTA | 0x9000, 0x5000 |
| `min_spiffs` (CYD target) | two 1.875 MB slots | 0x9000, 0x5000 |
| `esp_sr_16` (S3 controller) | two 3 MB slots | 0x9000, 0x5000 |

The CYD image is about 1.53 MB, so it fits a `min_spiffs` slot with about 340 KB
to spare. NVS stays at the same offset in all three, so settings survive the
switch. Moving the CYD to `min_spiffs` is its last USB flash. The S3 controller
gets two slots from `esp_sr_16` from its first flash.

**Bootloader rollback.** Whether the prebuilt bootloader has
`CONFIG_BOOTLOADER_APP_ROLLBACK_ENABLE` is not yet confirmed; the core's
`sdkconfig` was not found where expected. Until that is settled, rollback is
built into the app instead:

1. Before rebooting into a new image, record "trial boot" and the old slot in NVS.
2. If the new image reboots three times without reaching "healthy", which means the
   UI is up on the CYD and the main loop has run for 30 s on the controller, it
   switches the boot slot back to the old image.

**Existing server auth.** `server/app/auth.py` already checks `API_TOKEN` from the
gitignored `server/.env` for traffic through the Cloudflare tunnel. The admin key
follows the same pattern (`ADMIN_TOKEN` in `server/.env`, constant-time compare).
The difference: the admin key is required on every path, LAN included, because
updating the server runs code.

## Release (phase 1)

- One version number, from the tag, goes into `FW_VERSION` on both boards, the
  app's `versionName`, and the server's reported version.
- A GitHub Actions workflow on tags `v*` installs arduino-cli, the pinned core
  and the pinned libraries listed in `firmware/README.md`. It copies
  `TFT_eSPI_User_Setup.h` and `lv_conf.h` exactly as a local build does. Without
  them the build still compiles but drops `USE_HSPI_PORT`, and the screen or the SD card
  breaks.
- The workflow then builds the display sketch and the APK, compile-checks the
  controller, and attaches the files to the release with `manifest.json`. The manifest lists, for each image, its chip
  model (`esp32` or `esp32s3`), its role (`display` or `controller`), its size and
  its SHA-256, and carries a signature.
- **Signing.** An ECDSA P-256 private key lives in GitHub Secrets; the public key is
  compiled into the firmware. A board installs only images whose manifest entry is
  signed, matches its own chip and role, and whose bytes hash to the listed
  SHA-256. A stolen GitHub login therefore cannot push firmware that moves a
  patient's leg. If the key is lost, USB flashing still works.
- **Check once by hand.** Flash a CI-built CYD image over USB and compare its boot
  log with a local build before trusting CI images.

## Server (phase 2, done)

- `POST /api/admin/update` needs `X-Admin-Key` = `ADMIN_TOKEN` from `server/.env`,
  on every path, LAN included. Its body is `{"target": "main"}` (the default) or
  `{"target": "release"}` (the newest `v*.*.*` tag). It refuses with 409 while a
  start is on its way or an online device has a session open, and with 503 when no
  supervisor would run the update.
- The server never updates itself. `dev.ps1` restarts a stopped server within
  seconds, so a server that shut itself down would never free the port. Instead
  the server writes `server/update-request.json`, and the `dev.ps1` supervisor
  that `update-server.cmd` leaves running stops it, runs
  `update-server.ps1 -Ref <ref> -SkipStart` and starts it again.
- `update-server.ps1` records `HEAD` before it fetches. If pip or pytest fails
  after that, it resets to the recorded commit and reinstalls its packages, so the
  old server starts again.
- `GET /api/admin/version` reports the running build, the newest release tag, and
  whether `HEAD` already contains it.
- Hourly, under the supervisor: if a release tag exists that `HEAD` lacks and
  nothing is busy, the server requests it. `PTLT_AUTO_UPDATE=0` turns this off.
- `tools/update-server-remote.cmd` asks for the key once, keeps it DPAPI-encrypted
  in `%USERPROFILE%\.med-flex-release`, posts the update and waits for the restart.
- Tested end to end on 2026-11-27 in a throwaway clone: an update to a tag
  succeeded, and a commit with a failing test rolled back to the old server.
- **First deploy:** the server PC runs the old `dev.ps1`, which has no update hook.
  Run `update-server.cmd` there once by hand after this reaches main. Add
  `ADMIN_TOKEN` to `server/.env` first.

## App (phase 3)

- Settings gets an admin key field, **[ Update server ]**, and the server's
  current and latest version.
- On start, the app compares its own version with the latest release and offers
  the APK. **Open question:** signing, see below.

## CYD (phase 4)

- Last USB flash: switch to `min_spiffs`. The USB uploader must keep writing
  `boot_app0` at 0xe000. Otherwise, after one OTA, a USB flash to slot 0 is
  silently ignored.
- The controller (or the CYD itself in update mode) checks the manifest. Settings
  shows **[ Update Firmware vX.Y.Z ]** when a newer signed version exists.
- Tapping it reboots into update mode. Update mode skips `audioBegin()` and the
  full LVGL UI: TLS needs the heap they would take. The SD → audio → LVGL boot
  order is load-bearing. Update mode then joins Wi-Fi with the card's settings,
  downloads, verifies, writes the other slot and reboots. Release assets redirect
  from github.com to another host, so HTTPClient has to follow redirects with a CA
  that covers both hosts; confirm the hosts with `curl -I` first.

## Controller (phase 5, last)

- Waits for the S3 board. The classic board has defective IRAM. Same flow as the
  CYD, run after the CYD has updated: sessions are blocked while it installs, and
  the CYD shows progress.

## Answers (user, 2026-11-27)

1. **APK signing: release keystore.** The app on phones today is signed with this
   PC's debug key, so a CI-built APK cannot install over it. Each phone needs one
   uninstall and reinstall, which clears the app's local data. After that, every
   release installs over the last one.
2. **Controller: ESP32-S3 only, from now on.** The classic ESP32 controller is
   dropped for good. CI compiles the controller for the S3 (`esp_sr_16`) as a check,
   but releases carry no controller image yet: `config.h` still has the classic pin
   map, and GPIO 22 to 25 don't exist on the S3. GPIO 26/27 are flash pins and
   33 to 37 are octal PSRAM. The S3 pin map is a hardware decision for phase 5.

## How to cut a release (phase 1)

One-time setup, on a PC with `gh` signed in:

```powershell
.\tools\release\setup-release-keys.ps1
```

It makes the keystore and the signing key in `%USERPROFILE%\.med-flex-release`,
uploads four Actions secrets and writes `firmware/ota-signing-public.pem`. Commit
the public key, and back up the key folder offline.

To test without a release, run the `release` workflow by hand from the Actions
tab. To release, push a tag:

```powershell
git tag v1.0.0
git push origin v1.0.0
```

The release then has `med-flex-display.bin`, `med-flex.apk`, `manifest.json` and
`manifest.sig`. The asset names stay the same in every release, so
`https://github.com/UnknownEpsilon001/PT-Leg-Tracker-App/releases/latest/download/manifest.json`
always points at the newest manifest.

## Merge risk

`net.cpp`, `flash.ps1`, `db.py` and `service.py` have uncommitted voice-assistant
edits in the main checkout. This branch will touch some of them. Expect conflicts
when the two meet.
