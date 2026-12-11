@echo off
rem Double-click: lists the newest microphone recordings. Type a number to play it.
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "scripts\listen.ps1"
set /p N=Number to play (Enter to quit): 
if not "%N%"=="" powershell -NoProfile -ExecutionPolicy Bypass -File "scripts\listen.ps1" -Play %N%
pause
