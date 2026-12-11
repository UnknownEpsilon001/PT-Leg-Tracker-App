@echo off
rem Double-click on the SERVER PC: installs DeepFilterNet into server\.venv. Close the server first.
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "scripts\install-deepfilter.ps1"
pause
