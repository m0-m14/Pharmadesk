"""Integration tests for UpdateService: preview, backup, staging and launch."""

from __future__ import annotations

import hashlib
import os
import sqlite3
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest
from tests.support import (
    cashier,
    signed_update_package,
    update_keyring,
)

from pharmadesk.application.errors import ValidationError
from pharmadesk.application.permissions import Actor, PermissionDeniedError
from pharmadesk.application.update_keys import UpdateKeyring
from pharmadesk.application.update_package import (
    AppUpdateVerificationError,
    compute_package_sha256,
)
from pharmadesk.application.update_service import (
    PRE_UPDATE_BACKUP_PREFIX,
    UpdateError,
    UpdateLaunchError,
    UpdateService,
)
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.bootstrap.paths import WorkspacePaths, is_within
from pharmadesk.domain.clock import FixedClock
from pharmadesk.infrastructure.persistence.session import APP_VERSION

_WORKSPACE: WorkspacePaths
_CONTAINER: AppContainer


def _app(container: object) -> AppContainer:
    assert isinstance(container, AppContainer)
    return container


def _actor(admin: object) -> Actor:
    assert isinstance(admin, Actor)
    return admin


def _make_install(tmp_path: Path, *, with_exe: bool = True, with_helper: bool = True) -> Path:
    install = tmp_path.parent / f"{tmp_path.name}-install"
    install.mkdir(parents=True, exist_ok=True)
    if with_exe:
        (install / "PharmaDesk.exe").write_bytes(b"old PharmaDesk")
    if with_helper:
        (install / "PharmaDeskUpdater.exe").write_bytes(b"old updater helper")
    internal = install / "_internal"
    internal.mkdir(exist_ok=True)
    (internal / "old.dll").write_bytes(b"old internal")
    return install


def _staging_root(tmp_path: Path) -> Path:
    return tmp_path.parent / f"{tmp_path.name}-staging"


class FakeLauncher:
    def __init__(self, error: BaseException | None = None) -> None:
        self.error = error
        self.calls: list[tuple[Path, list[str], Path]] = []
        self.temp_env: list[tuple[str | None, str | None]] = []

    def __call__(self, helper: Path, args: Any, *, working_dir: Path) -> None:
        self.calls.append((Path(helper), list(args), Path(working_dir)))
        self.temp_env.append((os.environ.get("TMP"), os.environ.get("TEMP")))
        if self.error is not None:
            raise self.error


def _service(
    container: AppContainer,
    tmp_path: Path,
    *,
    install_dir: Path | None = None,
    staging_root: Path | None = None,
    launcher: FakeLauncher | None = None,
    keyring: UpdateKeyring | None = None,
    clock: Any = None,
    app_version: str = "0.1.0",
    helper_path: Path | None = None,
    parent_pid: int = 4321,
) -> UpdateService:
    return UpdateService(
        container.db,
        container.paths,
        clock if clock is not None else container.clock,
        keyring=keyring if keyring is not None else update_keyring(),
        app_version=app_version,
        launcher=launcher if launcher is not None else FakeLauncher(),
        install_dir=install_dir,
        helper_path=helper_path,
        staging_root=staging_root if staging_root is not None else _staging_root(tmp_path),
        parent_pid=parent_pid,
    )


def _snapshot_tree(root: Path, *, exclude: tuple[str, ...] = ()) -> dict[str, bytes]:
    if not root.exists():
        return {}
    result: dict[str, bytes] = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(root).as_posix()
        if any(relative.startswith(prefix) for prefix in exclude):
            continue
        result[relative] = path.read_bytes()
    return result


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# ------------------------------------------------------------------- preview
def test_preview_returns_confirmation_details_without_side_effects(
    container: AppContainer, admin: object, tmp_path: Path
) -> None:
    app = _app(container)
    actor = _actor(admin)
    package = signed_update_package(
        tmp_path / "updates" / "PharmaDesk-Update-0.2.0.zip",
        version="0.2.0",
        release_date="2026-12-29",
        release_notes="تحسينات وإصلاحات",
    )
    backups = app.paths.backups
    backups_before = sorted(p.name for p in backups.glob("*"))
    launcher = FakeLauncher()
    service = _service(app, tmp_path, launcher=launcher)

    preview = service.preview(actor, package)
    assert preview.current_version == "0.1.0"
    assert preview.new_version == "0.2.0"
    assert preview.release_date == "2026-12-29"
    assert preview.release_notes == "تحسينات وإصلاحات"
    assert preview.key_id == "update-2026"
    assert preview.package_path == str(package)
    assert preview.package_name == package.name
    assert preview.package_size == package.stat().st_size
    assert preview.package_sha256 == _sha(package)
    assert preview.file_count == 3
    assert preview.total_bytes > 0
    assert preview.is_same_version is False
    assert launcher.calls == []
    assert sorted(p.name for p in backups.glob("*")) == backups_before
    assert not (tmp_path.parent / f"{tmp_path.name}-staging").exists()


