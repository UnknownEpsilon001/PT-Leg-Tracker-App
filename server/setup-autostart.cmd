@echo off
rem Double-click once: the server and the Cloudflare tunnel then start at every login.
rem Options: -TunnelName <name>, -Remove. See scripts\setup-autostart.ps1.
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "scripts\setup-autostart.ps1" %*
pause
