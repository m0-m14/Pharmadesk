$ErrorActionPreference = "Stop"

$root = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$python = Join-Path $root ".venv\Scripts\python.exe"

if (-not (Test-Path -LiteralPath $python)) {
    throw "Missing .venv. Create it with: py -3.12 -m venv `"$root\.venv`""
}

$env:TMP = Join-Path $root ".tmp"
$env:TEMP = $env:TMP
$env:PIP_CACHE_DIR = Join-Path $root ".cache\pip"
$env:PYTHONPYCACHEPREFIX = Join-Path $root ".cache\pycache"
$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8"
$env:PHARMADESK_DEV_ROOT = $root

foreach ($directory in @($env:TMP, $env:PIP_CACHE_DIR, $env:PYTHONPYCACHEPREFIX)) {
    New-Item -ItemType Directory -Force -Path $directory | Out-Null
}

& $python @args
exit $LASTEXITCODE