def test_preview_allows_same_version_and_rejects_downgrade(
    container: AppContainer, admin: object, tmp_path: Path
) -> None:
    app = _app(container)
    actor = _actor(admin)
    service = _service(app, tmp_path)
    same = signed_update_package(tmp_path / "same.zip", version="0.1.0")
    preview = service.preview(actor, same)
    assert preview.is_same_version is True

    older = signed_update_package(tmp_path / "older.zip", version="0.0.9")
    with pytest.raises(ValidationError, match="أقدم"):
        service.preview(actor, older)


def test_preview_rejects_invalid_signature_and_missing_file(
    container: AppContainer, admin: object, tmp_path: Path
) -> None:
    app = _app(container)
    actor = _actor(admin)
    service = _service(app, tmp_path)
    with pytest.raises(ValidationError, match="غير موجود"):
        service.preview(actor, tmp_path / "nope.zip")

    tampered = signed_update_package(
        tmp_path / "tampered.zip",
        seed=bytes(range(1, 33)),
    )
    with pytest.raises(AppUpdateVerificationError, match="غير صالح"):
        service.preview(actor, tampered)

    bad_keyring = _service(
        app, tmp_path, keyring=UpdateKeyring.from_mapping({"update-2026": bytes(32)})
    )
    valid = signed_update_package(tmp_path / "valid.zip")
    with pytest.raises(AppUpdateVerificationError):
        bad_keyring.preview(actor, valid)


def test_preview_and_apply_require_admin_settings(
    container: AppContainer, admin: object, tmp_path: Path
) -> None:
    app = _app(container)
    actor = _actor(admin)
    worker = cashier(app, actor)
    package = signed_update_package(tmp_path / "pkg.zip")
    launcher = FakeLauncher()
    service = _service(app, tmp_path, launcher=launcher)
    with pytest.raises(PermissionDeniedError):
        service.preview(worker, package)
    with pytest.raises(PermissionDeniedError):
        service.apply(
            worker,
            package,
            expected_sha256=_sha(package),
            expected_version="0.2.0",
        )
    assert launcher.calls == []
    assert not list(app.paths.backups.glob(f"{PRE_UPDATE_BACKUP_PREFIX}*"))


