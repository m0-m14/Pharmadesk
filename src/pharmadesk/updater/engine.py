"""Testable updater engine: verify ZIP, swap files, handshake and roll back.

The engine never reads or writes ``%PROGRAMDATA%\\PharmaDesk``.  Its only
filesystem scope is the application install directory, the supplied package
file and a caller/temp handshake folder.
"""

from __future__ import annotations

import re
import shutil
import tempfile
import time
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from pharmadesk.application.update_keys import UpdateKeyring
from pharmadesk.application.update_package import (
    VerifiedUpdatePackage,
    extract_verified_package,
    verify_update_package,
)
from pharmadesk.domain.app_update import (
    ROLLBACK_DIR_NAME,
    AppUpdateError,
    validate_version,
)
from pharmadesk.domain.update_handshake import HANDSHAKE_FLAG, read_update_handshake
from pharmadesk.updater.process import ProcessHandle

DEFAULT_WAIT_TIMEOUT_SECONDS = 60.0
DEFAULT_STARTUP_TIMEOUT_SECONDS = 45.0
DEFAULT_POLL_INTERVAL_SECONDS = 0.1
_UNINSTALLER_PATTERN = re.compile(r"^unins\d*\.(?:exe|dat|msg)$", re.IGNORECASE)
_HANDSHAKE_FILE_NAME = "startup-handshake.json"

ProcessLauncher = Callable[[Path, Sequence[str], Path], ProcessHandle]
ProcessWaiter = Callable[[int, float], None]
PackageExtractor = Callable[..., VerifiedUpdatePackage]


class UpdaterError(RuntimeError):
    """Base error with a user-facing Arabic message."""

    exit_code = 3


class UpdaterVerificationError(UpdaterError):
    """The update package failed signature/hash verification."""

    exit_code = 2


class UpdaterExtractionError(UpdaterError):
    """Replacing/extracting files failed and was rolled back."""

    exit_code = 3


class UpdaterStartupError(UpdaterError):
    """The new application version failed its startup handshake."""

    exit_code = 4


class UpdaterRollbackError(UpdaterError):
    """Restoring the previous files failed; the rollback folder is preserved."""

    exit_code = 5


@dataclass(frozen=True, slots=True)
class UpdateApplyResult:
    version: str
    file_count: int
    package_sha256: str
    rollback_removed: bool


def _is_preserved_uninstaller(entry: Path) -> bool:
    return entry.is_file() and bool(_UNINSTALLER_PATTERN.match(entry.name))


def _default_wait_for_process(pid: int, timeout: float) -> None:
    from pharmadesk.updater.windows import wait_for_process_exit

    wait_for_process_exit(pid, timeout)


def _default_launch_process(exe: Path, args: Sequence[str], cwd: Path) -> ProcessHandle:
    from pharmadesk.updater.windows import launch_desktop_process

    return launch_desktop_process(exe, args, cwd)


def _move_existing_to_rollback(install: Path, rollback_dir: Path) -> list[str]:
    if rollback_dir.exists() or rollback_dir.is_symlink():
        raise UpdaterExtractionError(
            "يوجد مجلد استرجاع سابق داخل مجلد تثبيت البرنامج. "
            "أعد تشغيل البرنامج أو أعد التثبيت قبل محاولة التحديث مرة أخرى."
        )
    try:
        rollback_dir.mkdir(parents=False, exist_ok=False)
    except OSError as exc:
        raise UpdaterExtractionError(
            f"تعذر إنشاء مجلد الاسترجاع المؤقت داخل مجلد التثبيت: {exc}"
        ) from exc
    moved: list[str] = []
    try:
        entries = sorted(install.iterdir(), key=lambda item: item.name.casefold())
        for entry in entries:
            if entry == rollback_dir or _is_preserved_uninstaller(entry):
                continue
            destination = rollback_dir / entry.name
            entry.replace(destination)
            moved.append(entry.name)
    except Exception as exc:
        restore_errors: list[str] = []
        for name in reversed(moved):
            try:
                (rollback_dir / name).replace(install / name)
            except Exception as restore_exc:  # pragma: no cover - defensive
                restore_errors.append(f"{name}: {restore_exc}")
        if restore_errors:
            raise UpdaterRollbackError(
                "فشل تجهيز ملفات التحديث وتعذر استرجاع بعض الملفات السابقة. "
                f"مجلد الاسترجاع محفوظ في: {rollback_dir}\n" + "؛ ".join(restore_errors)
            ) from exc
        with suppress(OSError):
            rollback_dir.rmdir()
        raise UpdaterExtractionError(
            f"تعذر نقل ملفات البرنامج الحالية إلى مجلد الاسترجاع: {exc}"
        ) from exc
    return moved


