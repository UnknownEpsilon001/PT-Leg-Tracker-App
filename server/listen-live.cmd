@echo off
rem Double-click: always-on live listen with level meters on this PC. Needs scripts\remote.env with the keys.
cd /d "%~dp0"
.venv\Scripts\python scripts\listen_live.py %*
pause
