# Installs DeepFilterNet into server\.venv, for NOISE_FILTER=deepfilter.
# Run it ON THE SERVER PC, from the server folder:  .\scripts\install-deepfilter.ps1
# Downloads about 1 GB (PyTorch CPU build and the model). Close the server first.
# Stops at the first step that fails and says which one, so a half install cannot
# look like a finished one.
$py = Join-Path (Split-Path $PSScriptRoot -Parent) '.venv\Scripts\python.exe'
if (-not (Test-Path $py)) { Write-Host "No .venv found at $py. Run update-server.cmd once first."; exit 1 }
Write-Host "Installing into: $py"
& $py --version
$ver = (& $py -c "import sys; print(sys.version_info.major, sys.version_info.minor)").Split(' ')
if ([int]$ver[0] -ne 3 -or [int]$ver[1] -gt 11) {
    Write-Host "`nStop: DeepFilterLib has Windows wheels only for Python 3.8-3.11, and this venv is Python $($ver -join '.')." -ForegroundColor Red
    Write-Host 'Pip would try to build it from Rust source, which needs Rust and Visual Studio Build Tools.' -ForegroundColor Red
    Write-Host 'The server keeps working: NOISE_FILTER=deepfilter falls back to rnnoise on its own.' -ForegroundColor Yellow
    exit 1
}

function Step($name, [scriptblock]$cmd) {
    Write-Host "`n== $name" -ForegroundColor Cyan
    & $cmd
    if ($LASTEXITCODE -ne 0) { Write-Host "FAILED at: $name (exit $LASTEXITCODE). Fix that, then run this script again." -ForegroundColor Red; exit 1 }
}

Step 'PyTorch (CPU)'        { & $py -m pip install "torch==2.6.*" "torchaudio==2.6.*" --index-url https://download.pytorch.org/whl/cpu }
Step 'DeepFilterNet'        { & $py -m pip install --no-deps deepfilternet DeepFilterLib }
Step 'Small dependencies'   { & $py -m pip install loguru appdirs packaging }
Step 'Check the import'     { & $py -c "import df, libdf; print('df and libdf import OK')" }
Step 'Load the model'       { & $py -c "from df.enhance import init_df; init_df(log_level='WARNING'); print('DeepFilterNet model loads OK')" }

Write-Host "`nDone. Set NOISE_FILTER=deepfilter in server\.env and restart the server." -ForegroundColor Green
