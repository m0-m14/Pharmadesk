"""Fixtures: isolated workspace, container, seeded actors and catalogue data."""

from __future__ import annotations

import os
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
TMP_DIR = PROJECT_ROOT / ".tmp"
TMP_DIR.mkdir(parents=True, exist_ok=True)
OWNER_TOOLS_DIR = PROJECT_ROOT / "owner-tools"
if str(OWNER_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(OWNER_TOOLS_DIR))

_ENVIRONMENT = {
    "TMP": TMP_DIR,
    "TEMP": TMP_DIR,
    "PIP_CACHE_DIR": PROJECT_ROOT / ".cache" / "pip",
    "PYTHONPYCACHEPREFIX": PROJECT_ROOT / ".cache" / "pycache",
    "PYTHONUTF8": "1",
    "PYTHONIOENCODING": "utf-8",
    "QT_QPA_PLATFORM": "offscreen",
}
for _name, _value in _ENVIRONMENT.items():
    os.environ[_name] = str(_value)

tempfile.tempdir = str(TMP_DIR)


@pytest.fixture()
def workspace(tmp_path: Path) -> Iterator[object]:
    from pharmadesk.bootstrap.paths import WorkspacePaths

    paths = WorkspacePaths.development(tmp_path)
    paths.ensure_directories()
    yield paths


@pytest.fixture()
def container(workspace: object) -> Iterator[object]:
    from pharmadesk.bootstrap.container import AppContainer
    from pharmadesk.bootstrap.paths import WorkspacePaths

    assert isinstance(workspace, WorkspacePaths)
    app = AppContainer.create(workspace)
    try:
        yield app
    finally:
        app.close()


@pytest.fixture()
def admin(container: object) -> object:
    from pharmadesk.bootstrap.container import AppContainer

    assert isinstance(container, AppContainer)
    return container.create_initial_admin(
        full_name="مدير النظام", username="admin", password="StrongPass1"
    )
