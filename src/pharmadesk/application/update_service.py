"""Signed manual application update service.

The service owns the application side of the update workflow:

* :meth:`UpdateService.preview` verifies the ZIP signature, every file hash and
  the version policy without modifying anything.
* :meth:`UpdateService.apply` re-verifies the exact previewed file, creates an
  immediate SQLite backup under ``backups/pre-update-<version>-<timestamp>.db``
  and launches the external elevated helper from a user-local staging folder
  outside ``%PROGRAMDATA%\\PharmaDesk``.

The helper itself performs the file swap, startup handshake and rollback after
this process exits.
"""

from __future__ import annotations

import logging
import os
import shutil
import sys
import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Protocol

from pharmadesk.application.audit import write_audit
from pharmadesk.application.backup_service import inspect_sqlite_database, snapshot_database
from pharmadesk.application.dto import AppUpdateApplyResult, AppUpdatePreview
from pharmadesk.application.errors import AppError, ValidationError
from pharmadesk.application.permissions import ADMIN_SETTINGS, Actor, require
from pharmadesk.application.update_keys import UpdateKeyring
from pharmadesk.application.update_package import VerifiedUpdatePackage, verify_update_package
from pharmadesk.bootstrap.paths import WorkspacePaths, is_frozen, is_within
from pharmadesk.domain.app_update import compare_versions, validate_version
from pharmadesk.domain.clock import Clock, SystemClock, local_now
from pharmadesk.infrastructure.persistence.models import User
from pharmadesk.infrastructure.persistence.session import APP_VERSION, Database, utc_now_iso

LOGGER = logging.getLogger("pharmadesk.updates")
PRE_UPDATE_BACKUP_PREFIX = "pre-update-"


class UpdateError(AppError):
    """A manual application update could not be prepared or launched."""

    code = "app_update"


class UpdateLaunchError(UpdateError):
    """The elevated update helper could not be started (UAC cancelled etc.)."""

    code = "app_update_launch"


class HelperLauncher(Protocol):
    def __call__(
        self,
        helper: Path,
        args: Sequence[str],
        *,
        working_dir: Path,
    ) -> None: ...


def _default_launcher(helper: Path, args: Sequence[str], *, working_dir: Path) -> None:
    from pharmadesk.updater.windows import launch_elevated_updater

    launch_elevated_updater(helper, args, working_dir=working_dir)


def _default_staging_root() -> Path:
    local = os.environ.get("LOCALAPPDATA", "").strip()
    base = Path(local) if local else Path.home() / "AppData" / "Local"
    return base / "PharmaDesk" / "updates"


@contextmanager
def _staging_temp_environment(staging_dir: Path) -> Iterator[None]:
    """Point inherited TMP/TEMP at the user-local staging folder for the helper.

    The running application normally redirects TMP/TEMP into the workspace
    (``%PROGRAMDATA%\\PharmaDesk\\tmp`` in production).  The elevated helper must
    not extract its one-file bundle or write handshake files there, so the
    launch temporarily points them at the staging folder outside ProgramData.
    """
    names = ("TMP", "TEMP")
    previous = {name: os.environ.get(name) for name in names}
    try:
        for name in names:
            os.environ[name] = str(staging_dir)
        yield
    finally:
        for name, value in previous.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


