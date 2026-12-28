"""Deep backup/restore audit: real operational data and failure safety."""

from __future__ import annotations

import hashlib
import json
import shutil
import zipfile
from pathlib import Path

import pytest
from tests.support import add_customer, add_product, open_shift, stock_in

from pharmadesk.application.backup_service import (
    MANIFEST_NAME,
    BackupError,
    BackupService,
)
from pharmadesk.application.errors import ValidationError
from pharmadesk.application.permissions import Actor
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.bootstrap.paths import WorkspacePaths
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity


def _app(container: object) -> AppContainer:
    assert isinstance(container, AppContainer)
    return container


def _actor(admin: object) -> Actor:
    assert isinstance(admin, Actor)
    return admin


def _seed_day(app: AppContainer, actor: Actor) -> dict[str, object]:
    product_id = add_product(app, actor, barcode="800001", price="50.00")
    stock_in(app, actor, product_id, qty="10", cost="20.00", batch_no="BK-1")
    shift_id = open_shift(app, actor, opening_float="500")

    cash_cart = app.pos.new_cart()
    app.pos.scan(actor, cash_cart, "800001", Quantity("2"))
    cash_sale = app.sales.post_sale(actor, cash_cart, payment_type="cash", tendered=Money("100"))
    customer_id = add_customer(app, actor, name="عميل النسخة", credit_limit="1000")
    credit_cart = app.pos.new_cart()
    app.pos.scan(actor, credit_cart, "800001", Quantity("1"))
    credit_sale = app.sales.post_sale(
        actor, credit_cart, payment_type="credit", customer_id=customer_id
    )
    return {
        "product_id": product_id,
        "shift_id": shift_id,
        "cash_sale_id": cash_sale.sale_id,
        "credit_sale_id": credit_sale.sale_id,
        "customer_id": customer_id,
    }


def test_backup_zip_manifest_and_sha_are_consistent(container: AppContainer, admin: Actor) -> None:
    app = _app(container)
    actor = _actor(admin)
    _seed_day(app, actor)
    info = app.backup.create_backup(actor, note="نسخة بيانات حقيقية")
    path = Path(info.path)

    with zipfile.ZipFile(path) as archive:
        assert set(archive.namelist()) == {MANIFEST_NAME, "database.sqlite"}
        manifest = json.loads(archive.read(MANIFEST_NAME))
        database = archive.read("database.sqlite")

    assert manifest["schema_version"] == info.schema_version
    assert manifest["app_version"] == info.app_version
    assert manifest["sha256"] == hashlib.sha256(database).hexdigest() == info.sha256
    assert manifest["size_bytes"] == len(database)
    assert manifest["note"] == "نسخة بيانات حقيقية"


def test_restore_into_separate_workspace_preserves_all_business_data(
    container: AppContainer,
    admin: Actor,
    workspace: WorkspacePaths,
    tmp_path: Path,
) -> None:
    app = _app(container)
    actor = _actor(admin)
    seeded = _seed_day(app, actor)
    backup = app.backup.create_backup(actor, note="نقل إلى بيئة منفصلة")

    second_paths = WorkspacePaths.development(tmp_path / "second")
    second_paths.ensure_directories()
    copied = second_paths.backups / "imported.pdbk.zip"
    shutil.copy2(backup.path, copied)
    second = AppContainer.create(second_paths)
    try:
        second_admin = second.create_initial_admin(
            full_name="مدير البيئة الثانية", username="admin2", password="StrongPass1"
        )
        message = second.backup.restore_backup(second_admin, copied, confirmation="استعادة")
        assert "تمت استعادة" in message

        product = second.catalog.get_product(int(seeded["product_id"]), actor=admin)
        assert product.on_hand == Quantity("7")
        assert product.name_ar == "باراسيتامول 500 مجم"

        cash_sale = second.sales.get_sale(int(seeded["cash_sale_id"]), actor=admin)
        credit_sale = second.sales.get_sale(int(seeded["credit_sale_id"]), actor=admin)
        assert cash_sale.total == Money("100")
        assert credit_sale.due_total == Money("50")
        assert credit_sale.customer_name == "عميل النسخة"

        customer = next(
            row
            for row in second.customers.list_customers(actor=admin)
            if row.id == seeded["customer_id"]
        )
        assert customer.balance == Money("50")

        shift = second.cash.current_shift(actor=admin)
        assert shift is not None
        assert shift.shift_id == seeded["shift_id"]
        assert second.sales.expected_cash_for_shift(int(seeded["shift_id"]), actor=admin) == Money(
            "600"
        )

        dashboard = second.reports.dashboard(actor=admin)
        assert dashboard.sales_total == Money("150")
        assert dashboard.credit_total == Money("50")
        assert dashboard.customer_debt == Money("50")

        # A pre-restore backup of the target environment must be kept.
        kinds = [item.kind for item in second.backup.list_backups(actor=admin)]
        assert "pre_restore" in kinds
    finally:
        second.close()


def test_corrupt_restore_leaves_current_database_intact(
    container: AppContainer, admin: Actor, workspace: WorkspacePaths
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, name="صنف محفوظ", barcode="810001")
    good = app.backup.create_backup(actor)
    broken = workspace.backups / "broken-restore.pdbk.zip"
    with zipfile.ZipFile(good.path) as source:
        manifest = source.read(MANIFEST_NAME)
    with zipfile.ZipFile(broken, "w") as target:
        target.writestr(MANIFEST_NAME, manifest)
        target.writestr("database.sqlite", b"not a database")

    with pytest.raises(BackupError):
        app.backup.restore_backup(actor, broken, confirmation="استعادة")

    assert app.catalog.get_product(product_id, actor=admin).name_ar == "صنف محفوظ"


def test_missing_archive_is_rejected_and_database_stays_usable(
    container: AppContainer, admin: Actor, workspace: WorkspacePaths
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, name="صنف دائم", barcode="820001")
    missing = workspace.backups / "does-not-exist.pdbk.zip"

    with pytest.raises(ValidationError):
        app.backup.restore_backup(actor, missing, confirmation="استعادة")

    assert app.catalog.get_product(product_id, actor=admin).name_ar == "صنف دائم"


def test_archive_missing_manifest_or_database_is_rejected(
    container: AppContainer, admin: Actor, workspace: WorkspacePaths
) -> None:
    app = _app(container)
    actor = _actor(admin)
    good = app.backup.create_backup(actor)
    with zipfile.ZipFile(good.path) as source:
        manifest = source.read(MANIFEST_NAME)
        database = source.read("database.sqlite")

    no_manifest = workspace.backups / "no-manifest.pdbk.zip"
    with zipfile.ZipFile(no_manifest, "w") as archive:
        archive.writestr("database.sqlite", database)
    assert app.backup.verify_backup(no_manifest, actor=admin)[0] is False

    no_database = workspace.backups / "no-database.pdbk.zip"
    with zipfile.ZipFile(no_database, "w") as archive:
        archive.writestr(MANIFEST_NAME, manifest)
    assert app.backup.verify_backup(no_database, actor=admin)[0] is False

    with pytest.raises(BackupError):
        app.backup.restore_backup(actor, no_manifest, confirmation="استعادة")


def test_restore_is_available_through_backup_service(container: AppContainer, admin: Actor) -> None:
    assert isinstance(container.backup, BackupService)
