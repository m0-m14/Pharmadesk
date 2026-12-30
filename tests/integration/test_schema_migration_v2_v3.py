"""Schema v2 -> v3: additive supplier payables fields and rollback."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from sqlalchemy import func, select
from tests.support import (
    add_product,
    add_supplier,
    drop_return_reversal_schema,
    stock_in,
)

from pharmadesk.application.backup_service import verify_backup_archive
from pharmadesk.application.permissions import Actor
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.bootstrap.paths import WorkspacePaths
from pharmadesk.domain.money import Money
from pharmadesk.infrastructure.persistence.migrations import (
    MigrationError,
    migrate_if_needed,
    read_schema_version,
)
from pharmadesk.infrastructure.persistence.models import (
    PurchaseInvoice,
    Supplier,
    SupplierLedger,
    SupplierPayment,
)
from pharmadesk.infrastructure.persistence.session import Database

V3_COLUMNS = {
    "suppliers": {"notes"},
    "purchase_invoices": {
        "due_date",
        "paid_at_purchase",
        "paid_at_purchase_method",
        "paid_at_purchase_reference",
    },
    "supplier_payments": {
        "business_date",
        "reference",
        "status",
        "idempotency_key",
        "reversed_at",
        "reversed_by",
        "reversal_reason",
    },
}


def _app(container: object) -> AppContainer:
    assert isinstance(container, AppContainer)
    return container


def _paths(workspace: object) -> WorkspacePaths:
    assert isinstance(workspace, WorkspacePaths)
    return workspace


def _database_path(workspace: WorkspacePaths) -> Path:
    return workspace.data / "pharmadesk.db"


def _columns(path: Path, table: str) -> set[str]:
    connection = sqlite3.connect(str(path))
    try:
        rows = connection.execute(f"PRAGMA table_info({table})").fetchall()
    finally:
        connection.close()
    return {str(row[1]) for row in rows}


def _downgrade_to_v2(path: Path) -> None:
    """Turn a fresh v10 file into a faithful v2 file (v3+ additions removed)."""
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
        # v4 additions are removed first so the file is a faithful v2 schema.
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
        connection.execute("DROP INDEX IF EXISTS ix_purchase_invoices_due_date")
        connection.execute("DROP INDEX IF EXISTS ix_supplier_payments_supplier_date")
        connection.execute("DROP INDEX IF EXISTS ux_purchase_invoices_idempotency")
        connection.execute("ALTER TABLE purchase_invoices DROP COLUMN idempotency_key")
        connection.execute("ALTER TABLE purchase_invoices DROP COLUMN request_fingerprint")
        connection.execute("ALTER TABLE suppliers DROP COLUMN notes")
        connection.execute("ALTER TABLE suppliers DROP COLUMN lead_time_days")
        connection.execute("ALTER TABLE purchase_invoices DROP COLUMN due_date")
        connection.execute("ALTER TABLE purchase_invoices DROP COLUMN paid_at_purchase")
        connection.execute("ALTER TABLE purchase_invoices DROP COLUMN paid_at_purchase_method")
        connection.execute("ALTER TABLE purchase_invoices DROP COLUMN paid_at_purchase_reference")
        # SQLite cannot drop a column covered by a UNIQUE constraint or an
        # inline foreign key, so rebuild the payment table in its v2 shape.
        connection.execute("DROP TABLE IF EXISTS supplier_payments_v2")
        connection.execute(
            """
            CREATE TABLE supplier_payments_v2 (
                id INTEGER NOT NULL,
                uid VARCHAR(26) NOT NULL,
                supplier_id INTEGER NOT NULL,
                amount INTEGER NOT NULL,
                method VARCHAR(20) NOT NULL,
                shift_id INTEGER,
                ts VARCHAR(32) NOT NULL,
                user_id INTEGER NOT NULL,
                notes TEXT NOT NULL,
                CONSTRAINT pk_supplier_payments PRIMARY KEY (id),
                CONSTRAINT uq_supplier_payments_uid UNIQUE (uid),
                CONSTRAINT fk_supplier_payments_supplier_id_suppliers
                    FOREIGN KEY(supplier_id) REFERENCES suppliers (id),
                CONSTRAINT fk_supplier_payments_shift_id_shifts
                    FOREIGN KEY(shift_id) REFERENCES shifts (id),
                CONSTRAINT fk_supplier_payments_user_id_users
                    FOREIGN KEY(user_id) REFERENCES users (id)
            )
            """
        )
        connection.execute(
            "INSERT INTO supplier_payments_v2 "
            "(id, uid, supplier_id, amount, method, shift_id, ts, user_id, notes) "
            "SELECT id, uid, supplier_id, amount, method, shift_id, ts, user_id, notes "
            "FROM supplier_payments"
        )
        connection.execute("DROP TABLE supplier_payments")
        connection.execute("ALTER TABLE supplier_payments_v2 RENAME TO supplier_payments")
        connection.execute(
            "CREATE INDEX IF NOT EXISTS ix_supplier_payments_supplier_id "
            "ON supplier_payments (supplier_id)"
        )
        connection.execute("UPDATE app_meta SET value = '2' WHERE key = 'schema_version'")
        connection.commit()
    finally:
        connection.close()


def _seed_v2_file(
    app: AppContainer, actor: Actor, workspace: WorkspacePaths
) -> tuple[int, int, int, int]:
    supplier_id = add_supplier(app, actor, name="مورد ترقية v3")
    product_id = add_product(app, actor)
    invoice_id = stock_in(app, actor, product_id, qty="10", cost="10.00", supplier_id=supplier_id)
    app.purchasing.pay_supplier(
        actor,
        supplier_id=supplier_id,
        amount=Money("40.00"),
        method="transfer",
        notes="دفعة تاريخية قبل الترقية",
        auto_allocate=True,
    )
    with app.db.read() as session:
        payment_id = session.scalar(
            select(SupplierPayment.id).where(SupplierPayment.supplier_id == supplier_id)
        )
        assert payment_id is not None
        ledger_count = session.scalar(
            select(func.count(SupplierLedger.id)).where(SupplierLedger.supplier_id == supplier_id)
        )
    app.db.close()
    assert ledger_count is not None
    _downgrade_to_v2(_database_path(workspace))
    return supplier_id, invoice_id, int(payment_id), int(ledger_count)


def test_v2_upgrades_to_latest_preserving_history(
    container: object, admin: object, workspace: object
) -> None:
    app = _app(container)
    actor = admin
    assert isinstance(actor, Actor)
    paths = _paths(workspace)
    supplier_id, invoice_id, payment_id, ledger_count = _seed_v2_file(app, actor, paths)
    path = _database_path(paths)

    for table, removed in V3_COLUMNS.items():
        assert removed.isdisjoint(_columns(path, table))

    v2 = Database(path)
    try:
        assert read_schema_version(v2) == 2
        assert v2.integrity_check()[0] is True
    finally:
        v2.close()

    upgraded = Database(path)
    try:
        result = migrate_if_needed(upgraded, paths.backups)
        assert result is not None
        assert result.from_version == 2
        assert result.to_version == 14
        assert result.applied_versions == (3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14)
        assert upgraded.schema_version() == 14
        assert upgraded.integrity_check()[0] is True

        ok, message, manifest = verify_backup_archive(Path(result.backup_path), paths.backups)
        assert ok is True, message
        assert manifest["schema_version"] == 2

        with upgraded.read() as session:
            payment = session.get(SupplierPayment, payment_id)
            assert payment is not None
            assert payment.business_date == payment.ts[:10]
            assert payment.status == "posted"
            assert payment.reference == ""
            assert payment.reversed_at is None
            assert payment.reversal_reason == ""

            supplier = session.get(Supplier, supplier_id)
            assert supplier is not None
            assert supplier.balance == Money("60.00")
            assert supplier.notes == ""

            invoice = session.get(PurchaseInvoice, invoice_id)
            assert invoice is not None
            assert invoice.paid_total == Money("40.00")
            assert invoice.due_date is None
            assert invoice.paid_at_purchase == Money.zero()

            count = session.scalar(
                select(func.count(SupplierLedger.id)).where(
                    SupplierLedger.supplier_id == supplier_id
                )
            )
            assert count == ledger_count
    finally:
        upgraded.close()

    for table, added in V3_COLUMNS.items():
        assert added <= _columns(path, table)
    assert {
        "route",
        "pack_size",
        "atc_code",
        "registration_no",
        "storage_conditions",
    } <= _columns(path, "products")
    assert {"normalized_name", "strength_value", "strength_unit"} <= _columns(
        path, "product_ingredients"
    )

    connection = sqlite3.connect(str(path))
    try:
        indexes = {
            str(row[0])
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'index'")
        }
    finally:
        connection.close()
    assert "ux_supplier_payments_idempotency" in indexes
    assert "ix_purchase_invoices_due_date" in indexes
    assert "ix_supplier_payments_supplier_date" in indexes


def test_v2_migration_failure_rolls_back(
    container: object, admin: object, workspace: object
) -> None:
    app = _app(container)
    actor = admin
    assert isinstance(actor, Actor)
    paths = _paths(workspace)
    _seed_v2_file(app, actor, paths)
    path = _database_path(paths)

    def _boom(_version: int) -> None:
        raise RuntimeError("simulated crash after v3 DDL")

    failing = Database(path)
    try:
        with pytest.raises(RuntimeError):
            migrate_if_needed(failing, paths.backups, fault_hook=_boom)
    finally:
        failing.close()

    assert list(paths.backups.glob("*.pdbk.zip"))
    reopened = Database(path)
    try:
        assert read_schema_version(reopened) == 2
        assert reopened.integrity_check()[0] is True
    finally:
        reopened.close()
    for table, removed in V3_COLUMNS.items():
        assert removed.isdisjoint(_columns(path, table))


def test_v2_integrity_probe_failure_rolls_back(
    container: object, admin: object, workspace: object
) -> None:
    app = _app(container)
    actor = admin
    assert isinstance(actor, Actor)
    paths = _paths(workspace)
    supplier_id, _invoice_id, _payment_id, _ledger_count = _seed_v2_file(app, actor, paths)
    path = _database_path(paths)

    def _corrupt(_version: int) -> str:
        return "database disk image is malformed"

    failing = Database(path)
    try:
        with pytest.raises(MigrationError, match="داخل الترقية"):
            migrate_if_needed(failing, paths.backups, integrity_probe=_corrupt)
    finally:
        failing.close()

    reopened = Database(path)
    try:
        assert read_schema_version(reopened) == 2
        assert reopened.integrity_check()[0] is True
        with reopened.engine.connect() as connection:
            balance = connection.exec_driver_sql(
                "SELECT balance FROM suppliers WHERE id = ?", (supplier_id,)
            ).scalar_one()
            payments = connection.exec_driver_sql(
                "SELECT COUNT(*) FROM supplier_payments"
            ).scalar_one()
        assert int(balance) == Money("60.00").to_storage()
        assert int(payments) == 1
    finally:
        reopened.close()
