# [TH] สั่งอัปเดตเซิร์ฟเวอร์จากเครื่องไหนก็ได้ ถามกุญแจแอดมินครั้งแรกแล้วเก็บแบบเข้ารหัสไว้สำหรับผู้ใช้ Windows คนนี้
#      ส่งคำขอ รอจนเซิร์ฟเวอร์กลับมาพร้อมคอมมิตใหม่ แล้วบอกผล
#
# Updates the server from any PC. Asks for the admin key (ADMIN_TOKEN in the
# server's server/.env) the first time and keeps it encrypted for this Windows
# user, sends the update request, then waits for the server to come back and
# says which commit it runs.
#
#   .\tools\update-server-remote.ps1                  # newest main
#   .\tools\update-server-remote.ps1 -Target release  # newest version tag
#   .\tools\update-server-remote.ps1 -Server http://192.168.1.20:8000
#   .\tools\update-server-remote.ps1 -ForgetKey       # type the key again
param(
    [string]$Server = "https://med-flex-server-audio-room.tail325fc2.ts.net",
    [ValidateSet("main", "release")]
    [string]$Target = "main",
    [switch]$ForgetKey,
    [int]$WaitSeconds = 600
)
$ErrorActionPreference = "Stop"
$Server = $Server.TrimEnd("/")
$keyFile = Join-Path $env:USERPROFILE ".med-flex-release\admin-key.dpapi"

if ($ForgetKey) { Remove-Item -LiteralPath $keyFile -ErrorAction SilentlyContinue }
if (-not (Test-Path $keyFile)) {
    $secure = Read-Host "Admin key (ADMIN_TOKEN from the server's server\.env)" -AsSecureString
    New-Item -ItemType Directory -Force (Split-Path $keyFile) | Out-Null
    # DPAPI: only this Windows user on this PC can decrypt the file.
    ConvertFrom-SecureString $secure | Set-Content -LiteralPath $keyFile
}
$secure = Get-Content -LiteralPath $keyFile | ConvertTo-SecureString
$key = [Runtime.InteropServices.Marshal]::PtrToStringAuto(
    [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure))
$headers = @{ "X-Admin-Key" = $key }

function Get-Answer($err) {
    try {
        $stream = $err.Exception.Response.GetResponseStream()
        return (New-Object IO.StreamReader $stream).ReadToEnd()
    } catch { return $err.Exception.Message }
}

try {
    $before = Invoke-RestMethod "$Server/api/admin/version" -Headers $headers -TimeoutSec 90
} catch {
    $code = [int]$_.Exception.Response.StatusCode
    if ($code -eq 401) { Write-Host "Wrong admin key. Run again with -ForgetKey to type it again." -ForegroundColor Red; exit 1 }
    Write-Host "Server not reachable at $Server : $(Get-Answer $_)" -ForegroundColor Red
    exit 1
}
Write-Host "server runs $($before.running.commit) (release $($before.running.release)); newest release on GitHub: $($before.latestRelease)"

try {
    $body = @{ target = $Target } | ConvertTo-Json
    $req = Invoke-RestMethod "$Server/api/admin/update" -Method Post -Headers $headers `
        -ContentType "application/json" -Body $body -TimeoutSec 90
} catch {
    Write-Host "Update refused: $(Get-Answer $_)" -ForegroundColor Red
    exit 1
}
Write-Host "update to $($req.ref) requested; the server restarts when it is installed..." -ForegroundColor Cyan

# The server goes down while the updater runs pip and the tests, then comes back
# with a new start time: either the new commit, or the old one after a rollback.
$deadline = (Get-Date).AddSeconds($WaitSeconds)
while ((Get-Date) -lt $deadline) {
    Start-Sleep -Seconds 5
    try {
        $now = Invoke-RestMethod "$Server/api/version" -TimeoutSec 5
    } catch { Write-Host "." -NoNewline; continue }
    if ($now.started -ne $before.running.started) {
        Write-Host ""
        if ($now.commit -ne $before.running.commit) {
            Write-Host "updated: $($before.running.commit) -> $($now.commit) (release $($now.release))" -ForegroundColor Green
            exit 0
        }
        Write-Host "server restarted on the same commit $($now.commit): either it was already up to date," -ForegroundColor Yellow
        Write-Host "or the update failed and rolled back. The server PC's window shows which." -ForegroundColor Yellow
        exit 2
    }
}
Write-Host ""
Write-Host "no restart seen in $WaitSeconds s. Check the server PC's window." -ForegroundColor Red
exit 1
