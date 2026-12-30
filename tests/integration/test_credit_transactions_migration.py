"""Schema v12 -> v13: accounts-receivable credit_transactions table and backfill."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from sqlalchemy import select
from tests.support import add_product, open_shift, stock_in

from pharmadesk.application.backup_service import verify_backup_archive
from pharmadesk.application.permissions import Actor
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.bootstrap.paths import WorkspacePaths
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.infrastructure.persistence.migrations import (
    migrate_if_needed,
    read_schema_version,
)
from pharmadesk.infrastructure.persistence.models import CreditTransaction
from pharmadesk.infrastructure.persistence.session import Database

CREDIT_COLUMNS = {
    "id",
    "uid",
    "customer_id",
    "ledger_entry_id",
    "audit_log_id",
    "ts",
    "business_date",
    "transaction_type",
    "debit",
    "credit",
    "balance_after",
    "ref_type",
    "ref_id",
    "user_id",
    "notes",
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


def _seed_receivables(app: AppContainer, actor: Actor) -> int:
    product_id = add_product(app, actor, barcode="960001", price="100.00")
    stock_in(app, actor, product_id, qty="10", cost="40.00")
    open_shift(app, actor, opening_float="500.00")
    customer_id = app.customers.create_customer(
        actor,
        name="عميل ترقية الائتمان",
        phone="01123456789",
        credit_limit=Money("1000.00"),
        opening_balance=Money("100.00"),
    )
    cart = app.pos.new_cart()
    app.pos.scan(actor, cart, "960001", Quantity("2"))
    app.sales.post_sale(
        actor,
        cart,
        payment_type="credit",
        customer_id=customer_id,
        notes="فاتورة قبل الترقية",
    )
    app.customers.collect_payment(
        actor,
        customer_id=customer_id,
        amount=Money("50.00"),
        method="cash",
        notes="سداد قبل الترقية",
    )
    return customer_id


def _reset_to_v12(path: Path, *, drop_table: bool) -> None:
    connection = sqlite3.connect(str(path))
    try:
        connection.execute("PRAGMA foreign_keys = OFF")
        if drop_table:
            connection.execute("DROP TABLE IF EXISTS credit_transactions")
        connection.execute("UPDATE app_meta SET value = '12' WHERE key = 'schema_version'")
        connection.commit()
    finally:
        connection.close()


def test_v12_to_v13_backfills_credit_transactions_from_customer_ledger(
    container: object, admin: object, workspace: object
) -> None:
    assert isinstance(container, AppContainer)
    assert isinstance(admin, Actor)
    assert isinstance(workspace, WorkspacePaths)
    customer_id = _seed_receivables(container, admin)
    container.db.close()
    path = _database_path(workspace)
    _reset_to_v12(path, drop_table=True)
    assert read_schema_version(Database(path)) == 12
    assert "credit_transactions" not in _table_names(path)
    audit_count_before = int(_scalar(path, "SELECT COUNT(*) FROM audit_log"))
    backup_count_before = int(_scalar(path, "SELECT COUNT(*) FROM backup_log"))
    ledger_count = int(_scalar(path, "SELECT COUNT(*) FROM customer_ledger"))
    assert ledger_count == 3

    upgraded = Database(path)
    try:
        result = migrate_if_needed(upgraded, workspace.backups)
        assert result is not None
        assert result.from_version == 12
        assert result.to_version == 14
        assert result.applied_versions == (13, 14)
        assert upgraded.schema_version() == 14
        assert upgraded.integrity_check()[0] is True
        assert migrate_if_needed(upgraded, workspace.backups) is None
        with upgraded.read() as session:
            transactions = list(
                session.scalars(select(CreditTransaction).order_by(CreditTransaction.id)).all()
            )
            assert [row.transaction_type for row in transactions] == [
                "opening",
                "credit_sale",
                "payment",
            ]
            assert [row.debit for row in transactions] == [
                Money("100.00"),
                Money("200.00"),
                Money.zero(),
            ]
            assert [row.credit for row in transactions] == [
                Money.zero(),
                Money.zero(),
                Money("50.00"),
            ]
            assert [row.balance_after for row in transactions] == [
                Money("100.00"),
                Money("300.00"),
                Money("250.00"),
            ]
            assert all(row.customer_id == customer_id for row in transactions)
            assert all(row.ledger_entry_id is not None for row in transactions)
            assert all(row.audit_log_id is None for row in transactions)
            assert [row.ref_type for row in transactions] == [
                "opening",
                "sale",
                "customer_payment",
            ]
    finally:
        upgraded.close()

    assert _column_names(path, "credit_transactions") >= CREDIT_COLUMNS
    assert {
        "ix_credit_transactions_customer_ts",
        "ix_credit_transactions_audit_log_id",
    } <= _index_names(path)
    assert _foreign_key_violations(path) == []
    assert int(_scalar(path, "SELECT COUNT(*) FROM credit_transactions")) == ledger_count
    assert int(_scalar(path, "SELECT COUNT(*) FROM audit_log")) == audit_count_before + 2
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
    assert latest_backup == ("pre_migration", 12)
    archives = sorted(workspace.backups.glob("*.pdbk.zip"))
    assert len(archives) == 1
    ok, message, manifest = verify_backup_archive(archives[0], workspace.backups)
    assert ok is True, message
    assert manifest["schema_version"] == 12
    assert manifest["kind"] == "pre_migration"


def test_v12_to_v13_is_idempotent_when_table_already_contains_rows(
    container: object, admin: object, workspace: object
) -> None:
    assert isinstance(container, AppContainer)
    assert isinstance(admin, Actor)
    assert isinstance(workspace, WorkspacePaths)
    _seed_receivables(container, admin)
    container.db.close()
    path = _database_path(workspace)
    _reset_to_v12(path, drop_table=False)
    audit_count_before = int(_scalar(path, "SELECT COUNT(*) FROM audit_log"))
    snapshot = sqlite3.connect(str(path))
    try:
        before = snapshot.execute(
            "SELECT id, uid, customer_id, ledger_entry_id, audit_log_id, ts, "
            "business_date, transaction_type, debit, credit, balance_after, "
            "ref_type, ref_id, user_id, notes FROM credit_transactions ORDER BY id"
        ).fetchall()
    finally:
        snapshot.close()
    assert len(before) == 3
    assert all(row[4] is not None for row in before)

    upgraded = Database(path)
    try:
        result = migrate_if_needed(upgraded, workspace.backups)
        assert result is not None
        assert result.from_version == 12
        assert result.to_version == 14
        assert result.applied_versions == (13, 14)
        assert upgraded.schema_version() == 14
        assert upgraded.integrity_check()[0] is True
    finally:
        upgraded.close()

    connection = sqlite3.connect(str(path))
    try:
        after = connection.execute(
            "SELECT id, uid, customer_id, ledger_entry_id, audit_log_id, ts, "
            "business_date, transaction_type, debit, credit, balance_after, "
            "ref_type, ref_id, user_id, notes FROM credit_transactions ORDER BY id"
        ).fetchall()
    finally:
        connection.close()
    assert after == before
    assert int(_scalar(path, "SELECT COUNT(*) FROM audit_log")) == audit_count_before + 2
    assert _foreign_key_violations(path) == []
