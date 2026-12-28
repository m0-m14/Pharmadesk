"""Integration tests for OD-26 backup retention, external copy and health status."""

from __future__ import annotations

import json
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from pharmadesk.application.backup_service import MANIFEST_NAME
from pharmadesk.application.errors import ValidationError
from pharmadesk.application.permissions import Actor
from pharmadesk.bootstrap.container import AppContainer


def test_external_backup_copy_and_health(
    container: AppContainer, admin: Actor, tmp_path: Path
) -> None:
    backup = container.backup.create_backup(admin, note="test")
    ext_dir = tmp_path / "external_usb"

    with pytest.raises(ValidationError):
        container.backup.copy_to_external(admin, backup.path)

    with pytest.raises(ValidationError):
        container.backup.copy_to_external(admin, backup.path, external_dir=container.paths.backups)

    copied = container.backup.copy_to_external(admin, backup.path, external_dir=ext_dir)
    assert copied.is_file()
    assert copied.name == backup.file_name

    container.settings.update(admin, {"backup.external_dir": str(ext_dir)})
    health = container.backup.health_status(admin)
    assert health.backup_count == 1
    assert health.local_overdue is False
    assert health.external_overdue is False


def _write_dated_backup(source: Path, dest: Path, created_at: str, kind: str = "manual") -> Path:
    with zipfile.ZipFile(source, "r") as zin, zipfile.ZipFile(dest, "w") as zout:
        for name in zin.namelist():
            if name == MANIFEST_NAME:
                manifest = json.loads(zin.read(name).decode("utf-8"))
                manifest["created_at"] = created_at
                manifest["kind"] = kind
                zout.writestr(name, json.dumps(manifest))
            else:
                zout.writestr(name, zin.read(name))
    return dest


def test_retention_keeps_daily_monthly_minimum_and_pre_restore(
    container: AppContainer, admin: Actor
) -> None:
    base = container.backup.create_backup(admin, note="base")
    source = Path(base.path)
    now = datetime.now(UTC)

    old_day = now - timedelta(days=400)
    for i in range(6):
        stamp = (old_day + timedelta(minutes=i)).isoformat()
        _write_dated_backup(
            source, container.paths.backups / f"old-{i}.pdbk.zip", stamp, kind="manual"
        )
    _write_dated_backup(
        source,
        container.paths.backups / "prerestore-old.pdbk.zip",
        (now - timedelta(days=500)).isoformat(),
        kind="pre_restore",
    )

    dry = container.backup.apply_retention(
        admin, keep_daily=30, keep_monthly=12, keep_minimum=1, dry_run=True
    )
    assert dry.blocked_reason == ""
    assert dry.skipped_pre_restore == 1
    assert len(dry.deleted) == 6
    assert (container.paths.backups / "old-0.pdbk.zip").exists()

    report = container.backup.apply_retention(
        admin, keep_daily=30, keep_monthly=12, keep_minimum=1, dry_run=False
    )
    assert len(report.deleted) == 6
    assert (container.paths.backups / "prerestore-old.pdbk.zip").exists()
    assert source.exists()


def test_retention_disabled_when_zero(container: AppContainer, admin: Actor) -> None:
    container.backup.create_backup(admin)
    report = container.backup.apply_retention(admin, keep_daily=0, keep_monthly=0)
    assert report.blocked_reason != ""
    assert report.deleted == ()
