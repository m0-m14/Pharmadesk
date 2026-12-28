"""Backup creation, verification, tamper rejection and guarded restore."""

from __future__ import annotations

import shutil
import zipfile
from pathlib import Path

import pytest
from tests.support import add_product

from pharmadesk.application.backup_service import BackupService
from pharmadesk.application.errors import ValidationError
from pharmadesk.application.permissions import Actor
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.bootstrap.paths import WorkspacePaths
from pharmadesk.infrastructure.persistence.session import CURRENT_SCHEMA_VERSION


def test_backup_is_created_and_verified(
    container: AppContainer, admin: Actor, workspace: WorkspacePaths
) -> None:
    add_product(container, admin)
    info = container.backup.create_backup(admin, note="نسخة اختبار")
    path = Path(info.path)
    assert path.exists()
    assert path.name.endswith(".pdbk.zip")
    assert info.schema_version == CURRENT_SCHEMA_VERSION
    assert info.sha256
    assert path.parent == workspace.backups

    ok, message = container.backup.verify_backup(path, actor=admin)
    assert ok is True
    assert "سليمة" in message

    listed = container.backup.list_backups(actor=admin)
    assert any(item.file_name == info.file_name and item.verified for item in listed)


def test_corrupted_archive_is_rejected(
    container: AppContainer, admin: Actor, workspace: WorkspacePaths
) -> None:
    add_product(container, admin)
    info = container.backup.create_backup(admin)
    good = Path(info.path)
    broken = workspace.backups / "broken.pdbk.zip"
    with zipfile.ZipFile(good) as source:
        manifest = source.read("manifest.json")
    with zipfile.ZipFile(broken, "w") as target:
        target.writestr("manifest.json", manifest)
        target.writestr("database.sqlite", b"this is not a sqlite database")
    ok, message = container.backup.verify_backup(broken, actor=admin)
    assert ok is False
    assert message


def test_tampered_database_bytes_are_rejected(
    container: AppContainer, admin: Actor, workspace: WorkspacePaths
) -> None:
    add_product(container, admin)
    info = container.backup.create_backup(admin)
    good = Path(info.path)
    tampered = workspace.backups / "tampered.pdbk.zip"
    with zipfile.ZipFile(good) as source:
        manifest = source.read("manifest.json")
        database = source.read("database.sqlite")
    with zipfile.ZipFile(tampered, "w") as target:
        target.writestr("manifest.json", manifest)
        target.writestr("database.sqlite", database[:-100])
    ok, _message = container.backup.verify_backup(tampered, actor=admin)
    assert ok is False


def test_restore_rolls_the_database_back(
    container: AppContainer, admin: Actor, workspace: WorkspacePaths
) -> None:
    add_product(container, admin, name="دواء أول", barcode="111222")
    backup = container.backup.create_backup(admin, note="قبل الإضافة")
    add_product(container, admin, name="دواء ثانٍ", barcode="333444")
    assert len(container.catalog.search_products(actor=admin)) == 2

    with pytest.raises(ValidationError):
        container.backup.restore_backup(admin, backup.path, confirmation="نعم")

    message = container.backup.restore_backup(admin, backup.path, confirmation="استعادة")
    assert "تمت استعادة" in message
    products = container.catalog.search_products(actor=admin)
    assert [product.name_ar for product in products] == ["دواء أول"]
    assert any(item.kind == "pre_restore" for item in container.backup.list_backups(actor=admin))
    # The restored database still serves live queries.
    assert container.catalog.find_by_barcode("111222", actor=admin).product_name == "دواء أول"


def test_restore_outside_backup_folder_is_rejected(
    container: AppContainer, admin: Actor, workspace: WorkspacePaths
) -> None:
    add_product(container, admin)
    info = container.backup.create_backup(admin)
    outside = workspace.exports / "copy.pdbk.zip"
    shutil.copy2(info.path, outside)
    with pytest.raises(ValidationError):
        container.backup.restore_backup(admin, outside, confirmation="استعادة")


def test_restore_requires_permission(container: AppContainer, admin: Actor) -> None:
    backup = container.backup.create_backup(admin)
    from tests.support import cashier

    operator = cashier(container, admin)
    with pytest.raises(Exception) as caught:
        container.backup.restore_backup(operator, backup.path, confirmation="استعادة")
    assert "صلاحية" in str(caught.value)
    assert isinstance(container.backup, BackupService)
