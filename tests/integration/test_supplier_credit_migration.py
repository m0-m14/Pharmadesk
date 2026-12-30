"""Schema v9 legacy credit backfill and atomic rollback tests."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from tests.support import (
    add_product,
    add_supplier,
    drop_return_reversal_schema,
    stock_in,
)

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

CREDIT_TABLES = (
    "supplier_credit_entries",
    "supplier_credit_operations",
    "supplier_credit_allocations",
)


def _tables(path: Path) -> set[str]:
    connection = sqlite3.connect(str(path))
    try:
        return {
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
    finally:
        connection.close()


def _snapshot(path: Path) -> tuple[object, ...]:
    connection = sqlite3.connect(str(path))
    try:
        return (
            connection.execute(
                "SELECT COUNT(*), SUM(debit), SUM(credit) FROM supplier_ledger"
            ).fetchone(),
            connection.execute(
                "SELECT id, paid_total, status FROM purchase_invoices ORDER BY id"
            ).fetchall(),
            connection.execute("SELECT id, balance FROM suppliers ORDER BY id").fetchall(),
        )
    finally:
        connection.close()


def _downgrade_to_v8(path: Path) -> None:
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
        connection.execute("UPDATE app_meta SET value = '8' WHERE key = 'schema_version'")
        connection.commit()
    finally:
        connection.close()


def _seed_legacy_credit_data(app: AppContainer, actor: Actor) -> dict[str, int]:
    supplier_id = add_supplier(app, actor, name="مورد ترقية الدائن")
    product_id = add_product(app, actor, barcode="701001", price="30.00", min_stock="1")
    first = stock_in(
        app,
        actor,
        product_id,
        qty="10",
        batch_no="V9-1",
        cost="10.00",
        supplier_id=supplier_id,
    )
    payment_over = app.purchasing.pay_supplier(
        actor,
        supplier_id=supplier_id,
        amount=Money("150.00"),
        method="transfer",
        manual_allocations=[(first, Money("100.00"))],
    )
    second = stock_in(
        app,
        actor,
        product_id,
        qty="10",
        batch_no="V9-2",
        cost="10.00",
        supplier_id=supplier_id,
    )
    app.purchasing.pay_supplier(
        actor,
        supplier_id=supplier_id,
        amount=Money("100.00"),
        method="transfer",
        manual_allocations=[(second, Money("100.00"))],
    )
    line_id = app.purchasing.get_invoice(second, actor=actor).lines[0].id
    return_id = app.purchasing.create_return(
        actor,
        invoice_id=second,
        lines=[(line_id, Quantity("10"))],
        reason="مرتجع سابق كامل",
    )
    return {
        "supplier_id": supplier_id,
        "payment_over": payment_over,
        "return_id": return_id,
    }


def test_v8_to_v9_backfills_legacy_credits_without_touching_history(
    container: object, admin: object, workspace: object
) -> None:
    assert isinstance(container, AppContainer)
    assert isinstance(admin, Actor)
    assert isinstance(workspace, WorkspacePaths)
    seeded = _seed_legacy_credit_data(container, admin)
    container.db.close()
    path = workspace.data / "pharmadesk.db"
    _downgrade_to_v8(path)
    assert read_schema_version(Database(path)) == 8
    assert not (set(CREDIT_TABLES) & _tables(path))
    history_before = _snapshot(path)

    upgraded = Database(path)
    try:
        result = migrate_if_needed(upgraded, workspace.backups)
        assert result is not None
        assert result.from_version == 8
        assert result.to_version == 14
        assert result.applied_versions == (9, 10, 11, 12, 13, 14)
        assert upgraded.schema_version() == 14
        assert upgraded.integrity_check()[0] is True
    finally:
        upgraded.close()

    assert set(CREDIT_TABLES) <= _tables(path)
    assert _snapshot(path) == history_before
    connection = sqlite3.connect(str(path))
    try:
        entries = connection.execute(
            "SELECT source_type, source_id, amount, remaining_amount, status "
            "FROM supplier_credit_entries ORDER BY source_type, source_id"
        ).fetchall()
        operations = connection.execute(
            "SELECT COUNT(*) FROM supplier_credit_operations"
        ).fetchone()
        supplier_balance = connection.execute(
            "SELECT balance FROM suppliers WHERE id = ?", (seeded["supplier_id"],)
        ).fetchone()
    finally:
        connection.close()
    assert operations is not None and int(operations[0]) == 0
    assert supplier_balance is not None
    assert Money.from_storage(int(supplier_balance[0])) == Money("-150.00")
    assert entries == [
        (
            "payment",
            seeded["payment_over"],
            Money("50.00").to_storage(),
            Money("50.00").to_storage(),
            "active",
        ),
        (
            "return",
            seeded["return_id"],
            Money("100.00").to_storage(),
            Money("100.00").to_storage(),
            "active",
        ),
    ]


def test_v8_to_v9_failure_rolls_back_tables_and_version(
    container: object, admin: object, workspace: object
) -> None:
    assert isinstance(container, AppContainer)
    assert isinstance(admin, Actor)
    assert isinstance(workspace, WorkspacePaths)
    _seed_legacy_credit_data(container, admin)
    container.db.close()
    path = workspace.data / "pharmadesk.db"
    _downgrade_to_v8(path)
    history_before = _snapshot(path)

    def _boom(version: int) -> None:
        if version == 9:
            raise RuntimeError("simulated v9 failure after DDL")

    failing = Database(path)
    try:
        with pytest.raises(RuntimeError, match="simulated v9"):
            migrate_if_needed(failing, workspace.backups, fault_hook=_boom)
    finally:
        failing.close()

    assert list(workspace.backups.glob("*.pdbk.zip"))
    reopened = Database(path)
    try:
        assert read_schema_version(reopened) == 8
        assert reopened.integrity_check()[0] is True
    finally:
        reopened.close()
    assert not (set(CREDIT_TABLES) & _tables(path))
    assert _snapshot(path) == history_before