def _rollback_install(install: Path, rollback_dir: Path) -> None:
    errors: list[str] = []
    try:
        entries = sorted(install.iterdir(), key=lambda item: item.name.casefold())
    except OSError as exc:
        raise UpdaterRollbackError(
            "تعذر قراءة مجلد تثبيت البرنامج أثناء الاسترجاع. "
            f"مجلد الاسترجاع محفوظ في: {rollback_dir}\n{exc}"
        ) from exc
    for entry in entries:
        if entry == rollback_dir or _is_preserved_uninstaller(entry):
            continue
        try:
            if entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(entry)
            else:
                entry.unlink()
        except OSError as exc:
            errors.append(f"{entry.name}: {exc}")
    if errors:
        raise UpdaterRollbackError(
            "تعذر إزالة ملفات الإصدار الجديد أثناء الاسترجاع التلقائي. "
            f"مجلد الاسترجاع محفوظ في: {rollback_dir}\n" + "؛ ".join(errors)
        )
    restore_errors: list[str] = []
    try:
        old_entries = sorted(rollback_dir.iterdir(), key=lambda item: item.name.casefold())
    except OSError as exc:
        raise UpdaterRollbackError(
            "تعذر قراءة مجلد الاسترجاع. "
            f"مجلد الاسترجاع محفوظ في: {rollback_dir}\n{exc}"
        ) from exc
    for entry in old_entries:
        try:
            entry.replace(install / entry.name)
        except OSError as exc:
            restore_errors.append(f"{entry.name}: {exc}")
    if restore_errors:
        raise UpdaterRollbackError(
            "تعذر استرجاع النسخة السابقة تلقائيًا بالكامل. "
            f"مجلد الاسترجاع محفوظ في: {rollback_dir}\n" + "؛ ".join(restore_errors)
        )
    with suppress(OSError):
        rollback_dir.rmdir()


def _terminate_process(process: ProcessHandle) -> None:
    if process.poll() is None:
        with suppress(Exception):
            process.kill()
        with suppress(Exception):
            process.wait(timeout=5.0)


def _cleanup_handshake(handshake_root: Path, handshake_file: Path, *, owned: bool) -> None:
    with suppress(OSError):
        handshake_file.unlink(missing_ok=True)
    if owned:
        shutil.rmtree(handshake_root, ignore_errors=True)


