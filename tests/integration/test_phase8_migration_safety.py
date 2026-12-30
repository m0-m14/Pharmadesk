"""Phase 8: migration safety on realistic v4 data and failure at every stage.

The real pharmacy database is never opened.  These tests build a schema-v4 file
from the current schema (v4 is v6 minus the additive v5/v6 columns), seed it
through the real services, then prove that:

* the whole v4 -> v5 -> v6 chain is one transaction;
* a failure at v5, at v6 or in the final integrity check leaves the database at
  v4 with every row, constraint, index and relationship intact;
* the pre-migration archive is verified and can restore the original file;
* a v4 archive can be restored and auto-upgraded by the same verified path.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from tests.support import (
    add_customer,
    add_product,
    add_supplier,
    drop_return_reversal_schema,
    make_ean13,
    open_shift,
    stock_in,
)

from pharmadesk.application.backup_service import (
    create_verified_backup_file,
    verify_backup_archive,
)
from pharmadesk.application.permissions import Actor
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.bootstrap.paths import WorkspacePaths
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.infrastructure.persistence.migrations import (
    MigrationError,
    migrate_if_needed,
    read_schema_version,
)
from pharmadesk.infrastructure.persistence.session import Database

SEARCH_COLUMNS = (
    "search_name_ar",
    "search_name_en",
    "search_scientific",
    "search_code",
)


def _database_path(workspace: WorkspacePaths) -> Path:
    return workspace.data / "pharmadesk.db"


def _column_names(path: Path, table: str) -> set[str]:
    connection = sqlite3.connect(str(path))
    try:
        return {str(row[1]) for row in connection.execute(f"PRAGMA table_info({table})")}
    finally:
        connection.close()


def _downgrade_to_v4(path: Path) -> None:
    """Turn a fresh v10 file into the exact v4 structure without touching data."""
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
        for column in SEARCH_COLUMNS:
            connection.execute(f"ALTER TABLE products DROP COLUMN {column}")
        connection.execute("ALTER TABLE suppliers DROP COLUMN lead_time_days")
        connection.execute("DROP INDEX IF EXISTS ux_purchase_invoices_idempotency")
        connection.execute("ALTER TABLE purchase_invoices DROP COLUMN idempotency_key")
        connection.execute("ALTER TABLE purchase_invoices DROP COLUMN request_fingerprint")
        connection.execute("UPDATE app_meta SET value = '4' WHERE key = 'schema_version'")
        connection.commit()
    finally:
        connection.close()


def _scalar(path: Path, sql: str) -> object:
    connection = sqlite3.connect(str(path))
    try:
        row = connection.execute(sql).fetchone()
        assert row is not None
        return row[0]
    finally:
        connection.close()


def _foreign_key_violations(path: Path) -> list[tuple[object, ...]]:
    connection = sqlite3.connect(str(path))
    try:
        return list(connection.execute("PRAGMA foreign_key_check").fetchall())
    finally:
        connection.close()


def _seed_v4_data(app: AppContainer, actor: Actor) -> dict[str, object]:
    supplier_id = add_supplier(app, actor, name="مورد الترقية")
    product_id = add_product(
        app,
        actor,
        name="أموكسيسيلين 500 مجم",
        barcode=make_ean13("628000000001"),
        price="25.00",
        min_stock="5",
    )
    stock_in(
        app,
        actor,
        product_id,
        qty="10",
        batch_no="MIG-1",
        expiry_date="2030-12-31",
        cost="10.00",
        supplier_id=supplier_id,
    )
    stock_in(
        app,
        actor,
        product_id,
        qty="20",
        batch_no="MIG-2",
        expiry_date="2031-12-31",
        cost="10.00",
        supplier_id=supplier_id,
    )
    shift_id = open_shift(app, actor, opening_float="500")
    cash_cart = app.pos.new_cart()
    app.pos.scan(actor, cash_cart, make_ean13("628000000001"), Quantity("2"))
    cash_sale = app.sales.post_sale(actor, cash_cart, payment_type="cash", tendered=Money("100"))
    customer_id = add_customer(app, actor, name="عميل الترقية", credit_limit="1000")
    credit_cart = app.pos.new_cart()
    app.pos.scan(actor, credit_cart, make_ean13("628000000001"), Quantity("1"))
    credit_sale = app.sales.post_sale(
        actor, credit_cart, payment_type="credit", customer_id=customer_id
    )
    return {
        "supplier_id": supplier_id,
        "product_id": product_id,
        "customer_id": customer_id,
        "shift_id": shift_id,
        "cash_sale_id": cash_sale.sale_id,
        "credit_sale_id": credit_sale.sale_id,
    }


def _counts(path: Path) -> dict[str, int]:
    return {
        "products": int(_scalar(path, "SELECT COUNT(*) FROM products")),
        "suppliers": int(_scalar(path, "SELECT COUNT(*) FROM suppliers")),
        "purchases": int(_scalar(path, "SELECT COUNT(*) FROM purchase_invoices")),
        "sales": int(_scalar(path, "SELECT COUNT(*) FROM sales")),
        "sale_lines": int(_scalar(path, "SELECT COUNT(*) FROM sale_items")),
        "batches": int(_scalar(path, "SELECT COUNT(*) FROM batches")),
        "movements": int(_scalar(path, "SELECT COUNT(*) FROM stock_movements")),
        "customers": int(_scalar(path, "SELECT COUNT(*) FROM customers")),
        "ledger": int(_scalar(path, "SELECT COUNT(*) FROM customer_ledger")),
        "audit": int(_scalar(path, "SELECT COUNT(*) FROM audit_log")),
        "backup_log": int(_scalar(path, "SELECT COUNT(*) FROM backup_log")),
    }


def _business_totals(path: Path) -> dict[str, object]:
    return {
        "on_hand": _scalar(path, "SELECT SUM(on_hand_base) FROM products"),
        "sales_total": _scalar(path, "SELECT SUM(total) FROM sales WHERE status = 'posted'"),
        "customer_balance": _scalar(path, "SELECT SUM(balance) FROM customers"),
        "supplier_balance": _scalar(path, "SELECT SUM(balance) FROM suppliers"),
        "batch_qty": _scalar(path, "SELECT SUM(qty_on_hand_base) FROM batches"),
    }


def _prepare_v4(
    container: AppContainer, admin: Actor, workspace: WorkspacePaths
) -> tuple[Path, dict[str, object], dict[str, int], dict[str, object]]:
    seeded = _seed_v4_data(container, admin)
    container.db.close()
    path = _database_path(workspace)
    _downgrade_to_v4(path)
    assert read_schema_version(Database(path)) == 4
    return path, seeded, _counts(path), _business_totals(path)


def _assert_unchanged_v4(
    path: Path,
    *,
    seeded: dict[str, object],
    counts: dict[str, int],
    totals: dict[str, object],
) -> None:
    reopened = Database(path)
    try:
        assert read_schema_version(reopened) == 4
        assert reopened.integrity_check()[0] is True
    finally:
        reopened.close()
    assert _counts(path) == counts
    assert _business_totals(path) == totals
    columns = _column_names(path, "products")
    assert SEARCH_COLUMNS and not (set(SEARCH_COLUMNS) & columns)
    assert "lead_time_days" not in _column_names(path, "suppliers")
    assert _foreign_key_violations(path) == []
    assert seeded["product_id"] == int(_scalar(path, "SELECT MIN(id) FROM products"))


def _assert_migrated_v8(
    path: Path,
    *,
    seeded: dict[str, object],
    counts: dict[str, int],
    totals: dict[str, object],
) -> None:
    columns = _column_names(path, "products")
    assert set(SEARCH_COLUMNS) <= columns
    assert "lead_time_days" in _column_names(path, "suppliers")
    assert "idempotency_key" in _column_names(path, "purchase_invoices")
    assert "request_fingerprint" in _column_names(path, "purchase_invoices")
    assert {"reversed_at", "reversed_by", "reversal_reason"} <= _column_names(path, "sale_returns")
    assert {"reversed_at", "reversed_by", "reversal_reason"} <= _column_names(
        path, "purchase_returns"
    )
    assert {"catalog_source", "trade_status", "catalog_global_code"} <= _column_names(
        path, "products"
    )
    assert {"catalog_key", "catalog_source", "catalog_sequence"} <= _column_names(
        path, "manufacturers"
    )
    assert "tax_category" in _column_names(path, "products")
    assert {"tax_category", "tax_rate_bp"} <= _column_names(path, "sale_items")
    assert "taxable_total" in _column_names(path, "sales")
    assert "tax_total" in _column_names(path, "sale_returns")
    assert "tax_amount" in _column_names(path, "sale_return_items")
    assert "sale_return_id" in _column_names(path, "payments")
    assert {"supplier_id", "product_id", "best_discount_bp"} <= _column_names(
        path, "supplier_product_offers"
    )
    assert read_schema_version(Database(path)) == 14
    assert _foreign_key_violations(path) == []
    after = _counts(path)
    assert after["products"] == counts["products"]
    assert after["sales"] == counts["sales"]
    assert after["sale_lines"] == counts["sale_lines"]
    assert after["batches"] == counts["batches"]
    assert after["movements"] == counts["movements"]
    assert after["audit"] == counts["audit"] + 10  # one audit row per applied step
    assert after["backup_log"] == counts["backup_log"] + 1
    assert _business_totals(path) == totals
    assert _scalar(path, "SELECT COUNT(*) FROM catalog_state WHERE id = 1") == 1
    assert _scalar(path, "SELECT last_sequence FROM catalog_state WHERE id = 1") == 0
    assert _scalar(path, "SELECT COUNT(*) FROM catalog_applied_packages") == 0
    product = seeded["product_id"]
    assert _scalar(path, f"SELECT search_name_ar FROM products WHERE id = {product}") == (
        "اموكسيسيلين 500 مجم"
    )
    assert _scalar(path, f"SELECT search_scientific FROM products WHERE id = {product}") == (
        "paracetamol"
    )


def test_v4_to_v8_preserves_real_rows_constraints_and_backfills_search_keys(
    container: AppContainer, admin: Actor, workspace: WorkspacePaths
) -> None:
    path, seeded, counts, totals = _prepare_v4(container, admin, workspace)
    backup_dir = workspace.backups

    upgraded = Database(path)
    try:
        result = migrate_if_needed(upgraded, backup_dir)
        assert result is not None
        assert result.from_version == 4
        assert result.to_version == 14
        assert result.applied_versions == (5, 6, 7, 8, 9, 10, 11, 12, 13, 14)
        assert upgraded.integrity_check()[0] is True
    finally:
        upgraded.close()

    _assert_migrated_v8(path, seeded=seeded, counts=counts, totals=totals)

    archives = sorted(backup_dir.glob("*.pdbk.zip"))
    assert len(archives) == 1
    ok, message, manifest = verify_backup_archive(archives[0], backup_dir)
    assert ok is True, message
    assert manifest["schema_version"] == 4
    assert manifest["kind"] == "pre_migration"


@pytest.mark.parametrize("fail_at", [5, 6, 7, 8, 9, 10, 11, 12, 13, 14])
def test_failure_at_any_step_rolls_the_whole_chain_back_to_v4(
    container: AppContainer,
    admin: Actor,
    workspace: WorkspacePaths,
    fail_at: int,
) -> None:
    path, seeded, counts, totals = _prepare_v4(container, admin, workspace)

    def _boom(target: int) -> None:
        if target == fail_at:
            raise RuntimeError(f"simulated crash at v{target}")

    failing = Database(path)
    try:
        with pytest.raises(RuntimeError, match=f"v{fail_at}"):
            migrate_if_needed(failing, workspace.backups, fault_hook=_boom)
    finally:
        failing.close()

    _assert_unchanged_v4(path, seeded=seeded, counts=counts, totals=totals)
    archives = sorted(workspace.backups.glob("*.pdbk.zip"))
    assert archives, "the pre-migration archive must exist even when the upgrade fails"
    ok, message, manifest = verify_backup_archive(archives[0], workspace.backups)
    assert ok is True, message
    assert manifest["schema_version"] == 4

    retried = Database(path)
    try:
        result = migrate_if_needed(retried, workspace.backups)
        assert result is not None and result.to_version == 14
    finally:
        retried.close()
    _assert_migrated_v8(path, seeded=seeded, counts=counts, totals=totals)


def test_integrity_probe_failure_at_final_step_keeps_v4(
    container: AppContainer, admin: Actor, workspace: WorkspacePaths
) -> None:
    path, seeded, counts, totals = _prepare_v4(container, admin, workspace)

    failing = Database(path)
    try:
        with pytest.raises(MigrationError, match="داخل الترقية"):
            migrate_if_needed(
                failing,
                workspace.backups,
                integrity_probe=lambda target: (
                    "database disk image is malformed" if target == 14 else None
                ),
            )
    finally:
        failing.close()

    _assert_unchanged_v4(path, seeded=seeded, counts=counts, totals=totals)


def test_v1_to_v6_failure_at_intermediate_step_keeps_v1(
    workspace: WorkspacePaths,
) -> None:
    app = AppContainer.create(workspace)
    try:
        admin = app.create_initial_admin(full_name="مدير", username="admin", password="StrongPass1")
        product_id = add_product(app, admin, barcode=make_ean13("628000000002"))
        stock_in(app, admin, product_id, qty="7", batch_no="V1-1")
    finally:
        app.close()
    path = _database_path(workspace)
    from tests.integration.test_schema_migration_v1_v2 import _downgrade_to_v1

    _downgrade_to_v1(path)

    def _boom(target: int) -> None:
        if target == 3:
            raise RuntimeError("simulated crash at v3")

    failing = Database(path)
    try:
        with pytest.raises(RuntimeError, match="v3"):
            migrate_if_needed(failing, workspace.backups, fault_hook=_boom)
    finally:
        failing.close()

    reopened = Database(path)
    try:
        assert read_schema_version(reopened) == 1
        assert reopened.integrity_check()[0] is True
    finally:
        reopened.close()
    assert Quantity.from_storage(
        int(_scalar(path, "SELECT SUM(qty_on_hand_base) FROM batches"))
    ) == Quantity("7")
    assert _scalar(path, "SELECT COUNT(*) FROM products") == 1
    assert _foreign_key_violations(path) == []
    # No stocktake table, no v4/v5/v6 columns: the file is still a faithful v1.
    tables = {
        str(row[0])
        for row in sqlite3.connect(str(path)).execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )
    }
    assert "stocktake_sessions" not in tables
    assert not ({"route", "search_name_ar"} & _column_names(path, "products"))


def test_v4_archive_can_be_restored_and_auto_upgraded(
    container: AppContainer, admin: Actor, workspace: WorkspacePaths
) -> None:
    path, seeded, _counts, totals = _prepare_v4(container, admin, workspace)

    v4 = Database(path)
    try:
        archive = create_verified_backup_file(
            v4, workspace.backups, note="نسخة v4 للاستعادة", kind="manual"
        )
        assert archive.schema_version == 4
    finally:
        v4.close()

    restored = AppContainer.create(workspace)
    try:
        message = restored.backup.restore_backup(admin, archive.path, confirmation="استعادة")
        assert "تمت استعادة" in message
        assert restored.db.schema_version() == 14
        product = restored.catalog.get_product(int(seeded["product_id"]), actor=admin)
        assert product.on_hand == Quantity("27")
        assert product.name_ar == "أموكسيسيلين 500 مجم"
        sale = restored.sales.get_sale(int(seeded["cash_sale_id"]), actor=admin)
        assert sale.total == Money("50.00")
        assert restored.sales.expected_cash_for_shift(
            int(seeded["shift_id"]), actor=admin
        ) == Money("550.00")
        valid, detail = restored.audit.verify(admin)
        assert valid is True, detail
    finally:
        restored.close()

    # Restoring the v4 archive replayed both migration steps and also appended
    # the restore audit row, so the business data is checked directly here.
    assert read_schema_version(Database(path)) == 14
    assert set(SEARCH_COLUMNS) <= _column_names(path, "products")
    assert "lead_time_days" in _column_names(path, "suppliers")
    assert _foreign_key_violations(path) == []
    assert _business_totals(path) == totals
    assert seeded["product_id"] == int(_scalar(path, "SELECT MIN(id) FROM products"))
