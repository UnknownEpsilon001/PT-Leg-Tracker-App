# Installs DeepFilterNet into server\.venv, for NOISE_FILTER=deepfilter.
# Run it ON THE SERVER PC, from the server folder:  .\scripts\install-deepfilter.ps1
# Downloads about 1 GB (PyTorch CPU build and the model). Close the server first.
# Same steps as the comments in .env.example; nothing else is changed.
$ErrorActionPreference = 'Stop'
$py = Join-Path (Split-Path $PSScriptRoot -Parent) '.venv\Scripts\python.exe'
if (-not (Test-Path $py)) { Write-Host "No .venv found at $py. Run update-server.cmd once first."; exit 1 }
& $py -m pip install "torch==2.6.*" "torchaudio==2.6.*" --index-url https://download.pytorch.org/whl/cpu
& $py -m pip install --no-deps deepfilternet DeepFilterLib
& $py -m pip install loguru appdirs
& $py -c "from df.enhance import init_df; init_df(log_level='WARNING'); print('DeepFilterNet loads OK')"
if ($LASTEXITCODE -ne 0) { Write-Host 'DeepFilterNet did not load. The server will keep using unfiltered audio if you set NOISE_FILTER=deepfilter.'; exit 1 }
Write-Host 'Done. Set NOISE_FILTER=deepfilter in server\.env and restart the server.'