# --------------------------------------------------------------- apply success
def test_apply_creates_verified_backup_stages_package_and_launches_helper(
    container: AppContainer, admin: object, tmp_path: Path
) -> None:
    app = _app(container)
    actor = _actor(admin)
    app.settings.update(actor, {"pharmacy.name": "صيدلية التحديث"})
    install = _make_install(tmp_path)
    staging_root = _staging_root(tmp_path)
    package = signed_update_package(
        tmp_path / "updates" / "PharmaDesk-Update-0.2.0.zip",
        version="0.2.0",
        release_date="2026-12-29",
        release_notes="ملاحظات التحديث",
    )
    install_before = _snapshot_tree(install)
    # ProgramData/workspace data snapshot excluding backups and SQLite WAL/shm
    # implementation files that a read-only snapshot may legitimately refresh.
    data_before = _snapshot_tree(app.paths.data, exclude=("pharmadesk.db-shm",))
    backup_before = list(app.paths.backups.glob(f"{PRE_UPDATE_BACKUP_PREFIX}*"))

    launcher = FakeLauncher()
    snapshots_at_launch: list[dict[str, bytes]] = []
    temp_before = (os.environ.get("TMP"), os.environ.get("TEMP"))

    class ProxyLauncher:
        def __call__(self, helper: Path, args: Any, *, working_dir: Path) -> None:
            snapshots_at_launch.append(
                _snapshot_tree(app.paths.data, exclude=("pharmadesk.db-shm",))
            )
            launcher(helper, args, working_dir=working_dir)

    service = _service(
        app, tmp_path, install_dir=install, staging_root=staging_root, launcher=launcher
    )
    service._launcher = ProxyLauncher()  # type: ignore[attr-defined]

    preview = service.preview(actor, package)
    result = service.apply(
        actor,
        package,
        expected_sha256=preview.package_sha256,
        expected_version="0.2.0",
    )

    # Install files were not touched by the application side (helper not run).
    assert _snapshot_tree(install) == install_before
    assert result.version == "0.2.0"
    assert result.key_id == "update-2026"
    assert result.package_sha256 == preview.package_sha256

    # Pre-update backup created and valid, containing committed pharmacy data.
    assert result.backup_name.startswith("pre-update-0.2.0-")
    assert result.backup_name.endswith(".db")
    backup_path = Path(result.backup_path)
    assert backup_path.parent == app.paths.backups
    assert backup_path.is_file()
    assert list(app.paths.backups.glob(f"{PRE_UPDATE_BACKUP_PREFIX}*")) == [
        *backup_before,
        backup_path,
    ]
    connection = sqlite3.connect(str(backup_path))
    try:
        row = connection.execute(
            "SELECT value_json FROM settings WHERE key = ?", ("pharmacy.name",)
        ).fetchone()
        assert row is not None and "صيدلية التحديث" in str(row[0])
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        connection.close()
    # ProgramData was untouched at launch time (backup is outside data/).
    assert snapshots_at_launch == [data_before]

    # Helper launched from staging outside workspace/ProgramData with exact args.
    assert len(launcher.calls) == 1
    helper, args, working_dir = launcher.calls[0]
    staging_dir = Path(result.staging_dir)
    assert working_dir == staging_dir
    assert helper == staging_dir / "PharmaDeskUpdater.exe"
    assert helper.read_bytes() == (install / "PharmaDeskUpdater.exe").read_bytes()
    assert not is_within(app.paths.root, staging_dir)
    assert not is_within(install, staging_dir)
    staged_zip = staging_dir / "PharmaDesk-Update-0.2.0.zip"
    assert staged_zip.is_file()
    assert staged_zip.read_bytes() == package.read_bytes()
    assert staged_zip.stat().st_size == preview.package_size

    handshake_dir = staging_dir / "handshake"
    assert handshake_dir.is_dir()
    assert args == [
        "--package",
        str(staged_zip),
        "--sha256",
        preview.package_sha256,
        "--version",
        "0.2.0",
        "--install-dir",
        str(install),
        "--parent-pid",
        "4321",
        "--handshake-dir",
        str(handshake_dir),
    ]
    # Staging contains only the update package, helper and the pre-created
    # handshake directory — no DB or settings.
    assert sorted(p.name for p in staging_dir.iterdir()) == [
        "PharmaDesk-Update-0.2.0.zip",
        "PharmaDeskUpdater.exe",
        "handshake",
    ]
    assert list(handshake_dir.iterdir()) == []
    assert not any(
        p.suffix.lower() in {".db", ".ini", ".log", ".json"}
        for p in staging_dir.rglob("*")
        if p.is_file()
    )
    # TMP/TEMP point at the staging folder during launch and are restored after.
    assert launcher.temp_env == [(str(staging_dir), str(staging_dir))]
    assert (os.environ.get("TMP"), os.environ.get("TEMP")) == temp_before

    # Audit trail records the launch and remains valid.
    entries = app.audit.entries(actor, limit=10)
    assert any(
        entry.action == "update.launch" and entry.entity_type == "app_update"
        for entry in entries
    )
    ok, _detail = app.audit.verify(actor)
    assert ok is True


def test_apply_backup_name_collision_gets_suffix_and_fixed_clock_name(
    container: AppContainer, admin: object, tmp_path: Path
) -> None:
    app = _app(container)
    actor = _actor(admin)
    install = _make_install(tmp_path)
    package = signed_update_package(tmp_path / "pkg.zip", version="0.2.0")
    preview = _service(app, tmp_path, install_dir=install).preview(actor, package)
    fixed = FixedClock(
        current=date(2026, 12, 29),
        current_instant=datetime(2026, 12, 29, 10, 11, 12, tzinfo=UTC),
        offset_minutes=120,
    )
    launcher = FakeLauncher()
    service = _service(app, tmp_path, install_dir=install, launcher=launcher, clock=fixed)

    first = service.apply(
        actor,
        package,
        expected_sha256=preview.package_sha256,
        expected_version=preview.new_version,
    )
    second = service.apply(
        actor,
        package,
        expected_sha256=preview.package_sha256,
        expected_version=preview.new_version,
    )
    assert first.backup_name == "pre-update-0.2.0-20261229-121112.db"
    assert second.backup_name == "pre-update-0.2.0-20261229-121112-2.db"
    assert Path(first.backup_path).is_file()
    assert Path(second.backup_path).is_file()
    assert Path(first.backup_path).read_bytes() != b""
    assert len(launcher.calls) == 2
    assert first.staging_dir != second.staging_dir


