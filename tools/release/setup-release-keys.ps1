# [TH] สร้างกุญแจสำหรับรีลีสครั้งเดียว: keystore ของแอป Android และกุญแจ ECDSA ที่เซ็น manifest ของเฟิร์มแวร์
#      เก็บไว้นอก repo แล้วอัปโหลดขึ้น GitHub Secrets ไม่พิมพ์ค่าลับออกหน้าจอ
#
# One-time setup for signed releases. Makes the Android release keystore and the
# ECDSA P-256 key that signs the firmware manifest, keeps both OUTSIDE the repo,
# uploads them to this repository's GitHub Actions secrets with gh, and writes the
# public key to firmware/ota-signing-public.pem, which is committed.
#
#   .\tools\release\setup-release-keys.ps1             # make keys + upload secrets
#   .\tools\release\setup-release-keys.ps1 -NoUpload   # make keys only
#   .\tools\release\setup-release-keys.ps1 -UploadOnly # re-upload existing keys
#
# Nothing secret is printed. Back up the key folder offline when this finishes:
# losing the keystore means reinstalling the app on every phone, and losing the
# signing key means a USB flash of every board.
# [TH] สำรองโฟลเดอร์กุญแจไว้นอกเครื่องเมื่อเสร็จ ถ้าหาย keystore ต้องลงแอปใหม่ทุกเครื่อง ถ้าหายกุญแจเซ็นต้องแฟลชบอร์ดผ่าน USB ทุกตัว
param(
    [string]$KeyDir = (Join-Path $env:USERPROFILE ".med-flex-release"),
    [switch]$NoUpload,
    [switch]$UploadOnly
)
$ErrorActionPreference = "Stop"

$root = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$keystore = Join-Path $KeyDir "release.jks"
$keystoreB64 = Join-Path $KeyDir "release.jks.b64"
$password = Join-Path $KeyDir "keystore-password.txt"
$signingKey = Join-Path $KeyDir "ota-signing-key.pem"
$publicKey = Join-Path $root "firmware\ota-signing-public.pem"
$alias = "medflex"

if ($KeyDir.StartsWith($root, [StringComparison]::OrdinalIgnoreCase)) {
    throw "Keep the keys outside the repository, not in $KeyDir"
}

function Find-Tool([string]$name, [string[]]$candidates) {
    foreach ($c in $candidates) { if ($c -and (Test-Path $c)) { return $c } }
    $cmd = Get-Command $name -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    throw "$name not found. Tried: $($candidates -join ', ')"
}

function New-Keys {
    foreach ($f in $keystore, $signingKey) {
        if (Test-Path $f) { throw "$f already exists. Keys are never overwritten; use -UploadOnly to re-send them." }
    }
    New-Item -ItemType Directory -Force $KeyDir | Out-Null

    # keytool ships with the JDK Android Studio bundles, the same one Gradle uses.
    $keytool = Find-Tool "keytool" @(
        (Join-Path $env:ProgramFiles "Android\Android Studio\jbr\bin\keytool.exe"),
        $(if ($env:JAVA_HOME) { Join-Path $env:JAVA_HOME "bin\keytool.exe" })
    )
    $openssl = Find-Tool "openssl" @((Join-Path $env:ProgramFiles "Git\usr\bin\openssl.exe"))

    # 32 random bytes as URL-safe base64: no characters a shell or Gradle mangles.
    $bytes = New-Object byte[] 32
    [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
    $pw = [Convert]::ToBase64String($bytes).TrimEnd("=").Replace("+", "-").Replace("/", "_")
    [IO.File]::WriteAllText($password, $pw)

    # The password goes to keytool through the environment, not the command line.
    $env:MEDFLEX_KS_PW = $pw
    try {
        & $keytool -genkeypair -keystore $keystore -storetype PKCS12 -alias $alias `
            -keyalg RSA -keysize 2048 -validity 10000 -dname "CN=Med-Flex Auto Smart" `
            -storepass:env MEDFLEX_KS_PW -keypass:env MEDFLEX_KS_PW
        if ($LASTEXITCODE -ne 0) { throw "keytool failed (exit $LASTEXITCODE)" }
    } finally { Remove-Item Env:MEDFLEX_KS_PW }
    [IO.File]::WriteAllText($keystoreB64, [Convert]::ToBase64String([IO.File]::ReadAllBytes($keystore)))

    & $openssl ecparam -name prime256v1 -genkey -noout -out $signingKey
    if ($LASTEXITCODE -ne 0) { throw "openssl could not make the signing key" }
    & $openssl ec -in $signingKey -pubout -out $publicKey
    if ($LASTEXITCODE -ne 0) { throw "openssl could not write the public key" }
    Write-Host "keys written to $KeyDir" -ForegroundColor Green
    Write-Host "public key written to firmware\ota-signing-public.pem (commit this one)"
}

function Send-Secret([string]$name, [string]$file) {
    # cmd's < passes the file's exact bytes; a PowerShell pipe would add a newline.
    Push-Location $root
    try {
        cmd /c "gh secret set $name < `"$file`""
        if ($LASTEXITCODE -ne 0) { throw "gh secret set $name failed" }
    } finally { Pop-Location }
}

function Send-Secrets {
    foreach ($f in $keystoreB64, $password, $signingKey) {
        if (-not (Test-Path $f)) { throw "$f is missing; run without -UploadOnly first" }
    }
    $gh = Get-Command gh -ErrorAction SilentlyContinue
    if (-not $gh) { throw "GitHub CLI (gh) not found. Install it and run 'gh auth login'." }
    Send-Secret "ANDROID_KEYSTORE_B64" $keystoreB64
    Send-Secret "ANDROID_KEYSTORE_PASSWORD" $password
    Send-Secret "OTA_SIGNING_KEY" $signingKey
    Push-Location $root
    try {
        gh secret set ANDROID_KEY_ALIAS --body $alias
        if ($LASTEXITCODE -ne 0) { throw "gh secret set ANDROID_KEY_ALIAS failed" }
    } finally { Pop-Location }
    Write-Host "4 secrets uploaded" -ForegroundColor Green
}

if (-not $UploadOnly) { New-Keys }
if (-not $NoUpload) { Send-Secrets }
Write-Host ""
Write-Host "Back up this folder somewhere offline (USB stick, password manager):" -ForegroundColor Yellow
Write-Host "  $KeyDir"
