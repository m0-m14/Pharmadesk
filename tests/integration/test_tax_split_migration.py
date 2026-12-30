"""Schema v11 -> v12: additive tax/split-payment columns and safe backfill."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from tests.support import add_product, drop_tax_split_schema, open_shift, stock_in

from pharmadesk.application.dto import ReturnLineInput
from pharmadesk.application.permissions import Actor
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.bootstrap.paths import WorkspacePaths
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.infrastructure.persistence.migrations import (
    migrate_if_needed,
    read_schema_version,
)
from pharmadesk.infrastructure.persistence.session import Database

V12_COLUMNS = {
    "products": {"tax_category"},
    "sales": {"taxable_total"},
    "sale_items": {"tax_category", "tax_rate_bp"},
    "sale_returns": {"tax_total"},
    "sale_return_items": {"tax_amount"},
    "payments": {"sale_return_id"},
}

V12_ADD_COLUMN_SQL = (
    (
        "ALTER TABLE products ADD COLUMN tax_category "
        "VARCHAR(20) NOT NULL DEFAULT 'exempt'"
    ),
    "ALTER TABLE sales ADD COLUMN taxable_total INTEGER NOT NULL DEFAULT 0",
    (
        "ALTER TABLE sale_items ADD COLUMN tax_category "
        "VARCHAR(20) NOT NULL DEFAULT 'exempt'"
    ),
    "ALTER TABLE sale_items ADD COLUMN tax_rate_bp INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE sale_returns ADD COLUMN tax_total INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE sale_return_items ADD COLUMN tax_amount INTEGER NOT NULL DEFAULT 0",
    (
        "ALTER TABLE payments ADD COLUMN sale_return_id INTEGER "
        "REFERENCES sale_returns (id)"
    ),
)


def _database_path(workspace: WorkspacePaths) -> Path:
    return workspace.data / "pharmadesk.db"


def _column_names(path: Path, table: str) -> set[str]:
    connection = sqlite3.connect(str(path))
    try:
        return {str(row[1]) for row in connection.execute(f"PRAGMA table_info({table})")}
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


def _scalar(path: Path, sql: str) -> object:
    connection = sqlite3.connect(str(path))
    try:
        row = connection.execute(sql).fetchone()
        assert row is not None
        return row[0]
    finally:
        connection.close()


def _rows(path: Path, sql: str) -> list[tuple[object, ...]]:
    connection = sqlite3.connect(str(path))
    try:
        return list(connection.execute(sql).fetchall())
    finally:
        connection.close()


def _downgrade_to_v11(path: Path) -> None:
    connection = sqlite3.connect(str(path))
    try:
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        connection.execute("PRAGMA foreign_keys = OFF")
        drop_tax_split_schema(connection)
        connection.execute("UPDATE app_meta SET value = '11' WHERE key = 'schema_version'")
        connection.commit()
    finally:
        connection.close()


def _seed_v11_business_data(app: AppContainer, actor: Actor) -> dict[str, int]:
    product_id = add_product(
        app,
        actor,
        name="دواء ترقية الضريبة",
        barcode="992001",
        price="25.00",
        min_stock="1",
    )
    stock_in(app, actor, product_id, qty="10", batch_no="V11-1", cost="10.00")
    open_shift(app, actor, opening_float="300")
    cart = app.pos.new_cart()
    app.pos.scan(actor, cart, "992001", Quantity("4"))
    app.pos.set_invoice_discount(actor, cart, Money("10.00"))
    sale = app.sales.post_sale(actor, cart, payment_type="cash", tendered=Money("200.00"))
    sale_line_id = app.sales.get_sale(sale.sale_id, actor=actor).lines[0].id
    return_id = app.sales.return_sale(
        actor,
        sale_id=sale.sale_id,
        lines=[ReturnLineInput(sale_item_id=sale_line_id, qty_units=Quantity("1"))],
        refund_mode="cash",
        reason="مرتجع قبل ترقية v12",
    )
    return {"product_id": product_id, "sale_id": sale.sale_id, "return_id": return_id}


def test_v11_to_v12_adds_tax_columns_and_backfills_taxable_total(
    container: object, admin: object, workspace: object
) -> None:
    assert isinstance(container, AppContainer)
    assert isinstance(admin, Actor)
    assert isinstance(workspace, WorkspacePaths)
    seeded = _seed_v11_business_data(container, admin)
    container.db.close()
    path = _database_path(workspace)
    _downgrade_to_v11(path)
    assert read_schema_version(Database(path)) == 11
    for table, columns in V12_COLUMNS.items():
        assert not (columns & _column_names(path, table))
    assert "ix_payments_sale_return_id" not in _index_names(path)

    snapshots = {
        "sales": _rows(
            path,
            "SELECT id, uid, doc_no, business_date, type, subtotal, line_discount_total, "
            "invoice_discount, tax_total, rounding_adj, total, paid_total, due_total, "
            "payment_status, status FROM sales ORDER BY id",
        ),
        "sale_items": _rows(
            path,
            "SELECT id, sale_id, product_id, qty_base, unit_price, line_discount, "
            "line_tax, line_total, cost_total FROM sale_items ORDER BY id",
        ),
        "products": _rows(
            path,
            "SELECT id, uid, name_ar, retail_price, on_hand_base FROM products ORDER BY id",
        ),
        "payments": _rows(
            path,
            "SELECT id, uid, direction, method, amount, tendered, change_amount, "
            "reference, sale_id, shift_id, ts, user_id FROM payments ORDER BY id",
        ),
        "sale_returns": _rows(
            path,
            "SELECT id, uid, doc_no, sale_id, total, refund_mode, refund_amount, "
            "status FROM sale_returns ORDER BY id",
        ),
        "sale_return_items": _rows(
            path,
            "SELECT id, return_id, sale_item_id, qty_base, refund_amount, disposition "
            "FROM sale_return_items ORDER BY id",
        ),
        "audit_count": int(_scalar(path, "SELECT COUNT(*) FROM audit_log")),
        "backup_count": int(_scalar(path, "SELECT COUNT(*) FROM backup_log")),
    }
    assert len(snapshots["sales"]) == 1  # type: ignore[arg-type]
    assert len(snapshots["sale_items"]) == 1  # type: ignore[arg-type]
    assert len(snapshots["payments"]) == 2  # type: ignore[arg-type]
    assert len(snapshots["sale_returns"]) == 1  # type: ignore[arg-type]
    assert len(snapshots["sale_return_items"]) == 1  # type: ignore[arg-type]

    upgraded = Database(path)
    try:
        result = migrate_if_needed(upgraded, workspace.backups)
        assert result is not None
        assert result.from_version == 11
        assert result.to_version == 14
        assert result.applied_versions == (12, 13, 14)
        assert upgraded.schema_version() == 14
        assert upgraded.integrity_check()[0] is True
        assert migrate_if_needed(upgraded, workspace.backups) is None
    finally:
        upgraded.close()

    for table, columns in V12_COLUMNS.items():
        assert columns <= _column_names(path, table)
    assert "ix_payments_sale_return_id" in _index_names(path)
    assert _foreign_key_violations(path) == []

    assert (
        _rows(
            path,
            "SELECT id, uid, doc_no, business_date, type, subtotal, line_discount_total, "
            "invoice_discount, tax_total, rounding_adj, total, paid_total, due_total, "
            "payment_status, status FROM sales ORDER BY id",
        )
        == snapshots["sales"]
    )
    assert (
        _rows(
            path,
            "SELECT id, sale_id, product_id, qty_base, unit_price, line_discount, "
            "line_tax, line_total, cost_total FROM sale_items ORDER BY id",
        )
        == snapshots["sale_items"]
    )
    assert (
        _rows(
            path,
            "SELECT id, uid, name_ar, retail_price, on_hand_base FROM products ORDER BY id",
        )
        == snapshots["products"]
    )
    assert (
        _rows(
            path,
            "SELECT id, uid, direction, method, amount, tendered, change_amount, "
            "reference, sale_id, shift_id, ts, user_id FROM payments ORDER BY id",
        )
        == snapshots["payments"]
    )
    assert (
        _rows(
            path,
            "SELECT id, uid, doc_no, sale_id, total, refund_mode, refund_amount, "
            "status FROM sale_returns ORDER BY id",
        )
        == snapshots["sale_returns"]
    )
    assert (
        _rows(
            path,
            "SELECT id, return_id, sale_item_id, qty_base, refund_amount, disposition "
            "FROM sale_return_items ORDER BY id",
        )
        == snapshots["sale_return_items"]
    )

    # Backfill: post-v11 sales get taxable_total from their lines, and legacy
    # rows default to exempt / zero tax without touching stored money.
    taxable = _rows(path, "SELECT id, taxable_total FROM sales ORDER BY id")
    assert taxable == [(seeded["sale_id"], Money("100.00").to_storage())]
    assert _rows(path, "SELECT DISTINCT tax_category FROM products") == [("exempt",)]
    assert _rows(path, "SELECT DISTINCT tax_category FROM sale_items") == [("exempt",)]
    assert _rows(path, "SELECT DISTINCT tax_rate_bp FROM sale_items") == [(0,)]
    assert _rows(path, "SELECT DISTINCT tax_total FROM sale_returns") == [(0,)]
    assert _rows(path, "SELECT DISTINCT tax_amount FROM sale_return_items") == [(0,)]
    assert _rows(path, "SELECT sale_return_id FROM payments") == [(None,), (None,)]
    assert int(_scalar(path, "SELECT COUNT(*) FROM audit_log")) == int(snapshots["audit_count"]) + 3
    assert (
        int(_scalar(path, "SELECT COUNT(*) FROM backup_log")) == int(snapshots["backup_count"]) + 1
    )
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
    assert latest_backup == ("pre_migration", 11)


def test_v11_to_v12_is_idempotent_when_v12_columns_and_index_already_exist(
    container: object, admin: object, workspace: object
) -> None:
    assert isinstance(container, AppContainer)
    assert isinstance(admin, Actor)
    assert isinstance(workspace, WorkspacePaths)
    seeded = _seed_v11_business_data(container, admin)
    container.db.close()
    path = _database_path(workspace)
    _downgrade_to_v11(path)
    assert read_schema_version(Database(path)) == 11

    connection = sqlite3.connect(str(path))
    try:
        for statement in V12_ADD_COLUMN_SQL:
            connection.execute(statement)
        connection.execute(
            "CREATE INDEX ix_payments_sale_return_id ON payments (sale_return_id)"
        )
        connection.execute(
            "UPDATE products SET tax_category = 'inclusive' WHERE id = ?",
            (seeded["product_id"],),
        )
        connection.execute(
            "UPDATE sale_items SET tax_category = 'exclusive', tax_rate_bp = 1400"
        )
        connection.execute("UPDATE sale_returns SET tax_total = 500")
        connection.execute("UPDATE sale_return_items SET tax_amount = 700")
        connection.execute(
            "UPDATE payments SET sale_return_id = ? WHERE id = (SELECT MIN(id) FROM payments)",
            (seeded["return_id"],),
        )
        connection.execute("UPDATE sales SET taxable_total = 999")
        connection.commit()
    finally:
        connection.close()

    expected_taxable = int(
        _scalar(
            path,
            "SELECT COALESCE(SUM(line_total), 0) FROM sale_items "
            f"WHERE sale_id = {seeded['sale_id']}",
        )
    )

    upgraded = Database(path)
    try:
        result = migrate_if_needed(upgraded, workspace.backups)
        assert result is not None
        assert result.from_version == 11
        assert result.to_version == 14
        assert result.applied_versions == (12, 13, 14)
        assert upgraded.schema_version() == 14
        assert upgraded.integrity_check()[0] is True
    finally:
        upgraded.close()

    for table, columns in V12_COLUMNS.items():
        assert columns <= _column_names(path, table)
    assert "ix_payments_sale_return_id" in _index_names(path)
    assert _foreign_key_violations(path) == []
    assert _rows(path, "SELECT tax_category FROM products") == [("inclusive",)]
    assert _rows(path, "SELECT tax_category, tax_rate_bp FROM sale_items") == [
        ("exclusive", 1400)
    ]
    assert _rows(path, "SELECT tax_total FROM sale_returns") == [(500,)]
    assert _rows(path, "SELECT tax_amount FROM sale_return_items") == [(700,)]
    assert _rows(path, "SELECT sale_return_id FROM payments ORDER BY id") == [
        (seeded["return_id"],),
        (None,),
    ]
    assert _rows(path, "SELECT id, taxable_total FROM sales ORDER BY id") == [
        (seeded["sale_id"], expected_taxable)
    ]


def test_v11_to_v12_skips_existing_tax_category_and_adds_remaining_columns(
    container: object, admin: object, workspace: object
) -> None:
    assert isinstance(container, AppContainer)
    assert isinstance(admin, Actor)
    assert isinstance(workspace, WorkspacePaths)
    seeded = _seed_v11_business_data(container, admin)
    container.db.close()
    path = _database_path(workspace)
    _downgrade_to_v11(path)

    connection = sqlite3.connect(str(path))
    try:
        connection.execute(V12_ADD_COLUMN_SQL[0])
        connection.execute(
            "UPDATE products SET tax_category = 'legacy-value' WHERE id = ?",
            (seeded["product_id"],),
        )
        connection.commit()
    finally:
        connection.close()

    expected_taxable = int(
        _scalar(
            path,
            "SELECT COALESCE(SUM(line_total), 0) FROM sale_items "
            f"WHERE sale_id = {seeded['sale_id']}",
        )
    )

    upgraded = Database(path)
    try:
        result = migrate_if_needed(upgraded, workspace.backups)
        assert result is not None
        assert result.from_version == 11
        assert result.to_version == 14
        assert result.applied_versions == (12, 13, 14)
        assert upgraded.schema_version() == 14
        assert upgraded.integrity_check()[0] is True
    finally:
        upgraded.close()

    for table, columns in V12_COLUMNS.items():
        assert columns <= _column_names(path, table)
    assert "ix_payments_sale_return_id" in _index_names(path)
    assert _foreign_key_violations(path) == []
    assert _rows(path, "SELECT tax_category FROM products") == [("exempt",)]
    assert _rows(path, "SELECT tax_category, tax_rate_bp FROM sale_items") == [
        ("exempt", 0)
    ]
    assert _rows(path, "SELECT id, taxable_total FROM sales ORDER BY id") == [
        (seeded["sale_id"], expected_taxable)
    ]
    assert _rows(path, "SELECT sale_return_id FROM payments ORDER BY id") == [
        (None,),
        (None,),
    ]
