from __future__ import annotations

import os
import tempfile
from pathlib import Path

import pytest

from pharmadesk.bootstrap.paths import (
    PathIsolationError,
    WorkspacePaths,
    configure_environment,
    is_network_path,
    is_within,
    project_root,
)


def test_project_root_contains_the_source_tree() -> None:
    root = project_root()
    assert (root / "src" / "pharmadesk").is_dir()
    assert (root / "pyproject.toml").is_file()


def test_development_roots_are_inside_the_project() -> None:
    paths = WorkspacePaths.development()
    assert paths.root == project_root()
    for candidate in (
        paths.data,
        paths.logs,
        paths.backups,
        paths.exports,
        paths.tmp,
        paths.cache,
        paths.build,
    ):
        assert is_within(paths.root, candidate)


def test_require_inside_accepts_a_workspace_child() -> None:
    paths = WorkspacePaths.development()
    expected = (paths.root / ".tmp" / "probe.txt").resolve()
    assert paths.require_inside(paths.root / ".tmp" / "probe.txt") == expected


def test_require_inside_rejects_a_sibling_directory() -> None:
    paths = WorkspacePaths.development()
    with pytest.raises(PathIsolationError):
        paths.require_inside(paths.root.parent / "outside")


def test_require_inside_rejects_parent_traversal() -> None:
    paths = WorkspacePaths.development()
    with pytest.raises(PathIsolationError):
        paths.require_inside(paths.root / ".." / "outside")


def test_require_inside_rejects_a_system_directory() -> None:
    paths = WorkspacePaths.development()
    with pytest.raises(PathIsolationError):
        paths.require_inside(Path("C:/Windows/System32"))


def test_unc_path_is_detected_as_network() -> None:
    assert is_network_path(Path(r"\\server\share\folder"))


def test_local_project_path_is_not_network() -> None:
    assert not is_network_path(project_root())


def test_ensure_directories_stays_inside_the_project() -> None:
    paths = WorkspacePaths.development()
    paths.ensure_directories()
    for candidate in (paths.logs, paths.tmp, paths.cache / "pip"):
        assert candidate.is_dir()
        assert is_within(paths.root, candidate)


def test_environment_is_redirected_into_the_project() -> None:
    paths = WorkspacePaths.development()
    configure_environment(paths)
    assert Path(os.environ["TMP"]) == paths.tmp
    assert Path(os.environ["TEMP"]) == paths.tmp
    assert Path(os.environ["PIP_CACHE_DIR"]) == paths.cache / "pip"
    assert Path(os.environ["PYTHONPYCACHEPREFIX"]) == paths.cache / "pycache"
    assert Path(tempfile.gettempdir()) == paths.tmp