def apply_update(
    package_path: Path | str,
    install_dir: Path | str,
    *,
    keyring: UpdateKeyring,
    expected_sha256: str | None = None,
    expected_version: str | None = None,
    parent_pid: int | None = None,
    wait_timeout: float = DEFAULT_WAIT_TIMEOUT_SECONDS,
    startup_timeout: float = DEFAULT_STARTUP_TIMEOUT_SECONDS,
    poll_interval: float = DEFAULT_POLL_INTERVAL_SECONDS,
    wait_for_process: ProcessWaiter | None = None,
    launch_process: ProcessLauncher | None = None,
    extractor: PackageExtractor | None = None,
    handshake_dir: Path | str | None = None,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
    relaunch_old: bool = True,
) -> UpdateApplyResult:
    """Apply a verified update package to ``install_dir`` with rollback safety."""
    package = Path(package_path)
    install = Path(install_dir)
    if not install.exists() or not install.is_dir():
        raise UpdaterExtractionError(f"مجلد تثبيت البرنامج غير موجود: {install}")
    if not (install / "PharmaDesk.exe").is_file():
        raise UpdaterExtractionError(
            f"مجلد التثبيت لا يحتوي على PharmaDesk.exe: {install}"
        )
    if parent_pid is not None and parent_pid > 0:
        waiter = wait_for_process or _default_wait_for_process
        try:
            waiter(parent_pid, wait_timeout)
        except TimeoutError as exc:
            raise UpdaterExtractionError(
                "انتظرت أداة التحديث إغلاق البرنامج لكنه ما زال يعمل. "
                "أغلق PharmaDesk ثم أعد محاولة التحديث."
            ) from exc
        except Exception as exc:
            raise UpdaterExtractionError(
                f"تعذر انتظار إغلاق نسخة البرنامج الحالية قبل التحديث: {exc}"
            ) from exc

    try:
        verified = verify_update_package(package, keyring, expected_sha256=expected_sha256)
    except Exception as exc:
        raise UpdaterVerificationError(f"تعذر التحقق من حزمة التحديث: {exc}") from exc
    if expected_version is not None:
        try:
            cleaned_expected = validate_version(expected_version, "الإصدار المتوقع للتحديث")
        except AppUpdateError as exc:
            raise UpdaterVerificationError(f"الإصدار المتوقع غير صالح: {exc}") from exc
        if verified.version != cleaned_expected:
            raise UpdaterVerificationError(
                f"إصدار حزمة التحديث ({verified.version}) لا يطابق الإصدار المتوقع "
                f"({cleaned_expected})."
            )

    rollback_dir = install / ROLLBACK_DIR_NAME
    _move_existing_to_rollback(install, rollback_dir)

    active_extractor = extractor or extract_verified_package
    try:
        active_extractor(
            verified.path,
            install,
            keyring,
            expected_sha256=verified.sha256,
            verified=verified,
        )
    except Exception as exc:
        try:
            _rollback_install(install, rollback_dir)
        except UpdaterRollbackError as rollback_exc:
            raise rollback_exc from exc
        raise UpdaterExtractionError(
            "فشل استخراج ملفات التحديث أو التحقق من مطابقتها للبيان الموقّع. "
            f"تمت استعادة النسخة السابقة تلقائيًا.\nالتفاصيل: {exc}"  # noqa: RUF001
        ) from exc

    if handshake_dir is not None:
        # The non-elevated application pre-creates this directory inside its
        # staging folder.  The elevated helper must not create it: a folder
        # created by an elevated process carries a High integrity label, and
        # the de-elevated new app would then be unable to write the handshake.
        handshake_root = Path(handshake_dir)
        if not handshake_root.is_dir():
            try:
                _rollback_install(install, rollback_dir)
            except UpdaterRollbackError as rollback_exc:
                raise rollback_exc from None
            raise UpdaterStartupError(
                f"مجلد مصافحة بدء التشغيل غير موجود أو غير صالح: {handshake_root}"
            )
        owned_handshake = False
    else:
        try:
            handshake_root = Path(tempfile.mkdtemp(prefix="pharmadesk-update-"))
        except OSError as exc:
            try:
                _rollback_install(install, rollback_dir)
            except UpdaterRollbackError as rollback_exc:
                raise rollback_exc from exc
            raise UpdaterStartupError(f"تعذر تجهيز مجلد مؤقت للتحديث: {exc}") from exc
        owned_handshake = True
    handshake_file = handshake_root / _HANDSHAKE_FILE_NAME
    with suppress(OSError):
        handshake_file.unlink(missing_ok=True)

    launcher = launch_process or _default_launch_process
    process: ProcessHandle | None = None
    failure_detail = ""
    success = False
    try:
        try:
            process = launcher(
                install / "PharmaDesk.exe",
                [HANDSHAKE_FLAG, str(handshake_file)],
                install,
            )
        except Exception as exc:
            failure_detail = f"تعذر تشغيل إصدار البرنامج الجديد: {exc}"
        if process is not None:
            deadline = monotonic() + max(0.0, startup_timeout)
            while True:
                marker = read_update_handshake(handshake_file)
                if marker is not None:
                    if marker.get("ok") is True:
                        success = True
                        break
                    detail = str(marker.get("message") or "فشل بدء تشغيل البرنامج الجديد.")
                    failure_detail = f"فشل بدء تشغيل الإصدار الجديد: {detail}"
                    break
                exit_code = process.poll()
                if exit_code is not None:
                    marker = read_update_handshake(handshake_file)
                    if marker is not None and marker.get("ok") is True:
                        success = True
                    else:
                        failure_detail = (
                            f"توقف الإصدار الجديد أثناء بدء التشغيل (رمز الخروج {exit_code})."
                        )
                        if marker is not None and marker.get("message"):
                            failure_detail += f" {marker['message']}"
                    break
                now = monotonic()
                if now >= deadline:
                    failure_detail = (
                        "لم يستجب الإصدار الجديد خلال المهلة المحددة لبدء التشغيل "
                        f"({int(max(0.0, startup_timeout))} ثانية)."
                    )
                    break
                sleep(min(max(poll_interval, 0.001), max(0.0, deadline - now)))
    finally:
        if not success:
            if process is not None:
                _terminate_process(process)
            _cleanup_handshake(handshake_root, handshake_file, owned=owned_handshake)

    if not success:
        try:
            _rollback_install(install, rollback_dir)
        except UpdaterRollbackError as rollback_exc:
            raise rollback_exc from None
        if relaunch_old:
            with suppress(Exception):
                launcher(install / "PharmaDesk.exe", [], install)
        raise UpdaterStartupError(
            f"{failure_detail}\nتمت استعادة النسخة السابقة تلقائيًا ولم يتم اعتماد التحديث."
        )

    _cleanup_handshake(handshake_root, handshake_file, owned=owned_handshake)
    with suppress(OSError):
        shutil.rmtree(rollback_dir)
    return UpdateApplyResult(
        version=verified.version,
        file_count=len(verified.manifest.files),
        package_sha256=verified.sha256,
        rollback_removed=not rollback_dir.exists(),
    )


__all__ = [
    "DEFAULT_POLL_INTERVAL_SECONDS",
    "DEFAULT_STARTUP_TIMEOUT_SECONDS",
    "DEFAULT_WAIT_TIMEOUT_SECONDS",
    "UpdateApplyResult",
    "UpdaterError",
    "UpdaterExtractionError",
    "UpdaterRollbackError",
    "UpdaterStartupError",
    "UpdaterVerificationError",
    "apply_update",
]
