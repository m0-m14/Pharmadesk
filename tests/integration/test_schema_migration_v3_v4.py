"""Schema v3 -> v6: drug columns, lead time and derived search keys."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from sqlalchemy import func, select
from tests.support import add_product, drop_return_reversal_schema, stock_in

from pharmadesk.application.backup_service import verify_backup_archive
from pharmadesk.application.permissions import Actor
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.bootstrap.paths import WorkspacePaths
from pharmadesk.domain.quantity import Quantity
from pharmadesk.infrastructure.persistence.migrations import (
    migrate_if_needed,
    read_schema_version,
)
from pharmadesk.infrastructure.persistence.models import Batch, Product, ProductIngredient
from pharmadesk.infrastructure.persistence.session import Database


def _database_path(workspace: WorkspacePaths) -> Path:
    return workspace.data / "pharmadesk.db"


def _downgrade_to_v3(path: Path) -> None:
    connection = sqlite3.connect(str(path))
    try:
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        connection.execute("PRAGMA foreign_keys = OFF")
        drop_return_reversal_schema(connection)
        for table in (
            "supplier_credit_allocations",
            "supplier_credit_operations",
            "supplier_credit_entries",
        ):
            connection.execute(f"DROP TABLE IF EXISTS {table}")
        connection.execute("DROP TABLE IF EXISTS product_ingredients")
        for column in (
            "route",
            "pack_size",
            "atc_code",
            "registration_no",
            "storage_conditions",
            "search_name_ar",
            "search_name_en",
            "search_scientific",
            "search_code",
        ):
            connection.execute(f"ALTER TABLE products DROP COLUMN {column}")
        connection.execute("ALTER TABLE suppliers DROP COLUMN lead_time_days")
        connection.execute("DROP INDEX IF EXISTS ux_purchase_invoices_idempotency")
        connection.execute("ALTER TABLE purchase_invoices DROP COLUMN idempotency_key")
        connection.execute("ALTER TABLE purchase_invoices DROP COLUMN request_fingerprint")
        connection.execute("UPDATE app_meta SET value = '3' WHERE key = 'schema_version'")
        connection.commit()
    finally:
        connection.close()


def _column_names(path: Path, table: str) -> set[str]:
    connection = sqlite3.connect(str(path))
    try:
        rows = connection.execute(f"PRAGMA table_info({table})").fetchall()
        return {str(row[1]) for row in rows}
    finally:
        connection.close()


def test_v3_upgrades_to_v6_preserving_rows(
    container: object, admin: object, workspace: object
) -> None:
    assert isinstance(container, AppContainer)
    assert isinstance(admin, Actor)
    assert isinstance(workspace, WorkspacePaths)
    product_id = add_product(container, admin, name="أموكسيسيلين 500 مجم")
    stock_in(container, admin, product_id, qty="25", batch_no="B-V3")
    container.db.close()

    path = _database_path(workspace)
    _downgrade_to_v3(path)
    before = Database(path)
    try:
        assert read_schema_version(before) == 3
        assert "route" not in _column_names(path, "products")
    finally:
        before.close()

    upgraded = Database(path)
    try:
        result = migrate_if_needed(upgraded, workspace.backups)
        assert result is not None
        assert result.from_version == 3
        assert result.to_version == 14
        assert result.applied_versions == (4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14)
        assert upgraded.schema_version() == 14
        assert upgraded.integrity_check()[0] is True
        with upgraded.read() as session:
            product = session.get(Product, product_id)
            assert product is not None
            assert product.route == "" and product.pack_size == ""
            assert product.search_name_ar == "اموكسيسيلين 500 مجم"
            assert session.scalar(select(func.count(ProductIngredient.id))) == 0
            batch = session.scalar(select(Batch).where(Batch.product_id == product_id))
            assert batch is not None and batch.qty_on_hand_base == Quantity("25")

        backup_path = Path(result.backup_path)
        assert backup_path.exists()
        ok, message, manifest = verify_backup_archive(backup_path, workspace.backups)
        assert ok is True, message
        assert manifest["schema_version"] == 3
    finally:
        upgraded.close()

    assert "route" in _column_names(path, "products")
    assert "normalized_name" in _column_names(path, "product_ingredients")
    assert "lead_time_days" in _column_names(path, "suppliers")
    assert {
        "search_name_ar",
        "search_name_en",
        "search_scientific",
        "search_code",
    } <= _column_names(path, "products")


def test_failed_v4_step_keeps_schema_v3(
    container: object, admin: object, workspace: object
) -> None:
    assert isinstance(container, AppContainer)
    assert isinstance(admin, Actor)
    assert isinstance(workspace, WorkspacePaths)
    add_product(container, admin)
    container.db.close()
    path = _database_path(workspace)
    _downgrade_to_v3(path)

    def _boom(_version: int) -> None:
        raise RuntimeError("simulated v4 failure")

    failing = Database(path)
    try:
        with pytest.raises(RuntimeError):
            migrate_if_needed(failing, workspace.backups, fault_hook=_boom)
    finally:
        failing.close()

    reopened = Database(path)
    try:
        assert read_schema_version(reopened) == 3
        assert "route" not in _column_names(path, "products")
    finally:
        reopened.close()
    connection = sqlite3.connect(str(path))
    try:
        assert connection.execute("SELECT COUNT(*) FROM products").fetchone()[0] == 1
    finally:
        connection.close()
