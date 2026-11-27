@echo off
rem Double-click to update the server from any PC. Asks for the admin key once.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0update-server-remote.ps1" %*
pause
