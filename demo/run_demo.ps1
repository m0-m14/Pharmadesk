# PharmaDesk Demo launcher (workspace isolated inside .\demo)
$ErrorActionPreference = "Stop"

$demo = $PSScriptRoot
$project = (Resolve-Path (Join-Path $demo "..")).Path
$python = Join-Path $project ".venv\Scripts\python.exe"

if (-not (Test-Path -LiteralPath $python)) {
    throw "Missing project virtual environment: $python"
}

$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8"

& $python (Join-Path $demo "run_demo.py") @args
exit $LASTEXITCODE
