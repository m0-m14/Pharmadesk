"""Process-level regression tests for login shutdown and the BAT launcher."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
HARNESS = Path(__file__).with_name("_login_lifecycle_harness.py")


def _run_harness(scenario: str, workspace: Path) -> subprocess.CompletedProcess[str]:
    environment = os.environ.copy()
    environment["QT_QPA_PLATFORM"] = "offscreen"
    environment["PYTHONPATH"] = str(PROJECT_ROOT / "src")
    return subprocess.run(
        [sys.executable, str(HARNESS), scenario, str(workspace)],
        cwd=PROJECT_ROOT,
        env=environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )


@pytest.mark.parametrize("scenario", ["cancel", "logout_cancel", "main_close"])
def test_real_qt_lifecycle_exits_without_hanging(scenario: str, tmp_path: Path) -> None:
    result = _run_harness(scenario, tmp_path / "workspace")
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert f"scenario={scenario} code=0" in result.stdout, output


@pytest.mark.skipif(sys.platform != "win32", reason="the launcher is Windows-only")
def test_bat_launcher_returns_control_and_releases_mutex() -> None:
    bat_files = sorted(PROJECT_ROOT.glob("*PharmaDesk.bat"))
    assert bat_files, "the PharmaDesk BAT launcher is missing"
    bat = bat_files[0]
    command = f'"{bat}" --version < NUL'
    for _ in range(2):
        result = subprocess.run(
            command,
            shell=True,
            cwd=PROJECT_ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            check=False,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert "PharmaDesk 0.1.0" in result.stdout, result.stdout + result.stderr


def test_bat_delegates_the_single_instance_mutex_to_the_application() -> None:
    bat_files = sorted(PROJECT_ROOT.glob("*PharmaDesk.bat"))
    assert bat_files, "the PharmaDesk BAT launcher is missing"
    text = bat_files[0].read_text(encoding="utf-8", errors="replace")
    assert "PharmaDeskLauncher" in text  # documented owner of the mutex
    assert "[Threading.Mutex]::new" not in text
    assert "scripts\\dev.ps1" in text
