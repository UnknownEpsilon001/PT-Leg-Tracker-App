@echo off
rem Double-click: send main to GitHub, then update the live server and wait for it.
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "server\scripts\deploy.ps1" %*
pause
