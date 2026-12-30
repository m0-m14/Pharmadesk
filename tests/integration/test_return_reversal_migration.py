"""Schema v9 -> latest: reversal audit columns, status indexes and catalog sync."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from tests.support import (
    add_customer,
    add_product,
    add_supplier,
    drop_return_reversal_schema,
    open_shift,
    stock_in,
)

from pharmadesk.application.backup_service import verify_backup_archive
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

REVERSAL_COLUMNS = ("reversed_at", "reversed_by", "reversal_reason")
RETURN_TABLES = ("sale_returns", "purchase_returns")
STATUS_INDEXES = ("ix_sale_returns_status", "ix_purchase_returns_status")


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


def _return_rows(path: Path, table: str) -> list[tuple[object, ...]]:
    connection = sqlite3.connect(str(path))
    try:
        return list(
            connection.execute(
                f"SELECT id, doc_no, total, status, reason FROM {table} ORDER BY id"
            ).fetchall()
        )
    finally:
        connection.close()


def _downgrade_to_v9(path: Path) -> None:
    connection = sqlite3.connect(str(path))
    try:
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        connection.execute("PRAGMA foreign_keys = OFF")
        drop_return_reversal_schema(connection)
        connection.execute("UPDATE app_meta SET value = '9' WHERE key = 'schema_version'")
        connection.commit()
    finally:
        connection.close()


def _seed_posted_returns(app: AppContainer, actor: Actor) -> dict[str, int]:
    supplier_id = add_supplier(app, actor, name="مورد ترقية v10")
    product_id = add_product(app, actor, barcode="990001", price="25.00", min_stock="1")
    purchase_id = stock_in(
        app,
        actor,
        product_id,
        qty="10",
        batch_no="V10-1",
        cost="10.00",
        supplier_id=supplier_id,
    )
    purchase_line_id = app.purchasing.get_invoice(purchase_id, actor=actor).lines[0].id
    purchase_return_id = app.purchasing.create_return(
        actor,
        invoice_id=purchase_id,
        lines=[(purchase_line_id, Quantity("2"))],
        reason="مرتجع شراء قبل الترقية",
    )
    open_shift(app, actor)
    customer_id = add_customer(app, actor, name="عميل ترقية v10", credit_limit="1000")
    assert customer_id > 0
    cart = app.pos.new_cart()
    app.pos.scan(actor, cart, "990001", Quantity("4"))
    sale = app.sales.post_sale(actor, cart, payment_type="cash", tendered=Money("500"))
    sale_line_id = app.sales.get_sale(sale.sale_id, actor=actor).lines[0].id
    sale_return_id = app.sales.return_sale(
        actor,
        sale_id=sale.sale_id,
        lines=[ReturnLineInput(sale_item_id=sale_line_id, qty_units=Quantity("1"))],
        refund_mode="cash",
        reason="مرتجع بيع قبل الترقية",
    )
    return {
        "purchase_id": purchase_id,
        "purchase_return_id": purchase_return_id,
        "sale_id": sale.sale_id,
        "sale_return_id": sale_return_id,
    }


def _prepare_v9(
    container: AppContainer, admin: Actor, workspace: WorkspacePaths
) -> tuple[Path, dict[str, int], dict[str, object]]:
    seeded = _seed_posted_returns(container, admin)
    container.db.close()
    path = _database_path(workspace)
    _downgrade_to_v9(path)
    assert read_schema_version(Database(path)) == 9
    for table in RETURN_TABLES:
        assert not (set(REVERSAL_COLUMNS) & _column_names(path, table))
    assert not (set(STATUS_INDEXES) & _index_names(path))
    state = {
        "sale_returns": _return_rows(path, "sale_returns"),
        "purchase_returns": _return_rows(path, "purchase_returns"),
        "audit_count": int(_scalar(path, "SELECT COUNT(*) FROM audit_log")),
        "backup_count": int(_scalar(path, "SELECT COUNT(*) FROM backup_log")),
        "movements": int(_scalar(path, "SELECT COUNT(*) FROM stock_movements")),
        "ledger": int(_scalar(path, "SELECT COUNT(*) FROM supplier_ledger")),
    }
    assert len(state["sale_returns"]) == 1  # type: ignore[arg-type]
    assert len(state["purchase_returns"]) == 1  # type: ignore[arg-type]
    return path, seeded, state


def test_v9_to_v10_adds_reversal_columns_and_indexes_without_changing_rows(
    container: object, admin: object, workspace: object
) -> None:
    assert isinstance(container, AppContainer)
    assert isinstance(admin, Actor)
    assert isinstance(workspace, WorkspacePaths)
    path, seeded, before = _prepare_v9(container, admin, workspace)

    upgraded = Database(path)
    try:
        result = migrate_if_needed(upgraded, workspace.backups)
        assert result is not None
        assert result.from_version == 9
        assert result.to_version == 14
        assert result.applied_versions == (10, 11, 12, 13, 14)
        assert upgraded.schema_version() == 14
        assert upgraded.integrity_check()[0] is True
    finally:
        upgraded.close()

    for table in RETURN_TABLES:
        assert set(REVERSAL_COLUMNS) <= _column_names(path, table)
    assert set(STATUS_INDEXES) <= _index_names(path)
    assert _foreign_key_violations(path) == []
    assert _return_rows(path, "sale_returns") == before["sale_returns"]
    assert _return_rows(path, "purchase_returns") == before["purchase_returns"]
    assert int(_scalar(path, "SELECT COUNT(*) FROM stock_movements")) == before["movements"]
    assert int(_scalar(path, "SELECT COUNT(*) FROM supplier_ledger")) == before["ledger"]

    connection = sqlite3.connect(str(path))
    try:
        for table in RETURN_TABLES:
            rows = connection.execute(
                f"SELECT reversed_at, reversed_by, reversal_reason FROM {table} ORDER BY id"
            ).fetchall()
            assert rows == [(None, None, "") for _ in rows]
    finally:
        connection.close()

    assert int(_scalar(path, "SELECT COUNT(*) FROM audit_log")) == int(before["audit_count"]) + 5
    assert int(_scalar(path, "SELECT COUNT(*) FROM backup_log")) == int(before["backup_count"]) + 1
    assert int(_scalar(path, "SELECT COUNT(*) FROM catalog_state WHERE id = 1")) == 1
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
    assert latest_backup == ("pre_migration", 9)

    archives = sorted(workspace.backups.glob("*.pdbk.zip"))
    assert len(archives) == 1
    ok, message, manifest = verify_backup_archive(archives[0], workspace.backups)
    assert ok is True, message
    assert manifest["schema_version"] == 9
    assert manifest["kind"] == "pre_migration"

    # The new columns are usable by the service after the upgrade.
    from pharmadesk.infrastructure.persistence.models import (
        PurchaseReturn,
        SaleReturn,
    )

    verification = Database(path)
    try:
        with verification.read() as session:
            sale_return = session.get(SaleReturn, seeded["sale_return_id"])
            purchase_return = session.get(PurchaseReturn, seeded["purchase_return_id"])
            assert sale_return is not None and sale_return.status == "posted"
            assert purchase_return is not None and purchase_return.status == "posted"
    finally:
        verification.close()


def test_v9_to_v10_failure_rolls_back_and_remains_retryable(
    container: object, admin: object, workspace: object
) -> None:
    assert isinstance(container, AppContainer)
    assert isinstance(admin, Actor)
    assert isinstance(workspace, WorkspacePaths)
    path, _seeded, before = _prepare_v9(container, admin, workspace)

    def _boom(version: int) -> None:
        if version == 10:
            raise RuntimeError("simulated v10 failure after DDL")

    failing = Database(path)
    try:
        with pytest.raises(RuntimeError, match="simulated v10"):
            migrate_if_needed(failing, workspace.backups, fault_hook=_boom)
    finally:
        failing.close()

    reopened = Database(path)
    try:
        assert read_schema_version(reopened) == 9
        assert reopened.integrity_check()[0] is True
    finally:
        reopened.close()
    for table in RETURN_TABLES:
        assert not (set(REVERSAL_COLUMNS) & _column_names(path, table))
    assert not (set(STATUS_INDEXES) & _index_names(path))
    assert _return_rows(path, "sale_returns") == before["sale_returns"]
    assert _return_rows(path, "purchase_returns") == before["purchase_returns"]
    assert int(_scalar(path, "SELECT COUNT(*) FROM audit_log")) == before["audit_count"]
    assert _foreign_key_violations(path) == []

    archives = sorted(workspace.backups.glob("*.pdbk.zip"))
    assert archives
    ok, message, manifest = verify_backup_archive(archives[0], workspace.backups)
    assert ok is True, message
    assert manifest["schema_version"] == 9

    retried = Database(path)
    try:
        result = migrate_if_needed(retried, workspace.backups)
        assert result is not None
        assert result.from_version == 9
        assert result.to_version == 14
        assert result.applied_versions == (10, 11, 12, 13, 14)
        assert retried.schema_version() == 14
        assert retried.integrity_check()[0] is True
    finally:
        retried.close()

    for table in RETURN_TABLES:
        assert set(REVERSAL_COLUMNS) <= _column_names(path, table)
    assert set(STATUS_INDEXES) <= _index_names(path)
    assert _return_rows(path, "sale_returns") == before["sale_returns"]
    assert _return_rows(path, "purchase_returns") == before["purchase_returns"]
    assert _foreign_key_violations(path) == []
