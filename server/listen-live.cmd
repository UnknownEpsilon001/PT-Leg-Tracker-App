@echo off
rem Double-click: hear the board live on this PC. Needs scripts\remote.env with the keys.
cd /d "%~dp0"
.venv\Scripts\python scripts\listen_live.py %*
pause
