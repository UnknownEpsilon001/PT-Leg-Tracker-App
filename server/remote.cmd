@echo off
rem Double-click, or run:  remote.cmd status ^| logs ^| listen ^| recordings ^| update
rem Talks to the live server with the keys in scripts\remote.env.
cd /d "%~dp0"
if not "%~1"=="" goto run
echo   status      build, noise filter, open calls
echo   logs        newest server log lines
echo   listen      play the newest saved recording
echo   recordings  list saved recordings
echo   update      ask the server to update itself
set /p CMD=Command: 
powershell -NoProfile -ExecutionPolicy Bypass -File "scripts\remote.ps1" %CMD%
goto end
:run
powershell -NoProfile -ExecutionPolicy Bypass -File "scripts\remote.ps1" %*
:end
pause
