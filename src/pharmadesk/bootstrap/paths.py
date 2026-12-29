"""Filesystem roots for development, demo and installed production builds.

Development roots live inside the source tree.  Production roots live under
``%PROGRAMDATA%/PharmaDesk`` and never fall back to another environment.  The
installed build refuses to resolve a development workspace at all, so a
production launcher cannot silently open the project or demo database.
"""

from __future__ import annotations

import ctypes
import os
import stat
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

_DRIVE_REMOTE = 4
ACL_MARKER_NAME = ".acl-v2"
ACL_MARKER_CONTENT = "acl-v2\n"
LEGACY_ACL_MARKER_NAME = ".acl-v1"
TEST_ROOT_MARKER_NAME = "PHARMADESK_TEST_ROOT"


class PathIsolationError(RuntimeError):
    """Raised when a path would escape the selected environment."""


def project_root() -> Path:
    """Return the folder that contains the running source tree."""
    return Path(__file__).resolve().parents[3]


def is_frozen() -> bool:
    """Return True for a packaged (PyInstaller) build."""
    return bool(getattr(sys, "frozen", False))


def is_within(root: Path, candidate: Path) -> bool:
    """Return True when ``candidate`` resolves inside ``root``."""
    try:
        candidate.resolve().relative_to(root.resolve())
    except (OSError, ValueError):
        return False
    return True


def _same_or_inside(first: Path, second: Path) -> bool:
    """True when either path is the other or lies below it."""
    return first == second or is_within(first, second) or is_within(second, first)


def _drive_type(drive: str) -> int:
    if sys.platform != "win32" or not drive:
        return 0
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    get_drive_type = kernel32.GetDriveTypeW
    get_drive_type.argtypes = [ctypes.c_wchar_p]
    get_drive_type.restype = ctypes.c_uint
    return int(get_drive_type(drive + "\\"))


def is_network_path(path: Path) -> bool:
    """Return True for UNC paths and mapped network drives (OD-09)."""
    drive = path.drive
    if not drive:
        return False
    if drive.startswith("\\\\"):
        return True
    return _drive_type(drive) == _DRIVE_REMOTE


def is_reparse_point(path: Path) -> bool:
    """Return True for symlinks and Windows junctions before path resolution."""
    try:
        attributes = path.lstat().st_file_attributes
    except (OSError, AttributeError):
        return False
    return bool(attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))


def default_production_root() -> Path:
    """Return ``%PROGRAMDATA%/PharmaDesk`` from the standard Windows variable."""
    raw = os.environ.get("PROGRAMDATA")
    if not raw:
        raise PathIsolationError("PROGRAMDATA غير معرَّف؛ لا يمكن تحديد مجلد بيانات الإنتاج")
    root = Path(os.path.abspath(os.fspath(raw)))
    if not root.is_dir():
        raise PathIsolationError(f"مجلد PROGRAMDATA غير موجود: {root}")
    return root / "PharmaDesk"