# --------------------------------------------------------- re-verification rules
def test_apply_rejects_package_changed_after_preview_without_backup_or_launch(
    container: AppContainer, admin: object, tmp_path: Path
) -> None:
    app = _app(container)
    actor = _actor(admin)
    install = _make_install(tmp_path)
    package = signed_update_package(tmp_path / "pkg.zip", version="0.2.0")
    launcher = FakeLauncher()
    service = _service(app, tmp_path, install_dir=install, launcher=launcher)
    preview = service.preview(actor, package)

    # Swap the exact file with a different signed package (same filename).
    signed_update_package(package, version="0.2.1")
    with pytest.raises(AppUpdateVerificationError, match="لا تطابق"):
        service.apply(
            actor,
            package,
            expected_sha256=preview.package_sha256,
            expected_version=preview.new_version,
        )
    assert launcher.calls == []
    assert not list(app.paths.backups.glob(f"{PRE_UPDATE_BACKUP_PREFIX}*"))
    assert not (tmp_path.parent / f"{tmp_path.name}-staging").exists()


def test_apply_rejects_version_mismatch_bad_expected_values_and_downgrade(
    container: AppContainer, admin: object, tmp_path: Path
) -> None:
    app = _app(container)
    actor = _actor(admin)
    install = _make_install(tmp_path)
    launcher = FakeLauncher()
    service = _service(app, tmp_path, install_dir=install, launcher=launcher)
    package = signed_update_package(tmp_path / "pkg.zip", version="0.2.0")
    sha = _sha(package)

    with pytest.raises(ValidationError, match="المتوقعة غير صالحة"):
        service.apply(actor, package, expected_sha256="xyz", expected_version="0.2.0")
    with pytest.raises(ValidationError, match="الإصدار المتوقع"):
        service.apply(actor, package, expected_sha256=sha, expected_version="bad")
    with pytest.raises(ValidationError, match="لا يطابق الإصدار"):
        service.apply(actor, package, expected_sha256=sha, expected_version="0.3.0")

    older = signed_update_package(tmp_path / "older.zip", version="0.0.9")
    with pytest.raises(ValidationError, match="أقدم"):
        service.apply(
            actor,
            older,
            expected_sha256=_sha(older),
            expected_version="0.0.9",
        )
    assert launcher.calls == []
    assert not list(app.paths.backups.glob(f"{PRE_UPDATE_BACKUP_PREFIX}*"))
    assert not (tmp_path.parent / f"{tmp_path.name}-staging").exists()


@pytest.mark.parametrize(
    ("install_kwargs", "match"),
    [
        ({"with_exe": False, "with_helper": True}, "PharmaDesk.exe"),
        ({"with_exe": True, "with_helper": False}, "أداة التحديث غير موجودة"),
    ],
)
def test_apply_requires_installed_executables_before_backup(
    container: AppContainer,
    admin: object,
    tmp_path: Path,
    install_kwargs: dict[str, bool],
    match: str,
) -> None:
    app = _app(container)
    actor = _actor(admin)
    install = _make_install(tmp_path, **install_kwargs)
    launcher = FakeLauncher()
    service = _service(app, tmp_path, install_dir=install, launcher=launcher)
    package = signed_update_package(tmp_path / "pkg.zip")
    with pytest.raises(UpdateError, match=match):
        service.apply(
            actor,
            package,
            expected_sha256=_sha(package),
            expected_version="0.2.0",
        )
    assert launcher.calls == []
    assert not list(app.paths.backups.glob(f"{PRE_UPDATE_BACKUP_PREFIX}*"))


