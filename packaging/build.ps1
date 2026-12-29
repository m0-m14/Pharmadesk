# Build the PharmaDesk Windows package with a pinned toolchain.
#
#   .\packaging\build.ps1                 # GUI bundle + installer + manifest
#   .\packaging\build.ps1 -SkipInstaller  # bundles and manifest only
param(
    [switch]$SkipInstaller
)

# Native tools write progress to stderr; keep those lines non-terminating.
$ErrorActionPreference = "Continue"

$root = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$python = Join-Path $root ".venv\Scripts\python.exe"
$specGui = Join-Path $PSScriptRoot "pharmadesk.spec"
$specUpdater = Join-Path $PSScriptRoot "updater.spec"
$specAcceptance = Join-Path $PSScriptRoot "acceptance.spec"
$iss = Join-Path $PSScriptRoot "pharmadesk.iss"
$dist = Join-Path $root ".build\pyinstaller"
$distAcceptance = Join-Path $root ".build\acceptance"
$work = Join-Path $root ".build\pyinstaller-work"
$installerDir = Join-Path $root ".build\installer"

if (-not (Test-Path -LiteralPath $python)) {
    throw "Missing virtual environment: $python"
}
foreach ($file in @($specGui, $specUpdater, $specAcceptance, $iss)) {
    if (-not (Test-Path -LiteralPath $file)) { throw "Missing build input: $file" }
}

$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8"

Write-Host "[BUILD] root: $root"
Write-Host "[BUILD] python: $(& $python --version 2>&1)"

foreach ($directory in @($dist, $distAcceptance, $work, $installerDir)) {
    if (Test-Path -LiteralPath $directory) {
        Remove-Item -LiteralPath $directory -Recurse -Force
    }
}

Write-Host "[BUILD] compiling PharmaDesk.exe (windowed)"
& $python -m PyInstaller --noconfirm --clean --distpath $dist --workpath $work $specGui
if ($LASTEXITCODE -ne 0) { throw "PyInstaller GUI build failed ($LASTEXITCODE)" }

# The update helper is a single-file windowed executable placed inside the
# application folder so the installer and signed update ZIP both ship it.
$updaterExe = Join-Path $dist "PharmaDesk\PharmaDeskUpdater.exe"
Write-Host "[BUILD] compiling PharmaDeskUpdater.exe (windowed one-file helper)"
& $python -m PyInstaller --noconfirm --clean --distpath (Join-Path $dist "PharmaDesk") --workpath (Join-Path $work "updater") $specUpdater
if ($LASTEXITCODE -ne 0) { throw "PyInstaller updater build failed ($LASTEXITCODE)" }
if (-not (Test-Path -LiteralPath $updaterExe)) { throw "Updater helper output missing: $updaterExe" }

Write-Host "[BUILD] compiling PharmaDeskAcceptance.exe (build-only probe)"
& $python -m PyInstaller --noconfirm --clean --distpath $distAcceptance --workpath $work $specAcceptance
if ($LASTEXITCODE -ne 0) { throw "PyInstaller acceptance build failed ($LASTEXITCODE)" }

$installer = ""
if (-not $SkipInstaller) {
    $iscc = ""
    foreach ($candidate in @(
        "D:\Inno Setup 6\ISCC.exe",
        "D:\Inno Setup 7\ISCC.exe",
        "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe",
        "${env:ProgramFiles}\Inno Setup 6\ISCC.exe"
    )) {
        if (Test-Path -LiteralPath $candidate) { $iscc = $candidate; break }
    }
    if (-not $iscc) { throw "Inno Setup ISCC.exe was not found" }
    Write-Host "[BUILD] compiling installer with $iscc"
    & $iscc /Qp $iss
    if ($LASTEXITCODE -ne 0) { throw "Inno Setup build failed ($LASTEXITCODE)" }
    $installer = Join-Path $installerDir "PharmaDesk-Setup-0.1.0.exe"
    if (-not (Test-Path -LiteralPath $installer)) { throw "Installer output missing: $installer" }
    Write-Host "[BUILD] UNSIGNED build - no code-signing certificate; Windows/SmartScreen warnings are expected and must not be hidden"
}

$manifestScript = @'
import hashlib
import json
import platform
import sys
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(sys.argv[1]).resolve()
INSTALLER = Path(sys.argv[2]).resolve() if len(sys.argv) > 2 and sys.argv[2] else None


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest().upper()


def version(name):
    from importlib.metadata import version as installed_version

    try:
        return installed_version(name)
    except Exception:
        return "unknown"


exe = ROOT / ".build" / "pyinstaller" / "PharmaDesk" / "PharmaDesk.exe"
updater = ROOT / ".build" / "pyinstaller" / "PharmaDesk" / "PharmaDeskUpdater.exe"
probe = ROOT / ".build" / "acceptance" / "PharmaDeskAcceptance" / "PharmaDeskAcceptance.exe"
payload = {
    "schema": "pharmadesk.build-manifest/1",
    "built_at_utc": datetime.now(UTC).isoformat(),
    "python": platform.python_version(),
    "python_implementation": platform.python_implementation(),
    "platform": platform.platform(),
    "machine": platform.machine(),
    "versions": {
        "PySide6": version("PySide6"),
        "SQLAlchemy": version("SQLAlchemy"),
        "PyInstaller": version("pyinstaller"),
        "pyinstaller-hooks-contrib": version("pyinstaller-hooks-contrib"),
    },
    "application": {
        "version": "0.1.0",
        "executable": str(exe),
        "sha256": sha256(exe),
        "windowed": True,
        "signed": False,
        "signature": "none",
    },
    "updater": {
        "executable": str(updater),
        "sha256": sha256(updater),
        "windowed": True,
        "single_file": True,
        "signed": False,
        "signature": "none",
    },
    "acceptance_probe": {
        "executable": str(probe),
        "sha256": sha256(probe),
        "installed": False,
    },
    "installer": None if INSTALLER is None else {
        "path": str(INSTALLER),
        "sha256": sha256(INSTALLER),
        "size_bytes": INSTALLER.stat().st_size,
    },
}
target = ROOT / ".build" / "build-manifest.json"
target.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
print(json.dumps(payload, ensure_ascii=False, indent=2))
'@

$env:PYTHONUTF8 = "1"
$manifestScript | & $python - $root $installer
if ($LASTEXITCODE -ne 0) { throw "Build manifest generation failed ($LASTEXITCODE)" }

Write-Host "[BUILD] done; outputs under $root\.build"
exit 0
