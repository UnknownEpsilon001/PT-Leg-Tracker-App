# Talks to the live server's admin API from any PC.
#   .\scripts\remote.ps1 status      build, open voice calls, update state
#   .\scripts\remote.ps1 logs 300    the newest 300 server log lines
#   .\scripts\remote.ps1 update      ask the server to update itself to main
#   .\scripts\remote.ps1 recordings  list the saved microphone recordings
# Keys come from environment variables, never from the command line or this file:
#   MEDFLEX_ADMIN_KEY  the server's ADMIN_TOKEN
#   MEDFLEX_API_TOKEN  the server's API_TOKEN (the Cloudflare tunnel needs it)
#   MEDFLEX_SERVER     optional, default https://medflex.dpdns.org
param([Parameter(Mandatory)][ValidateSet('status', 'logs', 'update', 'recordings')][string]$Command, [int]$Lines = 200)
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
    }
} catch {
    Write-Host "Failed: $($_.Exception.Message)"; exit 1
}