class UpdateService:
    """Verify signed application ZIP updates, back up the database and launch."""

    def __init__(
        self,
        db: Database,
        paths: WorkspacePaths,
        clock: Clock | None = None,
        *,
        keyring: UpdateKeyring | None = None,
        app_version: str | None = None,
        launcher: HelperLauncher | None = None,
        install_dir: Path | str | None = None,
        helper_path: Path | str | None = None,
        staging_root: Path | str | None = None,
        parent_pid: int | None = None,
    ) -> None:
        self._db = db
        self._paths = paths
        self._clock = clock or SystemClock()
        self._keyring = keyring if keyring is not None else UpdateKeyring.from_env()
        self._app_version = app_version or APP_VERSION
        self._launcher: HelperLauncher = launcher or _default_launcher
        if install_dir is not None:
            self._install_dir: Path | None = Path(install_dir)
        elif is_frozen():
            self._install_dir = Path(sys.executable).resolve().parent
        else:
            self._install_dir = None
        self._helper_path = Path(helper_path) if helper_path is not None else None
        self._staging_root = (
            Path(staging_root) if staging_root is not None else _default_staging_root()
        )
        self._parent_pid = parent_pid

    @property
    def app_version(self) -> str:
        return self._app_version

    @property
    def staging_root(self) -> Path:
        return self._staging_root

    # ---------------------------------------------------------------- preview
    def preview(self, actor: Actor, package_path: Path | str) -> AppUpdatePreview:
        """Verify a package and return the confirmation details (no changes)."""
        require(actor, ADMIN_SETTINGS)
        path = self._resolve_package_path(package_path)
        verified = verify_update_package(path, self._keyring)
        self._check_version_policy(verified.version)
        manifest = verified.manifest
        return AppUpdatePreview(
            current_version=self._app_version,
            new_version=manifest.version,
            release_date=manifest.release_date,
            release_notes=manifest.release_notes,
            key_id=verified.key_id,
            package_path=str(verified.path),
            package_name=verified.path.name,
            package_size=verified.size_bytes,
            package_sha256=verified.sha256,
            file_count=len(manifest.files),
            total_bytes=manifest.total_bytes,
            is_same_version=compare_versions(manifest.version, self._app_version) == 0,
        )

    # ------------------------------------------------------------------ apply
    def apply(
        self,
        actor: Actor,
        package_path: Path | str,
        *,
        expected_sha256: str,
        expected_version: str,
    ) -> AppUpdateApplyResult:
        """Re-verify, back up the database and launch the elevated helper."""
        require(actor, ADMIN_SETTINGS)
        expected_sha = (expected_sha256 or "").strip().lower()
        if len(expected_sha) != 64 or any(ch not in "0123456789abcdef" for ch in expected_sha):
            raise ValidationError("بصمة ملف التحديث المتوقعة غير صالحة؛ أعد اختيار الملف.")
        try:
            expected_ver = validate_version(expected_version, "الإصدار المتوقع للتحديث")
        except ValueError as exc:
            raise ValidationError(f"الإصدار المتوقع للتحديث غير صالح: {exc}") from exc
        path = self._resolve_package_path(package_path)
        verified = verify_update_package(path, self._keyring, expected_sha256=expected_sha)
        if verified.version != expected_ver:
            raise ValidationError(
                f"إصدار حزمة التحديث ({verified.version}) لا يطابق الإصدار الذي تمت "
                f"معاينته ({expected_ver}). أعد اختيار الملف."
            )
        self._check_version_policy(verified.version)
        install_dir, helper_path = self._require_install_paths()
        self._check_staging_location(self._staging_root)

        backup_path = self._create_pre_update_backup(verified.version)
        staged_package, staged_helper, staging_dir = self._stage_package(
            verified, helper_path
        )
        # Create the handshake folder here, in the non-elevated application
        # process, before launching the elevated helper.  If the elevated helper
        # created it under the user's temp folder it would carry a High
        # integrity label, and the de-elevated new app could not write the
        # startup handshake into it.
        handshake_dir = self._create_handshake_directory(staging_dir)
        args = [
            "--package",
            str(staged_package),
            "--sha256",
            verified.sha256,
            "--version",
            verified.version,
            "--install-dir",
            str(install_dir),
            "--parent-pid",
            str(self._parent_pid if self._parent_pid is not None else os.getpid()),
            "--handshake-dir",
            str(handshake_dir),
        ]
        try:
            with _staging_temp_environment(staging_dir):
                self._launcher(staged_helper, args, working_dir=staging_dir)
        except Exception as exc:
            shutil.rmtree(staging_dir, ignore_errors=True)
            raise UpdateLaunchError(
                "تعذر بدء أداة التحديث بصلاحيات المسؤول. "
                "قد يكون المستخدم ألغى نافذة صلاحيات Windows (UAC) أو منع تشغيل الأداة. "
                f"لم تُستبدل ملفات البرنامج.{self._detail_suffix(exc)}"
            ) from exc

        self._audit_launch(actor, verified, backup_path)
        return AppUpdateApplyResult(
            version=verified.version,
            key_id=verified.key_id,
            package_sha256=verified.sha256,
            backup_path=str(backup_path),
            backup_name=backup_path.name,
            staging_dir=str(staging_dir),
        )

    # --------------------------------------------------------------- internal
    @staticmethod
    def _detail_suffix(exc: BaseException) -> str:
        detail = str(exc).strip()
        return f"\nالتفاصيل: {detail}" if detail else ""  # noqa: RUF001

    @staticmethod
    def _resolve_package_path(package_path: Path | str) -> Path:
        candidate = Path(package_path)
        try:
            exists = candidate.is_file()
        except OSError as exc:
            raise ValidationError(f"تعذر الوصول إلى ملف التحديث: {exc}") from exc
        if not exists:
            raise ValidationError(f"ملف التحديث غير موجود: {candidate}")
        return candidate

    def _check_version_policy(self, new_version: str) -> None:
        if compare_versions(new_version, self._app_version) < 0:
            raise ValidationError(
                f"لا يمكن تثبيت إصدار أقدم من البرنامج: إصدار الملف {new_version} "
                f"أقدم من الإصدار الحالي {self._app_version}."
            )

    def _require_install_paths(self) -> tuple[Path, Path]:
        install = self._install_dir
        if install is None:
            raise UpdateError(
                "تحديث البرنامج من ملف ZIP متاح فقط للنسخة المثبتة من PharmaDesk."
            )
        if not install.is_dir():
            raise UpdateError(f"مجلد تثبيت البرنامج غير موجود: {install}")
        if not (install / "PharmaDesk.exe").is_file():
            raise UpdateError(f"مجلد التثبيت لا يحتوي على PharmaDesk.exe: {install}")
        helper = self._helper_path or (install / "PharmaDeskUpdater.exe")
        if not helper.is_file():
            raise UpdateError(f"أداة التحديث غير موجودة داخل مجلد التثبيت: {helper}")
        return install, helper

    def _create_pre_update_backup(self, version: str) -> Path:
        backups = self._paths.backups
        try:
            backups.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise UpdateError(f"تعذر الوصول إلى مجلد النسخ الاحتياطي: {exc}") from exc
        stamp = local_now(self._clock).strftime("%Y%m%d-%H%M%S")
        target = backups / f"{PRE_UPDATE_BACKUP_PREFIX}{version}-{stamp}.db"
        counter = 1
        while target.exists():
            counter += 1
            target = backups / f"{PRE_UPDATE_BACKUP_PREFIX}{version}-{stamp}-{counter}.db"
            if counter > 999:
                raise UpdateError("تعذر تحديد اسم فريد للنسخة الاحتياطية قبل التحديث.")
        partial = backups / f".{target.name}.{uuid.uuid4().hex[:8]}.partial"
        try:
            snapshot_database(self._db, partial)
            ok, detail, _schema_version = inspect_sqlite_database(partial)
            if not ok:
                raise UpdateError(f"فشل التحقق من النسخة الاحتياطية قبل التحديث: {detail}")
            os.replace(partial, target)
        except UpdateError:
            raise
        except Exception as exc:
            raise UpdateError(
                f"تعذر إنشاء نسخة احتياطية لقاعدة البيانات قبل التحديث: {exc}"
            ) from exc
        finally:
            with suppress(OSError):
                partial.unlink(missing_ok=True)
        return target

    def _check_staging_location(self, root: Path) -> None:
        resolved = root.resolve()
        if is_within(self._paths.root, resolved):
            raise UpdateError(
                "مجلد تجهيز التحديث يجب أن يكون خارج مجلد بيانات البرنامج "
                f"(ProgramData): {resolved}"
            )
        install = self._install_dir
        if install is not None and is_within(install, resolved):
            raise UpdateError(
                f"مجلد تجهيز التحديث يجب أن يكون خارج مجلد تثبيت البرنامج: {resolved}"
            )

    def _stage_package(
        self, verified: VerifiedUpdatePackage, helper_path: Path
    ) -> tuple[Path, Path, Path]:
        root = self._staging_root
        self._check_staging_location(root)
        try:
            root.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise UpdateError(f"تعذر تجهيز مجلد مؤقت لتحديث البرنامج: {exc}") from exc
        staging_dir = root / f"update-{verified.version}-{uuid.uuid4().hex[:12]}"
        staged_package = staging_dir / f"PharmaDesk-Update-{verified.version}.zip"
        staged_helper = staging_dir / "PharmaDeskUpdater.exe"
        try:
            staging_dir.mkdir(parents=False, exist_ok=False)
            shutil.copy2(verified.path, staged_package)
            shutil.copy2(helper_path, staged_helper)
        except OSError as exc:
            shutil.rmtree(staging_dir, ignore_errors=True)
            raise UpdateError(
                f"تعذر نسخ حزمة التحديث وأداة التحديث إلى المجلد المؤقت: {exc}"
            ) from exc
        return staged_package, staged_helper, staging_dir

    @staticmethod
    def _create_handshake_directory(staging_dir: Path) -> Path:
        handshake_dir = staging_dir / "handshake"
        try:
            handshake_dir.mkdir(parents=False, exist_ok=False)
        except OSError as exc:
            shutil.rmtree(staging_dir, ignore_errors=True)
            raise UpdateError(
                f"تعذر تجهيز مجلد مصافحة بدء تشغيل التحديث: {exc}"
            ) from exc
        return handshake_dir

    def _audit_launch(
        self,
        actor: Actor,
        verified: VerifiedUpdatePackage,
        backup_path: Path,
    ) -> None:
        try:
            with self._db.transaction() as session:
                write_audit(
                    session,
                    actor=(
                        actor
                        if session.get(User, actor.user_id) is not None
                        else None
                    ),
                    action="update.launch",
                    entity_type="app_update",
                    entity_uid=f"{verified.version}:{verified.sha256[:12]}",
                    after={
                        "version": verified.version,
                        "previous_version": self._app_version,
                        "key_id": verified.key_id,
                        "package_sha256": verified.sha256,
                        "backup": backup_path.name,
                        "launched_at": utc_now_iso(self._clock),
                    },
                    reason="تحديث يدوي موقّع للبرنامج عبر ملف ZIP",
                )
        except Exception:  # pragma: no cover - the helper is already launched
            LOGGER.warning("Could not record update launch audit entry", exc_info=True)


__all__ = [
    "PRE_UPDATE_BACKUP_PREFIX",
    "HelperLauncher",
    "UpdateError",
    "UpdateLaunchError",
    "UpdateService",
]
