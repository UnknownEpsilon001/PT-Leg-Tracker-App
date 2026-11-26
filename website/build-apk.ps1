# Builds the Med-Flex Android app and copies it to website/media/med-flex.apk.
#
#   .\website\build-apk.ps1
#
# This is a debug build: Android installs it after "allow from this source",
# but it is signed with the local debug key, not a release key.
$ErrorActionPreference = "Stop"
$app = Join-Path $PSScriptRoot "..\PT-Leg-Tracker"
$out = Join-Path $PSScriptRoot "media\med-flex.apk"

Push-Location $app
try {
    npm run build
    if ($LASTEXITCODE -ne 0) { throw "web build failed" }
    npx cap sync android
    if ($LASTEXITCODE -ne 0) { throw "cap sync failed" }
    Push-Location android
    try {
        .\gradlew.bat assembleDebug
        if ($LASTEXITCODE -ne 0) { throw "gradle build failed" }
    } finally { Pop-Location }
} finally { Pop-Location }

Copy-Item (Join-Path $app "android\app\build\outputs\apk\debug\app-debug.apk") $out -Force
$mb = [math]::Round((Get-Item $out).Length / 1MB, 1)
Write-Host "website\media\med-flex.apk ($mb MB)" -ForegroundColor Green
if ($mb -ge 25) { Write-Warning "Cloudflare Pages refuses files over 25 MB." }
