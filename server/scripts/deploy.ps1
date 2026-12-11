# Sends main to GitHub, then tells the live server to update itself, and waits
# until it runs the new commit. Run it from the dev PC (this repo).
#   .\server\scripts\deploy.ps1            send, update, wait
#   .\server\scripts\deploy.ps1 -NoPush    only update the server
# Needs scripts\remote.env (the admin key and API token), same as remote.ps1.
# The server must have been started by update-server.cmd, or it refuses the update.
param([switch]$NoPush, [int]$WaitSec = 240)
$repo = Split-Path (Split-Path $PSScriptRoot -Parent) -Parent
Set-Location $repo

$dirty = @(git status --porcelain --untracked-files=no)
if ($dirty.Count -gt 0) {
    Write-Host "Uncommitted changes in tracked files. Commit them first, or the server will not get them:" -ForegroundColor Yellow
    $dirty | Select-Object -First 8
    exit 1
}
if (-not $NoPush) {
    Write-Host '== git push origin main' -ForegroundColor Cyan
    git push origin main
    if ($LASTEXITCODE -ne 0) { Write-Host 'The push failed, so nothing was updated.' -ForegroundColor Red; exit 1 }
}
git fetch -q origin
$want = (git rev-parse --short=7 origin/main).Trim()
Write-Host "GitHub main is at $want" -ForegroundColor Cyan

$remote = Join-Path $PSScriptRoot 'remote.ps1'
Write-Host '== asking the server to update' -ForegroundColor Cyan
$out = & $remote update 2>&1 | Out-String
Write-Host $out.Trim()
if ($LASTEXITCODE -ne 0 -or $out -match 'Failed') {
    Write-Host 'The server refused or could not be reached. If it says "not started by update-server.cmd" or 409, run update-server.cmd on the server PC yourself.' -ForegroundColor Yellow
    exit 1
}

Write-Host "== waiting for the server to run $want (up to $WaitSec s)" -ForegroundColor Cyan
$end = (Get-Date).AddSeconds($WaitSec)
while ((Get-Date) -lt $end) {
    Start-Sleep -Seconds 8
    $st = & $remote status 2>&1 | Out-String
    if ($st -match '"commit":\s*"([0-9a-f]+)"' -and $Matches[1] -eq $want) {
        Write-Host "Server is running $want." -ForegroundColor Green
        if ($st -match '"deepfilterLoaded":\s*(\w+)') { Write-Host "deepfilterLoaded: $($Matches[1])" }
        exit 0
    }
    Write-Host '.' -NoNewline
}
Write-Host "`nStill not on $want after $WaitSec s. Run  remote.cmd status  and  remote.cmd logs  to see why." -ForegroundColor Yellow
exit 1
