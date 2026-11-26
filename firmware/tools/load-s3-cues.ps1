# [TH] เขียนไฟล์เสียงแจ้ง (.wav) ลงแฟลชของบอร์ด ESP32-S3 เป็นภาพ LittleFS
#      ใช้กับ firmware/s3-audio-bringup ที่แฟลชด้วยตารางพาร์ทิชัน esp_sr_16
# Writes the cue .wav files into the ESP32-S3's flash as a LittleFS image, at the
# data partition in the esp_sr_16 partition scheme. Flash the sketch
# first; this only touches the data partition, so the sketch stays.
#
#   .\firmware\tools\load-s3-cues.ps1                   # cues from firmware/sd/sounds
#   .\firmware\tools\load-s3-cues.ps1 -Port COM7
#   .\firmware\tools\load-s3-cues.ps1 -ImageOnly        # build the image, flash nothing
param(
    [string]$Port,
    [string]$CueDir = (Join-Path $PSScriptRoot "..\sd\sounds"),
    [switch]$ImageOnly
)
$ErrorActionPreference = "Stop"

# Must match the "spiffs" row of the core's esp_sr_16.csv partition table.
# [TH] ต้องตรงกับแถว spiffs ในตารางพาร์ทิชัน esp_sr_16.csv ของคอร์
$Offset = 0x610000
$Size = 0x600000

$tools = Join-Path $env:LOCALAPPDATA "Arduino15\packages\esp32\tools"
function Find-Tool([string]$name, [string]$exe) {
    $dir = Get-ChildItem (Join-Path $tools $name) -Directory -ErrorAction SilentlyContinue |
        Sort-Object Name | Select-Object -Last 1
    if (-not $dir) { throw "$name not found under $tools. Install the esp32 core in arduino-cli." }
    $path = Join-Path $dir.FullName $exe
    if (-not (Test-Path $path)) { throw "$exe not found in $($dir.FullName)" }
    return $path
}

$wavs = @(Get-ChildItem $CueDir -Filter *.wav)
if ($wavs.Count -eq 0) { throw "No .wav files in $CueDir" }
Write-Host "cues: $($wavs.Name -join ', ')"

$image = Join-Path $env:TEMP "s3-cues-littlefs.bin"
$mklittlefs = Find-Tool "mklittlefs" "mklittlefs.exe"
& $mklittlefs -c (Resolve-Path $CueDir) -b 4096 -p 256 -s $Size $image
if ($LASTEXITCODE -ne 0) { throw "mklittlefs failed" }
Write-Host "image: $image"
if ($ImageOnly) { return }

if (-not $Port) {
    . (Join-Path $PSScriptRoot "esp-port.ps1")
    $Port = Resolve-EspPort
}
$esptool = Join-Path (Join-Path $tools "esptool_py\4.5.1") "esptool.exe"
if (-not (Test-Path $esptool)) { $esptool = Find-Tool "esptool_py" "esptool.exe" }
Write-Host "writing cues to $Port at 0x$('{0:X}' -f $Offset)"
& $esptool --chip esp32s3 --port $Port --baud 921600 write_flash ("0x{0:X}" -f $Offset) $image
if ($LASTEXITCODE -ne 0) { throw "esptool failed. Hold BOOT while plugging in if the port will not connect." }
Write-Host "done. In the serial monitor press c to list the cues." -ForegroundColor Green
