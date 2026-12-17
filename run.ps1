$ErrorActionPreference = "Stop"
$Python = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $Python)) {
    throw "Create .venv and install requirements.txt first. See README.md."
}

Push-Location $PSScriptRoot
try {
    & $Python -m uvicorn datapilot.main:app --host 127.0.0.1 --port 8090 --reload
    if ($LASTEXITCODE -ne 0) { throw "Uvicorn exited with code $LASTEXITCODE." }
} finally {
    Pop-Location
}
