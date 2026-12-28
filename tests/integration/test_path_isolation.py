from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _environment() -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(PROJECT_ROOT / "src")
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def test_temporary_and_cache_paths_are_inside_the_project() -> None:
    script = (
        "import json, os, tempfile\n"
        "from pathlib import Path\n"
        "from pharmadesk.bootstrap.paths import WorkspacePaths, configure_environment\n"
        "paths = WorkspacePaths.development()\n"
        "paths.ensure_directories()\n"
        "configure_environment(paths)\n"
        "with tempfile.TemporaryDirectory(prefix='p0-probe-') as raw:\n"
        "    probe = Path(raw) / 'probe.txt'\n"
        "    probe.write_text('ok', encoding='utf-8')\n"
        "    print(json.dumps({\n"
        "        'root': str(paths.root),\n"
        "        'temp': tempfile.gettempdir(),\n"
        "        'file': str(probe),\n"
        "        'content': probe.read_text(encoding='utf-8'),\n"
        "        'pip': os.environ['PIP_CACHE_DIR'],\n"
        "        'pycache': os.environ['PYTHONPYCACHEPREFIX'],\n"
        "    }))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=_environment(),
        check=False,
    )
    assert result.returncode == 0, result.stderr

    payload = json.loads(result.stdout.strip().splitlines()[-1])
    root = Path(payload["root"]).resolve()
    for key in ("temp", "file", "pip", "pycache"):
        assert Path(payload[key]).resolve().is_relative_to(root), key

    assert payload["content"] == "ok"


def test_module_entry_point_runs() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "pharmadesk", "--version"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=_environment(),
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "PharmaDesk" in result.stdout


def test_no_database_file_was_created() -> None:
    """Running the app must not create or modify a database file.

    The development workspace is allowed to already contain the operator's real
    ``pharmadesk.db``.  The check therefore snapshots the existing SQLite files
    (path, size and modification time) instead of assuming an empty folder, and
    it never opens, moves or deletes them.
    """

    def snapshot() -> dict[str, tuple[int, int]]:
        found: dict[str, tuple[int, int]] = {}
        for base in (PROJECT_ROOT / ".devdata", PROJECT_ROOT / "src"):
            if not base.is_dir():
                continue
            for path in base.rglob("*.db"):
                stat = path.stat()
                found[str(path.resolve())] = (stat.st_size, stat.st_mtime_ns)
        return found

    data_dir = PROJECT_ROOT / ".devdata" / "data"
    assert data_dir.is_dir()

    before = snapshot()
    script = (
        "import pharmadesk.bootstrap.container\n"
        "from pharmadesk.bootstrap.paths import WorkspacePaths, configure_environment\n"
        "paths = WorkspacePaths.development()\n"
        "paths.ensure_directories()\n"
        "configure_environment(paths)\n"
        "print('ok')\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=_environment(),
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "ok"
    assert snapshot() == before


def test_no_git_state_was_created() -> None:
    assert not (PROJECT_ROOT / ".git").exists()
