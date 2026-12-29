# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for the single-file windowed PharmaDesk update helper.

The helper is deliberately independent from Qt and the application database:
it only verifies the signed update ZIP, swaps application files with rollback
support and launches the new ``PharmaDesk.exe`` with a startup handshake.
"""

from pathlib import Path

ROOT = Path(SPECPATH).resolve().parent
SRC = ROOT / "src"
ENTRY = ROOT / "packaging" / "updater_entry.py"
VERSION_FILE = ROOT / "packaging" / "file_version_info_updater.txt"

excludes = [
    "PySide6",
    "shiboken6",
    "sqlalchemy",
    "alembic",
    "pytest",
    "pytest_qt",
    "hypothesis",
    "mypy",
    "ruff",
    "tkinter",
]

analysis = Analysis(
    [str(ENTRY)],
    pathex=[str(SRC)],
    binaries=[],
    datas=[],
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
)

pyz = PYZ(analysis.pure)

# One-file windowed executable: no COLLECT stage, no console window.
exe = EXE(
    pyz,
    analysis.scripts,
    analysis.binaries,
    analysis.datas,
    [],
    name="PharmaDeskUpdater",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch="x86_64",
    version=str(VERSION_FILE),
)
