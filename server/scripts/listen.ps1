# Lists the newest microphone recordings the server saved (VOICE_RECORD=1) and plays one.
#   .\scripts\listen.ps1              list the newest 10
#   .\scripts\listen.ps1 -Play 1      play number 1 from that list
#   .\scripts\listen.ps1 -Open        open the folder
# "_in" is the board's audio as received, "_sent" is what went to Gemini after the filter.
# Run it on the PC that runs the server: the files live in server\recordings.
param([int]$Play = 0, [switch]$Open, [int]$Count = 10)
$dir = Join-Path (Split-Path $PSScriptRoot -Parent) 'recordings'
if (-not (Test-Path $dir)) { Write-Host "No recordings yet. Set VOICE_RECORD=1 for the server, restart it, and talk to the board."; exit 0 }
if ($Open) { Invoke-Item $dir; exit 0 }
$files = Get-ChildItem $dir -Filter *.wav | Sort-Object LastWriteTime -Descending | Select-Object -First $Count
if ($Play -gt 0) {
    $f = $files[$Play - 1]
    if (-not $f) { Write-Host "No recording number $Play."; exit 1 }
    Write-Host "Playing $($f.Name)"
    (New-Object System.Media.SoundPlayer $f.FullName).PlaySync()
    exit 0
}
$i = 1
foreach ($f in $files) {
    $sec = [math]::Round(($f.Length - 44) / 32000, 1)   # 16 kHz, 16-bit, mono
    '{0,2}  {1}  {2,5} s  {3}' -f $i, $f.LastWriteTime.ToString('MM-dd HH:mm:ss'), $sec, $f.Name
    $i++
}
