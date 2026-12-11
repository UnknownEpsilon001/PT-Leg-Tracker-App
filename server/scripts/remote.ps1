# Talks to the live server's admin API from any PC.
#   .\scripts\remote.ps1 status      build, open voice calls, update state
#   .\scripts\remote.ps1 logs 300    the newest 300 server log lines
#   .\scripts\remote.ps1 update      ask the server to update itself to main
#   .\scripts\remote.ps1 recordings  list the saved microphone recordings
#   .\scripts\remote.ps1 listen       download the newest recording and play it on THIS PC
#   .\scripts\remote.ps1 listen -Pick 2   the second newest, and so on
# Keys come from environment variables or scripts\remote.env (copy remote.env.example),
# never from the command line or this file:
#   MEDFLEX_ADMIN_KEY  the server's ADMIN_TOKEN
#   MEDFLEX_API_TOKEN  the server's API_TOKEN (the Cloudflare tunnel needs it)
#   MEDFLEX_SERVER     optional, default https://medflex.dpdns.org
param([Parameter(Mandatory)][ValidateSet('status', 'logs', 'update', 'recordings', 'listen')][string]$Command, [int]$Lines = 200, [int]$Pick = 1)
# Optional scripts\remote.env (see remote.env.example) fills in any variable not already set.
$envFile = Join-Path $PSScriptRoot 'remote.env'
if (Test-Path $envFile) {
    foreach ($line in Get-Content $envFile) {
        if ($line -match '^\s*(MEDFLEX_[A-Z_]+)\s*=\s*(.+?)\s*$' -and -not (Get-Item "env:$($Matches[1])" -ErrorAction SilentlyContinue)) {
            Set-Item "env:$($Matches[1])" $Matches[2]
        }
    }
}
$base = if ($env:MEDFLEX_SERVER) { $env:MEDFLEX_SERVER.TrimEnd('/') } else { 'https://medflex.dpdns.org' }
if (-not $env:MEDFLEX_ADMIN_KEY) { Write-Host 'Set MEDFLEX_ADMIN_KEY (and MEDFLEX_API_TOKEN for the tunnel) first.'; exit 1 }
$h = @{ 'X-Admin-Key' = $env:MEDFLEX_ADMIN_KEY }
if ($env:MEDFLEX_API_TOKEN) { $h['Authorization'] = "Bearer $env:MEDFLEX_API_TOKEN" }
try {
    switch ($Command) {
        'status'     { Invoke-RestMethod "$base/api/admin/status" -Headers $h | ConvertTo-Json -Depth 6 }
        'logs'       { (Invoke-RestMethod "$base/api/admin/logs?lines=$Lines" -Headers $h).lines }
        'update'     { Invoke-RestMethod "$base/api/admin/update" -Method Post -Headers $h -ContentType 'application/json' -Body '{"target":"main"}' | ConvertTo-Json -Depth 6 }
        'recordings' { (Invoke-RestMethod "$base/api/admin/recordings" -Headers $h).files | Format-Table -AutoSize }
        'listen' {
            $files = (Invoke-RestMethod "$base/api/admin/recordings" -Headers $h).files
            if (-not $files) { Write-Host 'No recordings. Set VOICE_RECORD=1 on the server, restart it, and talk to the board.'; exit 0 }
            $f = $files[$Pick - 1]
            if (-not $f) { Write-Host "Only $($files.Count) recordings."; exit 1 }
            $dir = Join-Path $env:TEMP 'medflex-recordings'
            New-Item -ItemType Directory -Force $dir | Out-Null
            $path = Join-Path $dir $f.name
            Invoke-WebRequest "$base/api/admin/recordings/$($f.name)" -Headers $h -OutFile $path
            Write-Host "Playing $($f.name) ($path)"
            (New-Object System.Media.SoundPlayer $path).PlaySync()
        }
    }
} catch {
    Write-Host "Failed: $($_.Exception.Message)"; exit 1
}
