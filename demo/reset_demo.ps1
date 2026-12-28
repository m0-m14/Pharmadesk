# PharmaDesk Demo reset (deletes and rebuilds ONLY .\demo\.devdata)
#
#   .\demo\reset_demo.ps1              reset to a fresh demo (asks for confirmation)
#   .\demo\reset_demo.ps1 -Full        reset + scenarios + evidence
#   .\demo\reset_demo.ps1 -Check       verify path safety only, change nothing
#
# Safety is enforced again inside reset_demo.py: canonical paths, demo-only
# deletion, refusal to touch the project .devdata, rollback on failure.
param(
    [switch]$Force,
    [switch]$Full,
    [switch]$Check
)

$ErrorActionPreference = "Stop"

$demo = $PSScriptRoot
$project = (Resolve-Path (Join-Path $demo "..")).Path
$python = Join-Path $project ".venv\Scripts\python.exe"
$data = Join-Path $demo ".devdata"

if (-not (Test-Path -LiteralPath $python)) {
    throw "Missing project virtual environment: $python"
}

$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8"

$runArgs = @((Join-Path $demo "reset_demo.py"))
if ($Force) { $runArgs += "--force" }
if ($Full) { $runArgs += @("--run-scenarios", "--evidence") }
if ($Check) { $runArgs += "--check" }

if (-not $Check -and -not $Force -and (Test-Path -LiteralPath $data)) {
    Write-Host ""
    Write-Host "This will delete and rebuild ONLY:" -ForegroundColor Yellow
    Write-Host "  $data" -ForegroundColor Yellow
    Write-Host "The project .devdata is never touched." -ForegroundColor Yellow
    $answer = Read-Host "Type RESET to continue"
    if ($answer -cne "RESET") {
        Write-Host "Cancelled. Nothing was deleted." -ForegroundColor Red
        exit 1
    }
    $runArgs += "--force"
}

& $python @runArgs
exit $LASTEXITCODE
