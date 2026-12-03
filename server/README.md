# Med-Flex Auto Smart — Server

FastAPI + SQLite server for the Med-Flex Auto Smart project. Owns therapy-session
state and relays control between the Android app and the ESP32 device.
Contract spec: `../docs/superpowers/specs/2026-07-13-server-mediated-device-control-design.md`.

## Setup

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
```

## Run on the server PC

Double-click `start-server.cmd`. The first run sets up Python and the packages;
later runs only start the server. It prints two kinds of address:

- **LAN address** (`192.168.x.x` or `10.x.x.x`): put this in the device's server
  setting. The device must be on the same Wi-Fi as the server PC, because the
  ESP32 cannot join Tailscale.
- **Tailscale address** (`100.x.x.x`): put this in the phone app. It works from
  any network while the phone's Tailscale app is connected.

Do not port-forward 8000 on the router. The server has no login, so anyone who
reaches it can start the motor.

### Cloudflare tunnel token

Before you expose the server through a Cloudflare tunnel, set `API_TOKEN` in
`.env` to a long random string:

```powershell
.venv\Scripts\python -c "import secrets; print(secrets.token_urlsafe(32))"
```

The server also serves the public page in `../website/` at `/`, with no token.
Every `/api` request that arrives through the tunnel (cloudflared marks them with
`CF-Connecting-IP`) must carry that token, as `Authorization: Bearer <token>`
or as `?token=<token>` for the voice WebSocket. Otherwise it gets 401. With no
`API_TOKEN` set, the server refuses all tunnel traffic. LAN requests need no
token, so the ESP32 on the same Wi-Fi works unchanged. In the phone app, paste
the token into **ตั้งค่า → โทเคนเซิร์ฟเวอร์**.

### Voice assistant key

The voice assistant needs a Gemini API key on the server PC. Copy `.env.example`
to `.env` and put the key after `GEMINI_API_KEY=`. Git ignores `.env`, so each PC
needs its own copy. Without a key the server still runs, and voice clients get
`ai_unavailable`. Optional: `GEMINI_LIVE_MODEL` (default `gemini-3.8-live`) and
`GEMINI_VOICE`.

### Start at login

Double-click `setup-autostart.cmd` once. It puts a launcher in the Windows Startup
folder that opens `start-server.cmd` and runs the Cloudflare tunnel (made with
`cloudflared tunnel create`, default name `med-flex`) to `http://localhost:8000`.
No admin rights needed. For a PC nobody logs in to, turn on Windows auto-login.

```powershell
.\setup-autostart.cmd -TunnelName my-tunnel   # another tunnel name
.\setup-autostart.cmd -Remove                 # stop starting at login
```

## Update the server PC

During a remote or hourly update, `scripts/maintenance.py` holds the port: the
website shows an "updating" page and `/api` answers 503 with `Retry-After`,
instead of Cloudflare's 502.

Close the running server, then double-click `update-server.cmd`. It:

1. Refuses to overwrite tracked local changes.
2. Fast-forwards `main` from GitHub.
3. Backs up `ptlt.sqlite3` under `server/backups/`.
4. Creates the Python environment when missing and installs the locked requirements.
5. Runs the complete server test suite.
6. Starts the server after every check passes.

Command-line options:

```powershell
.\update-server.cmd -Port 9000
.\update-server.cmd -SkipPull -SkipStart  # setup/test only
```

## Run

One-shot dev launcher (server in a new window + interactive mock ESP32 in this
one; quitting the mock or Ctrl+C stops both). Prints the LAN URL to put in the
phone's server setting:

```powershell
.\scripts\dev.ps1           # server + mock
.\scripts\dev.ps1 -NoMock   # server only (real device instead)
.\scripts\dev.ps1 -Port 9000
```

Manual equivalent:

```powershell
.venv\Scripts\python -m uvicorn app.main:app --host 0.0.0.0 --port 8000
```

`--host 0.0.0.0` exposes the server on the LAN so phone + device can reach it.
The launcher checks the local server at `127.0.0.1` every 10 seconds. In
server-only mode it restarts Uvicorn after three failed checks or an unexpected
process exit, and writes a visible `server alive` line once per minute. Five
rapid startup failures stop the loop so a broken configuration cannot restart
forever; the last log path is printed on screen.
DB file: `ptlt.sqlite3` in the working directory (override with env var `PTLT_DB`).

## Test

```powershell
.venv\Scripts\python -m pytest
```

## Mock device (no hardware)

In a second terminal (Node >= 18):

```powershell
node scripts/mock-esp32.mjs http://localhost:8000
```

Press `b` to simulate the physical start/stop button, `q` to quit.

## Interactive control test (real device)

Start the server, then double-click `device-control.cmd`. The menu can queue
start/stop commands, inspect live state, change the target/timings, and watch the
device-reported time and repetitions.

Defaults: server `http://localhost:8000`, device code `default`. To use another
server or device from PowerShell:

```powershell
.\device-control.cmd -ServerUrl http://192.168.1.20:8000 -DeviceId KNEE-01
```

## API

- ESP32: `GET /api/device/command`, `POST /api/device/event`, `POST /api/device/heartbeat`, `POST /api/device/session` (a finished session from the device's SD card, sent after the fact; merged by `uid`, safe to repeat)
- App: `POST /api/sessions/start|stop`, `GET /api/sessions/current`,
  `POST /api/sessions/{id}/claim`, `GET /api/sessions?patientCode=X`
- Voice (device or app): WebSocket `/api/voice?deviceId=X`. Message format at the top of `app/voice.py`.
