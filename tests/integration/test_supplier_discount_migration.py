"""Schema v13 -> v14: supplier_product_offers table and purchase backfill."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from sqlalchemy import select
from tests.support import add_product, add_supplier

from pharmadesk.application.backup_service import verify_backup_archive
from pharmadesk.application.dto import PurchaseLineInput
from pharmadesk.application.permissions import Actor
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.bootstrap.paths import WorkspacePaths
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.infrastructure.persistence.migrations import (
    migrate_if_needed,
    read_schema_version,
)
from pharmadesk.infrastructure.persistence.models import SupplierProductOffer
from pharmadesk.infrastructure.persistence.session import Database

OFFER_COLUMNS = {
    "id",
    "uid",
    "supplier_id",
    "product_id",
    "best_discount_bp",
    "last_discount_bp",
    "lowest_unit_cost_base",
    "last_unit_cost_base",
    "last_purchase_date",
    "last_purchase_invoice_id",
    "source",
    "notes",
    "updated_by",
    "updated_at",
    "created_at",
}


def _database_path(workspace: WorkspacePaths) -> Path:
    return workspace.data / "pharmadesk.db"


def _scalar(path: Path, sql: str) -> object:
    connection = sqlite3.connect(str(path))
    try:
        row = connection.execute(sql).fetchone()
        assert row is not None
        return row[0]
    finally:
        connection.close()


def _column_names(path: Path, table: str) -> set[str]:
    connection = sqlite3.connect(str(path))
    try:
        return {str(row[1]) for row in connection.execute(f"PRAGMA table_info({table})")}
    finally:
        connection.close()


def _table_names(path: Path) -> set[str]:
    connection = sqlite3.connect(str(path))
    try:
        return {
            str(row[0])
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
    finally:
        connection.close()


def _index_names(path: Path) -> set[str]:
    connection = sqlite3.connect(str(path))
    try:
        return {
            str(row[0])
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'index'")
        }
    finally:
        connection.close()


def _foreign_key_violations(path: Path) -> list[tuple[object, ...]]:
    connection = sqlite3.connect(str(path))
    try:
        return list(connection.execute("PRAGMA foreign_key_check").fetchall())
    finally:
        connection.close()


def _unit_id(app: AppContainer, actor: Actor, product_id: int) -> int:
    detail = app.catalog.get_product(product_id, actor=actor)
    return next(unit.id for unit in detail.units if unit.is_default_purchase)


def _seed_purchases(app: AppContainer, actor: Actor) -> dict[str, int]:
    supplier_a = add_supplier(app, actor, name="مورد ترقية العروض أ")
    supplier_b = add_supplier(app, actor, name="مورد ترقية العروض ب")
    product_one = add_product(app, actor, name="صنف ترقية أول", barcode="930001")
    product_two = add_product(app, actor, name="صنف ترقية ثاني", barcode="930002")
    unit_one = _unit_id(app, actor, product_one)
    unit_two = _unit_id(app, actor, product_two)

    # Supplier A, product 1: 20% line discount on 2026-12-01.
    app.purchasing.create_purchase(
        actor,
        supplier_id=supplier_a,
        invoice_date="2026-12-01",
        items=[
            PurchaseLineInput(
                product_id=product_one,
                unit_id=unit_one,
                qty_units=Quantity("10"),
                unit_cost=Money("100.00"),
                batch_no="MIG-1",
                expiry_date="2030-12-31",
                line_discount=Money("200"),
            )
        ],
        auto_post=True,
    )
    # Supplier A, product 1 again on 2026-12-10 at full price.
    app.purchasing.create_purchase(
        actor,
        supplier_id=supplier_a,
        invoice_date="2026-12-10",
        items=[
            PurchaseLineInput(
                product_id=product_one,
                unit_id=unit_one,
                qty_units=Quantity("10"),
                unit_cost=Money("100.00"),
                batch_no="MIG-2",
                expiry_date="2031-12-31",
            )
        ],
        auto_post=True,
    )
    # Supplier B, product 1: 10% invoice discount on 2026-12-05.
    app.purchasing.create_purchase(
        actor,
        supplier_id=supplier_b,
        invoice_date="2026-12-05",
        items=[
            PurchaseLineInput(
                product_id=product_one,
                unit_id=unit_one,
                qty_units=Quantity("10"),
                unit_cost=Money("100.00"),
                batch_no="MIG-3",
                expiry_date="2032-12-31",
            )
        ],
        discount_total=Money("100"),
        auto_post=True,
    )
    # Supplier A, product 2 with no discount.
    app.purchasing.create_purchase(
        actor,
        supplier_id=supplier_a,
        invoice_date="2026-12-03",
        items=[
            PurchaseLineInput(
                product_id=product_two,
                unit_id=unit_two,
                qty_units=Quantity("5"),
                unit_cost=Money("20.00"),
                batch_no="MIG-4",
                expiry_date="2033-12-31",
            )
        ],
        auto_post=True,
    )
    # A draft invoice must not contribute any offer during the backfill.
    app.purchasing.create_purchase(
        actor,
        supplier_id=supplier_b,
        invoice_date="2026-12-11",
        items=[
            PurchaseLineInput(
                product_id=product_two,
                unit_id=unit_two,
                qty_units=Quantity("7"),
                unit_cost=Money("20.00"),
                batch_no="MIG-DRAFT",
                expiry_date="2033-12-31",
            )
        ],
        auto_post=False,
    )
    return {
        "supplier_a": supplier_a,
        "supplier_b": supplier_b,
        "product_one": product_one,
        "product_two": product_two,
    }


def _reset_to_v13(path: Path, *, drop_table: bool) -> None:
    connection = sqlite3.connect(str(path))
    try:
        connection.execute("PRAGMA foreign_keys = OFF")
        if drop_table:
            connection.execute("DROP TABLE IF EXISTS supplier_product_offers")
        connection.execute("UPDATE app_meta SET value = '13' WHERE key = 'schema_version'")
        connection.commit()
    finally:
        connection.close()


def test_v13_to_v14_backfills_offers_from_posted_purchases(
    container: object, admin: object, workspace: object
) -> None:
    assert isinstance(container, AppContainer)
    assert isinstance(admin, Actor)
    assert isinstance(workspace, WorkspacePaths)
    seeded = _seed_purchases(container, admin)
    container.db.close()
    path = _database_path(workspace)
    _reset_to_v13(path, drop_table=True)
    assert read_schema_version(Database(path)) == 13
    assert "supplier_product_offers" not in _table_names(path)
    audit_count_before = int(_scalar(path, "SELECT COUNT(*) FROM audit_log"))
    backup_count_before = int(_scalar(path, "SELECT COUNT(*) FROM backup_log"))
    invoices_before = int(_scalar(path, "SELECT COUNT(*) FROM purchase_invoices"))
    items_before = int(_scalar(path, "SELECT COUNT(*) FROM purchase_items"))

    upgraded = Database(path)
    try:
        result = migrate_if_needed(upgraded, workspace.backups)
        assert result is not None
        assert result.from_version == 13
        assert result.to_version == 14
        assert result.applied_versions == (14,)
        assert upgraded.schema_version() == 14
        assert upgraded.integrity_check()[0] is True
        assert migrate_if_needed(upgraded, workspace.backups) is None
        with upgraded.read() as session:
            offers = {
                (row.supplier_id, row.product_id): row
                for row in session.scalars(select(SupplierProductOffer)).all()
            }
            assert set(offers) == {
                (seeded["supplier_a"], seeded["product_one"]),
                (seeded["supplier_b"], seeded["product_one"]),
                (seeded["supplier_a"], seeded["product_two"]),
            }
            a_one = offers[(seeded["supplier_a"], seeded["product_one"])]
            assert a_one.best_discount_bp == 2000
            assert a_one.last_discount_bp == 0
            assert a_one.lowest_unit_cost_base == Money("80")
            assert a_one.last_unit_cost_base == Money("100")
            assert a_one.last_purchase_date == "2026-12-10"
            assert a_one.source == "purchase"
            assert a_one.last_purchase_invoice_id is not None
            b_one = offers[(seeded["supplier_b"], seeded["product_one"])]
            assert b_one.best_discount_bp == 1000
            assert b_one.last_discount_bp == 1000
            assert b_one.lowest_unit_cost_base == Money("90")
            assert b_one.last_unit_cost_base == Money("90")
            assert b_one.last_purchase_date == "2026-12-05"
            assert b_one.source == "purchase"
            a_two = offers[(seeded["supplier_a"], seeded["product_two"])]
            assert a_two.best_discount_bp == 0
            assert a_two.last_discount_bp == 0
            assert a_two.lowest_unit_cost_base == Money("20")
            assert a_two.last_purchase_date == "2026-12-03"
            assert a_two.source == "purchase"
    finally:
        upgraded.close()

    assert _column_names(path, "supplier_product_offers") >= OFFER_COLUMNS
    assert {
        "ix_supplier_product_offers_product_discount",
        "ix_supplier_product_offers_supplier_id",
    } <= _index_names(path)
    assert _foreign_key_violations(path) == []
    assert int(_scalar(path, "SELECT COUNT(*) FROM supplier_product_offers")) == 3
    assert int(_scalar(path, "SELECT COUNT(*) FROM purchase_invoices")) == invoices_before
    assert int(_scalar(path, "SELECT COUNT(*) FROM purchase_items")) == items_before
    assert int(_scalar(path, "SELECT COUNT(*) FROM audit_log")) == audit_count_before + 1
    assert int(_scalar(path, "SELECT COUNT(*) FROM backup_log")) == backup_count_before + 1
    connection = sqlite3.connect(str(path))
    try:
        latest_audit = connection.execute(
            "SELECT action, entity_type, entity_uid FROM audit_log ORDER BY id DESC LIMIT 1"
        ).fetchone()
        latest_backup = connection.execute(
            "SELECT kind, schema_version FROM backup_log ORDER BY id DESC LIMIT 1"
        ).fetchone()
    finally:
        connection.close()
    assert latest_audit == ("schema.migrate", "schema", "v13-v14")
    assert latest_backup == ("pre_migration", 13)
    archives = sorted(workspace.backups.glob("*.pdbk.zip"))
    assert len(archives) == 1
    ok, message, manifest = verify_backup_archive(archives[0], workspace.backups)
    assert ok is True, message
    assert manifest["schema_version"] == 13
    assert manifest["kind"] == "pre_migration"


def test_v13_to_v14_backfill_merges_existing_offer_rows(
    container: object, admin: object, workspace: object
) -> None:
    assert isinstance(container, AppContainer)
    assert isinstance(admin, Actor)
    assert isinstance(workspace, WorkspacePaths)
    seeded = _seed_purchases(container, admin)
    container.db.close()
    path = _database_path(workspace)
    # The table already exists from the freshly-created v14 database, so
    # populate it with deliberately different values for two pairs and reset
    # only the recorded schema version.
    _reset_to_v13(path, drop_table=False)
    with Database(path).transaction() as session:
        for offer in session.scalars(select(SupplierProductOffer)).all():
            key = (offer.supplier_id, offer.product_id)
            if key == (seeded["supplier_a"], seeded["product_one"]):
                offer.best_discount_bp = 5000
                offer.last_discount_bp = 4000
                offer.lowest_unit_cost_base = Money("70")
                offer.last_unit_cost_base = Money("70")
                offer.last_purchase_date = "2026-12-20"
                offer.source = "manual"
                offer.notes = "عرض يدوي محفوظ"
            elif key == (seeded["supplier_b"], seeded["product_one"]):
                offer.best_discount_bp = 500
                offer.last_discount_bp = 500
                offer.lowest_unit_cost_base = Money("95")
                offer.last_unit_cost_base = Money("95")
                offer.last_purchase_date = "2026-12-01"
                offer.source = "manual"
    connection = sqlite3.connect(str(path))
    try:
        before_rows = connection.execute(
            "SELECT id, uid, supplier_id, product_id, best_discount_bp, "
            "last_discount_bp, lowest_unit_cost_base, last_unit_cost_base, "
            "last_purchase_date, source, notes FROM supplier_product_offers "
            "ORDER BY id"
        ).fetchall()
    finally:
        connection.close()
    assert len(before_rows) == 3
    audit_count_before = int(_scalar(path, "SELECT COUNT(*) FROM audit_log"))
    backup_count_before = int(_scalar(path, "SELECT COUNT(*) FROM backup_log"))

    upgraded = Database(path)
    try:
        result = migrate_if_needed(upgraded, workspace.backups)
        assert result is not None
        assert result.from_version == 13
        assert result.to_version == 14
        assert result.applied_versions == (14,)
        assert upgraded.schema_version() == 14
        assert upgraded.integrity_check()[0] is True
        assert migrate_if_needed(upgraded, workspace.backups) is None
        with upgraded.read() as session:
            offers = {
                (row.supplier_id, row.product_id): row
                for row in session.scalars(select(SupplierProductOffer)).all()
            }
            assert len(offers) == 3
            a_one = offers[(seeded["supplier_a"], seeded["product_one"])]
            first_row = next(
                row
                for row in before_rows
                if (row[2], row[3])
                == (seeded["supplier_a"], seeded["product_one"])
            )
            assert (a_one.id, a_one.uid) == (first_row[0], first_row[1])
            assert a_one.best_discount_bp == 5000
            assert a_one.last_discount_bp == 4000
            assert a_one.lowest_unit_cost_base == Money("70")
            assert a_one.last_unit_cost_base == Money("70")
            assert a_one.last_purchase_date == "2026-12-20"
            assert a_one.source == "manual"
            assert a_one.notes == "عرض يدوي محفوظ"
            b_one = offers[(seeded["supplier_b"], seeded["product_one"])]
            assert b_one.best_discount_bp == 1000
            assert b_one.last_discount_bp == 1000
            assert b_one.lowest_unit_cost_base == Money("90")
            assert b_one.last_unit_cost_base == Money("90")
            assert b_one.last_purchase_date == "2026-12-05"
    finally:
        upgraded.close()

    assert int(_scalar(path, "SELECT COUNT(*) FROM supplier_product_offers")) == 3
    assert _foreign_key_violations(path) == []
    assert int(_scalar(path, "SELECT COUNT(*) FROM audit_log")) == audit_count_before + 1
    assert int(_scalar(path, "SELECT COUNT(*) FROM backup_log")) == backup_count_before + 1


def test_v14_migration_failure_rolls_back_to_v13(
    container: object, admin: object, workspace: object
) -> None:
    assert isinstance(container, AppContainer)
    assert isinstance(admin, Actor)
    assert isinstance(workspace, WorkspacePaths)
    _seed_purchases(container, admin)
    container.db.close()
    path = _database_path(workspace)
    _reset_to_v13(path, drop_table=True)
    invoices_before = int(_scalar(path, "SELECT COUNT(*) FROM purchase_invoices"))

    def _boom(target: int) -> None:
        if target == 14:
            raise RuntimeError("simulated crash at v14")

    failing = Database(path)
    try:
        with pytest.raises(RuntimeError, match="v14"):
            migrate_if_needed(failing, workspace.backups, fault_hook=_boom)
    finally:
        failing.close()

    reopened = Database(path)
    try:
        assert read_schema_version(reopened) == 13
        assert reopened.integrity_check()[0] is True
    finally:
        reopened.close()
    assert "supplier_product_offers" not in _table_names(path)
    assert int(_scalar(path, "SELECT COUNT(*) FROM purchase_invoices")) == invoices_before
    assert _foreign_key_violations(path) == []