def test_apply_requires_install_dir_and_valid_staging_location(
    container: AppContainer, admin: object, tmp_path: Path
) -> None:
    app = _app(container)
    actor = _actor(admin)
    package = signed_update_package(tmp_path / "pkg.zip")
    sha = _sha(package)

    dev_service = _service(app, tmp_path, install_dir=None)
    with pytest.raises(UpdateError, match="فقط للنسخة المثبتة"):
        dev_service.apply(actor, package, expected_sha256=sha, expected_version="0.2.0")

    missing_install = tmp_path.parent / f"{tmp_path.name}-missing-install"
    service = _service(app, tmp_path, install_dir=missing_install)
    with pytest.raises(UpdateError, match="مجلد تثبيت البرنامج غير موجود"):
        service.apply(actor, package, expected_sha256=sha, expected_version="0.2.0")

    install = _make_install(tmp_path)
    launcher = FakeLauncher()
    inside_workspace = _service(
        app,
        tmp_path,
        install_dir=install,
        staging_root=tmp_path / "staging-inside-workspace",
        launcher=launcher,
    )
    with pytest.raises(UpdateError, match="خارج مجلد بيانات"):
        inside_workspace.apply(actor, package, expected_sha256=sha, expected_version="0.2.0")

    inside_install = _service(
        app,
        tmp_path,
        install_dir=install,
        staging_root=install / "staging-inside-install",
        launcher=launcher,
    )
    with pytest.raises(UpdateError, match="خارج مجلد تثبيت"):
        inside_install.apply(actor, package, expected_sha256=sha, expected_version="0.2.0")

    assert launcher.calls == []
    assert not list(app.paths.backups.glob(f"{PRE_UPDATE_BACKUP_PREFIX}*"))


# ---------------------------------------------------------------- launch errors
def test_launch_failure_cleans_staging_restores_env_and_reports_arabic_error(
    container: AppContainer, admin: object, tmp_path: Path
) -> None:
    app = _app(container)
    actor = _actor(admin)
    install = _make_install(tmp_path)
    staging_root = _staging_root(tmp_path)
    package = signed_update_package(tmp_path / "pkg.zip")
    sha = _sha(package)
    launcher = FakeLauncher(error=OSError("UAC cancelled"))
    service = _service(app, tmp_path, install_dir=install, launcher=launcher)
    temp_before = (os.environ.get("TMP"), os.environ.get("TEMP"))

    with pytest.raises(UpdateLaunchError) as caught:
        service.apply(actor, package, expected_sha256=sha, expected_version="0.2.0")
    message = str(caught.value)
    assert "تعذر بدء أداة التحديث بصلاحيات المسؤول" in message
    assert "UAC cancelled" in message
    assert "لم تُستبدل ملفات البرنامج" in message
    assert caught.value.code == "app_update_launch"

    assert len(launcher.calls) == 1
    staging_dir = launcher.calls[0][2]
    assert not staging_dir.exists()
    assert staging_root.exists()
    assert list(staging_root.iterdir()) == []
    assert (os.environ.get("TMP"), os.environ.get("TEMP")) == temp_before
    # Backup was created before launch and remains valid; install untouched.
    backups = list(app.paths.backups.glob(f"{PRE_UPDATE_BACKUP_PREFIX}0.2.0-*.db"))
    assert len(backups) == 1
    connection = sqlite3.connect(str(backups[0]))
    try:
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        connection.close()
    assert (install / "PharmaDesk.exe").read_bytes() == b"old PharmaDesk"
    assert not any(entry.action == "update.launch" for entry in app.audit.entries(actor))


def test_apply_succeeds_with_injected_helper_path(
    container: AppContainer, admin: object, tmp_path: Path
) -> None:
    app = _app(container)
    actor = _actor(admin)
    install = _make_install(tmp_path, with_helper=False)
    helper = tmp_path / "external-helper.exe"
    helper.write_bytes(b"helper outside install")
    launcher = FakeLauncher()
    service = _service(
        app,
        tmp_path,
        install_dir=install,
        launcher=launcher,
        helper_path=helper,
    )
    package = signed_update_package(tmp_path / "pkg.zip")
    result = service.apply(
        actor,
        package,
        expected_sha256=compute_package_sha256(package),
        expected_version="0.2.0",
    )
    assert launcher.calls[0][0].read_bytes() == b"helper outside install"
    assert Path(result.staging_dir).is_dir()


def test_container_wires_update_service_with_embedded_version(
    container: AppContainer, tmp_path: Path
) -> None:
    app = _app(container)
    service = app.updates
    assert isinstance(service, UpdateService)
    assert service.app_version == APP_VERSION == "0.1.0"
    assert service.staging_root.name == "updates"
    assert not is_within(app.paths.root, service.staging_root)
    assert service.staging_root.resolve() != app.paths.backups.resolve()