@dataclass(frozen=True, slots=True)
class WorkspacePaths:
    """All writable roots used while the application is running."""

    root: Path
    data: Path
    logs: Path
    backups: Path
    exports: Path
    tmp: Path
    cache: Path
    build: Path
    environment: str = "development"
    acl_authorized: bool = False

    @classmethod
    def development(cls, root: Path | None = None) -> WorkspacePaths:
        """Build development (or explicitly requested demo) workspace roots."""
        if is_frozen():
            raise PathIsolationError(
                "مساحة عمل التطوير غير متاحة في النسخة المثبتة؛ "
                "تستخدم النسخة المثبتة مسار الإنتاج فقط"
            )
        workspace = (root or project_root()).resolve()
        if not is_within(project_root(), workspace):
            raise PathIsolationError(f"development root is outside the project: {workspace}")
        if is_network_path(workspace):
            raise PathIsolationError(f"network paths are not allowed: {workspace}")
        return cls(
            root=workspace,
            data=workspace / ".devdata" / "data",
            logs=workspace / ".devdata" / "logs",
            backups=workspace / ".devdata" / "backups",
            exports=workspace / ".devdata" / "exports",
            tmp=workspace / ".tmp",
            cache=workspace / ".cache",
            build=workspace / ".build",
            environment="development",
        )

    @classmethod
    def _production(cls, workspace: Path) -> WorkspacePaths:
        """Validate and build an authorised production workspace."""
        workspace = Path(os.path.abspath(os.fspath(workspace)))
        if is_network_path(workspace):
            raise PathIsolationError(f"network paths are not allowed: {workspace}")
        if any(part.lower() == ".devdata" for part in workspace.parts):
            raise PathIsolationError(
                f"production data must never be a development/demo folder: {workspace}"
            )
        source_root = project_root()
        for protected in (source_root / ".devdata", source_root / "demo" / ".devdata"):
            if _same_or_inside(workspace, protected):
                raise PathIsolationError(
                    f"production root overlaps another environment: {workspace}"
                )
        if is_frozen() and is_within(source_root, workspace):
            raise PathIsolationError(
                f"production data must not be written inside the application folder: {workspace}"
            )
        return cls(
            root=workspace,
            data=workspace / "data",
            logs=workspace / "logs",
            backups=workspace / "backups",
            exports=workspace / "exports",
            tmp=workspace / "tmp",
            cache=workspace / "cache",
            build=workspace / "build",
            environment="production",
            acl_authorized=True,
        )

    @classmethod
    def production(cls, root: Path | None = None) -> WorkspacePaths:
        """Resolve the real production workspace: exactly ``%PROGRAMDATA%\\PharmaDesk``.

        An explicit root is accepted only when it resolves to the expected
        production root.  Passing ``%PROGRAMDATA%`` itself, an arbitrary folder,
        or any other path is rejected **before** ACL work can start.  Tests must
        use :meth:`production_test` with an explicit opt-in marker instead.
        """
        raw_expected = default_production_root()
        if is_reparse_point(raw_expected):
            raise PathIsolationError(
                f"جذر الإنتاج رابط أو Junction؛ رفض قبل أي تغيير: {raw_expected}"
            )
        expected = raw_expected.resolve()
        if root is None:
            return cls._production(expected)
        raw_candidate = Path(os.path.abspath(os.fspath(root)))
        if is_reparse_point(raw_candidate):
            raise PathIsolationError(
                f"جذر البيانات رابط أو Junction؛ رفض قبل أي تغيير: {raw_candidate}"
            )
        candidate = raw_candidate.resolve()
        if candidate != expected:
            raise PathIsolationError(
                "جذر بيانات الإنتاج يجب أن يكون %PROGRAMDATA%\\PharmaDesk تحديدًا؛ "
                "استخدم WorkspacePaths.production_test() للاختبارات المعزولة"
            )
        return cls._production(candidate)

    @classmethod
    def production_test(cls, root: Path) -> WorkspacePaths:
        """Build an isolated production workspace for tests, with an opt-in marker.

        The root must live under the dedicated test area inside the project and
        contain ``PHARMADESK_TEST_ROOT``.  This keeps arbitrary production roots
        out of the API while letting tests exercise the production code path.
        """
        raw_candidate = Path(os.path.abspath(os.fspath(root)))
        if is_reparse_point(raw_candidate):
            raise PathIsolationError(
                f"جذر اختبار الإنتاج رابط أو Junction؛ رفض قبل أي تغيير: {raw_candidate}"
            )
        candidate = raw_candidate.resolve()
        test_area = (project_root() / ".tmp" / "pharmadesk-acl-tests").resolve()
        if not is_within(test_area, candidate):
            raise PathIsolationError(
                f"test production root must be inside {test_area}: {candidate}"
            )
        if not (candidate / TEST_ROOT_MARKER_NAME).is_file():
            raise PathIsolationError(
                f"test production root is missing the opt-in marker "
                f"{TEST_ROOT_MARKER_NAME}: {candidate}"
            )
        return cls._production(candidate)

    def require_inside(self, path: Path) -> Path:
        """Resolve ``path`` and reject anything outside this workspace."""
        resolved = path.resolve()
        if not is_within(self.root, resolved):
            raise PathIsolationError(f"path escapes the project workspace: {resolved}")
        return resolved

    def _ensure_production_acl(self, existed_before: bool) -> None:
        """Return early when the installer already prepared the root, else apply ACL.

        The elevated installer creates the data folder, grants Modify to
        ``BUILTIN\\Users`` and ``PharmaDeskUsers`` and writes ``.acl-v2``.  A
        normal user has Modify but not ``WRITE_DAC``, so the runtime must skip
        reapplication when that marker is present.

        A root created before versioned markers carries ``.acl-v1``; that
        legacy marker triggers one non-recursive reapplication of the root
        ACL; the new versioned marker is written only after ``icacls`` succeeds.
        """
        from pharmadesk.bootstrap.windows_acl import apply_data_acl

        if not self.acl_authorized:
            raise PathIsolationError("رفض ضبط الأذونات: جذر البيانات غير مصرّح به")
        marker = self.root / ACL_MARKER_NAME
        if marker.exists():
            # The marker only stops reapplication; it is not proof that files
            # created earlier still carry valid ACEs.  Nothing is repaired.
            return
        legacy_marker = self.root / LEGACY_ACL_MARKER_NAME
        if legacy_marker.exists():
            # Upgrade path for an existing production root: reapply only the
            # root ACL (never recursively), record the new marker atomically,
            # then remove the legacy marker.  Existing files stay untouched.
            apply_data_acl(self.root)
            self._write_acl_marker(marker)
            legacy_marker.unlink(missing_ok=True)
            return
        ignored = {
            ACL_MARKER_NAME,
            LEGACY_ACL_MARKER_NAME,
            f"{ACL_MARKER_NAME}.tmp",
            TEST_ROOT_MARKER_NAME,
        }
        existing_data = [item for item in self.root.iterdir() if item.name not in ignored]
        if existed_before and existing_data:
            raise PathIsolationError(
                "مجلد بيانات موجود بدون marker؛ رفض تغيير الأذونات على بيانات قائمة"
            )
        apply_data_acl(self.root)
        self._write_acl_marker(marker)

    @staticmethod
    def _write_acl_marker(marker: Path) -> None:
        """Write the ACL marker atomically after the ACL application succeeded."""
        temporary = marker.with_name(f"{marker.name}.tmp")
        try:
            temporary.write_text(ACL_MARKER_CONTENT, encoding="utf-8")
            os.replace(temporary, marker)
        finally:
            temporary.unlink(missing_ok=True)

    def ensure_directories(self) -> None:
        """Create every writable root, never outside this workspace."""
        directories: tuple[Path, ...]
        if self.environment == "production":
            existed_before = self.root.exists()
            self.root.mkdir(parents=True, exist_ok=True)
            self._ensure_production_acl(existed_before)
            directories = (
                self.data,
                self.logs,
                self.backups,
                self.exports,
                self.tmp,
                self.cache,
            )
        else:
            directories = (
                self.data,
                self.logs,
                self.backups,
                self.exports,
                self.tmp,
                self.cache,
                self.build,
                self.cache / "pip",
                self.cache / "pycache",
                self.cache / "pytest",
                self.cache / "mypy",
                self.cache / "ruff",
            )
        for directory in directories:
            self.require_inside(directory)
            directory.mkdir(parents=True, exist_ok=True)


def configure_environment(paths: WorkspacePaths) -> None:
    """Redirect temporary, pip and bytecode caches into the workspace."""
    values = {
        "TMP": str(paths.tmp),
        "TEMP": str(paths.tmp),
        "PIP_CACHE_DIR": str(paths.cache / "pip"),
        "PYTHONPYCACHEPREFIX": str(paths.cache / "pycache"),
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
    }
    for name, value in values.items():
        os.environ[name] = value
    tempfile.tempdir = str(paths.tmp)
