# Starts the server and the Cloudflare tunnel every time this Windows user logs in.
# Run once through setup-autostart.cmd. It puts one launcher in the user's Startup
# folder; that launcher opens start-server.cmd (the supervisor, which restarts a
# crashed server and applies updates) and a minimised tunnel window. No admin needed.
# For a PC nobody sits at, turn on Windows auto-login so the login happens by itself.
# [TH] เปิดเซิร์ฟเวอร์และทันเนล Cloudflare ทุกครั้งที่ผู้ใช้ Windows คนนี้ล็อกอิน รันครั้งเดียวผ่าน setup-autostart.cmd
#      สคริปต์จะวางตัวเปิดไว้ในโฟลเดอร์ Startup ไม่ต้องใช้สิทธิ์แอดมิน ถ้าไม่มีคนนั่งหน้าเครื่องให้เปิดล็อกอินอัตโนมัติของ Windows
#
#   .\setup-autostart.cmd                         # tunnel named med-flex
#   .\setup-autostart.cmd -TunnelName my-tunnel
#   .\setup-autostart.cmd -Remove                 # stop starting at login
#
# The tunnel is the one made with `cloudflared tunnel create`; it sends traffic to
# http://localhost:8000, the port start-server.cmd uses.
param(
    [string]$TunnelName = "med-flex",
    [switch]$Remove,
    [switch]$RunTunnel
)
$ErrorActionPreference = "Stop"
$serverDir = Split-Path $PSScriptRoot -Parent
$launcher = Join-Path ([Environment]::GetFolderPath("Startup")) "Med-Flex Server.cmd"

function Find-Cloudflared {
    $cmd = Get-Command cloudflared -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    foreach ($dir in @(${env:ProgramFiles(x86)}, $env:ProgramFiles)) {
        if (-not $dir) { continue }
        $exe = Join-Path $dir "cloudflared\cloudflared.exe"
        if (Test-Path $exe) { return $exe }
    }
    return $null
}

if ($RunTunnel) {
    # cloudflared reconnects by itself while it runs; this loop covers the process
    # exiting, e.g. when the network is not up yet right after login.
    # [TH] ถ้า cloudflared ปิดไป (เช่นเน็ตยังไม่พร้อมตอนเพิ่งล็อกอิน) ให้เปิดใหม่ทุก 10 วินาที
    $host.UI.RawUI.WindowTitle = "Med-Flex tunnel ($TunnelName) - close to stop"
    $cf = Find-Cloudflared
    if (-not $cf) { Write-Host "cloudflared not found. Install it, then log in again." -ForegroundColor Red; Read-Host "Enter to close"; exit 1 }
    while ($true) {
        & $cf tunnel run --url http://localhost:8000 $TunnelName
        Write-Host "$(Get-Date -Format T) tunnel stopped, restarting in 10 s" -ForegroundColor Yellow
        Start-Sleep -Seconds 10
    }
}

if ($Remove) {
    if (Test-Path -LiteralPath $launcher) { Remove-Item -LiteralPath $launcher }
    Write-Host "Removed. The server and tunnel no longer start at login." -ForegroundColor Green
    exit 0
}

# Checks first, so a launcher is never installed that would fail at every login.
# [TH] ตรวจก่อนติดตั้ง จะได้ไม่ติดตั้งตัวเปิดที่พังทุกครั้งที่ล็อกอิน
$cf = Find-Cloudflared
if (-not $cf) { Write-Host "cloudflared not found. Install it first: winget install --id Cloudflare.cloudflared" -ForegroundColor Red; exit 1 }
cmd /c "`"$cf`" tunnel info $TunnelName >nul 2>&1"
if ($LASTEXITCODE -ne 0) {
    Write-Host "No tunnel named '$TunnelName' for this Windows user. Tunnels here:" -ForegroundColor Red
    cmd /c "`"$cf`" tunnel list"
    Write-Host "Run again with -TunnelName <name>." -ForegroundColor Red
    exit 1
}
# Only checks that a value is there; never prints it.
# [TH] ตรวจแค่ว่ามีค่าอยู่ ไม่แสดงค่าออกมา
$envFile = Join-Path $serverDir ".env"
if (-not ((Test-Path $envFile) -and (Select-String -Path $envFile -Pattern '^API_TOKEN=\S' -Quiet))) {
    Write-Host "Warning: API_TOKEN is not set in server\.env, so the server refuses everything that comes through the tunnel." -ForegroundColor Yellow
}

$script = Join-Path $PSScriptRoot "setup-autostart.ps1"
$startServer = Join-Path $serverDir "start-server.cmd"
Set-Content -LiteralPath $launcher -Encoding ASCII -Value @(
    "@echo off"
    "rem Made by server\setup-autostart.cmd. Delete this file, or run it with -Remove, to stop autostart."
    "start `"Med-Flex tunnel`" /min powershell -NoProfile -ExecutionPolicy Bypass -File `"$script`" -RunTunnel -TunnelName $TunnelName"
    "start `"Med-Flex server`" `"$startServer`""
)
Write-Host "Done. At every login this starts:" -ForegroundColor Green
Write-Host "  - the server (start-server.cmd window; closing it stops the server)"
Write-Host "  - tunnel '$TunnelName' -> http://localhost:8000 (minimised window)"
Write-Host "Launcher: $launcher"
Write-Host "Close any server or tunnel you started by hand, then log off and on (or restart) to try it."
