"""Schema v1 -> latest: verified backup, atomic upgrade, failure and restore."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from sqlalchemy import func, select
from tests.support import add_product, drop_return_reversal_schema, stock_in

from pharmadesk.application.backup_service import (
    create_verified_backup_file,
    verify_backup_archive,
)
from pharmadesk.application.permissions import Actor
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.bootstrap.paths import WorkspacePaths
from pharmadesk.domain.quantity import Quantity
from pharmadesk.infrastructure.persistence.migrations import (
    MigrationError,
    migrate_if_needed,
    read_schema_version,
)
from pharmadesk.infrastructure.persistence.models import (
    AppMeta,
    BackupLog,
    Batch,
)
from pharmadesk.infrastructure.persistence.session import Database

STOCKTAKE_TABLES = {"stocktake_sessions", "stocktake_lines", "stocktake_counts"}


def _app(container: object) -> AppContainer:
    assert isinstance(container, AppContainer)
    return container


def _paths(workspace: object) -> WorkspacePaths:
    assert isinstance(workspace, WorkspacePaths)
    return workspace


def _database_path(workspace: WorkspacePaths) -> Path:
    return workspace.data / "pharmadesk.db"


def _downgrade_to_v1(path: Path) -> None:
    """Turn a fresh v10 file into a faithful v1 file (old schema only)."""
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
        for table in ("stocktake_counts", "stocktake_lines", "stocktake_sessions"):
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
        # Remove the additive v3 objects so the file matches a real v1 schema.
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
        # SQLite refuses to drop columns covered by a UNIQUE constraint or an
        # inline foreign key, so rebuild the payment table in its v1 shape.
        connection.execute("DROP TABLE IF EXISTS supplier_payments_v1")
        connection.execute(
            """
            CREATE TABLE supplier_payments_v1 (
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
            "INSERT INTO supplier_payments_v1 "
            "(id, uid, supplier_id, amount, method, shift_id, ts, user_id, notes) "
            "SELECT id, uid, supplier_id, amount, method, shift_id, ts, user_id, notes "
            "FROM supplier_payments"
        )
        connection.execute("DROP TABLE supplier_payments")
        connection.execute("ALTER TABLE supplier_payments_v1 RENAME TO supplier_payments")
        connection.execute(
            "CREATE INDEX IF NOT EXISTS ix_supplier_payments_supplier_id "
            "ON supplier_payments (supplier_id)"
        )
        connection.execute("UPDATE app_meta SET value = '1' WHERE key = 'schema_version'")
        connection.commit()
    finally:
        connection.close()


def _table_names(db: Database) -> set[str]:
    with db.engine.connect() as connection:
        rows = connection.exec_driver_sql(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).all()
    return {str(row[0]) for row in rows}


def _seed_and_downgrade(
    app: AppContainer, actor: Actor, workspace: WorkspacePaths
) -> tuple[int, int]:
    product_id = add_product(app, actor)
    stock_in(app, actor, product_id, qty="100", batch_no="B-001")
    with app.db.read() as session:
        batch = session.scalar(select(Batch).where(Batch.product_id == product_id))
        assert batch is not None
        batch_id = batch.id
    app.db.close()
    _downgrade_to_v1(_database_path(workspace))
    return product_id, batch_id


def _assert_history_intact(db: Database, product_id: int, batch_id: int) -> None:
    """Check stock directly: the ORM Product now requires v4 columns."""
    connection = sqlite3.connect(str(db.path))
    try:
        product_hand = connection.execute(
            "SELECT on_hand_base FROM products WHERE id = ?", (product_id,)
        ).fetchone()
        batch_hand = connection.execute(
            "SELECT qty_on_hand_base FROM batches WHERE id = ?", (batch_id,)
        ).fetchone()
        movements = connection.execute("SELECT COUNT(*) FROM stock_movements").fetchone()
    finally:
        connection.close()
    assert product_hand is not None
    assert batch_hand is not None
    assert movements is not None
    assert Quantity.from_storage(int(product_hand[0])) == Quantity("100")
    assert Quantity.from_storage(int(batch_hand[0])) == Quantity("100")
    assert int(movements[0]) == 1


def test_v1_upgrades_to_latest_with_verified_backup(
    container: object, admin: object, workspace: object
) -> None:
    app = _app(container)
    actor = admin
    assert isinstance(actor, Actor)
    paths = _paths(workspace)

    product_id, batch_id = _seed_and_downgrade(app, actor, paths)
    path = _database_path(paths)

    v1 = Database(path)
    try:
        assert read_schema_version(v1) == 1
        assert not (STOCKTAKE_TABLES & _table_names(v1))
        assert v1.integrity_check()[0] is True
    finally:
        v1.close()

    upgraded = Database(path)
    try:
        result = migrate_if_needed(upgraded, paths.backups)
        assert result is not None
        assert result.from_version == 1
        assert result.to_version == 14
        assert result.applied_versions == (2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14)
        assert upgraded.schema_version() == 14
        assert _table_names(upgraded) >= STOCKTAKE_TABLES
        assert upgraded.integrity_check()[0] is True

        backup_path = Path(result.backup_path)
        assert backup_path.exists()
        assert result.backup_sha256
        ok, message, manifest = verify_backup_archive(backup_path, paths.backups)
        assert ok is True, message
        assert manifest["schema_version"] == 1

        _assert_history_intact(upgraded, product_id, batch_id)

        # The migration is recorded once and only once.
        with upgraded.read() as session:
            meta = session.get(AppMeta, "schema_version")
            assert meta is not None and meta.value == "14"
            pre = list(
                session.scalars(select(BackupLog).where(BackupLog.kind == "pre_migration")).all()
            )
        assert len(pre) == 1
        assert pre[0].schema_version == 1
    finally:
        upgraded.close()

    assert migrate_if_needed(Database(path), paths.backups) is None


def test_failed_migration_rolls_back_and_keeps_v1(
    container: object, admin: object, workspace: object
) -> None:
    app = _app(container)
    actor = admin
    assert isinstance(actor, Actor)
    paths = _paths(workspace)

    product_id, batch_id = _seed_and_downgrade(app, actor, paths)
    path = _database_path(paths)

    def _boom(_version: int) -> None:
        raise RuntimeError("simulated crash after DDL")

    failing = Database(path)
    try:
        with pytest.raises(RuntimeError):
            migrate_if_needed(failing, paths.backups, fault_hook=_boom)
    finally:
        failing.close()

    # A pre-migration backup was still produced before the DDL ran.
    assert list(paths.backups.glob("*.pdbk.zip"))

    reopened = Database(path)
    try:
        assert read_schema_version(reopened) == 1
        assert not (STOCKTAKE_TABLES & _table_names(reopened))
        assert reopened.integrity_check()[0] is True
        _assert_history_intact(reopened, product_id, batch_id)
    finally:
        reopened.close()


def test_final_integrity_check_failure_rolls_back_and_keeps_v1(
    container: object, admin: object, workspace: object
) -> None:
    """The final ``integrity_check`` runs before COMMIT; a failure keeps v1."""
    app = _app(container)
    actor = admin
    assert isinstance(actor, Actor)
    paths = _paths(workspace)

    product_id, batch_id = _seed_and_downgrade(app, actor, paths)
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
        # The DDL, the version bump and the audit row were all rolled back.
        assert read_schema_version(reopened) == 1
        assert not (STOCKTAKE_TABLES & _table_names(reopened))
        assert reopened.integrity_check()[0] is True
        _assert_history_intact(reopened, product_id, batch_id)
        with reopened.read() as session:
            meta = session.get(AppMeta, "schema_version")
            assert meta is not None and meta.value == "1"
            committed = session.scalar(
                select(func.count(BackupLog.id)).where(BackupLog.kind == "pre_migration")
            )
        assert committed == 0
    finally:
        reopened.close()

    # The v1 file is still usable: a second, honest attempt succeeds.
    retried = Database(path)
    try:
        result = migrate_if_needed(retried, paths.backups)
        assert result is not None and result.to_version == 14
        assert retried.schema_version() == 14
        _assert_history_intact(retried, product_id, batch_id)
    finally:
        retried.close()


def test_newer_schema_is_refused(workspace: object) -> None:
    paths = _paths(workspace)
    path = _database_path(paths)
    db = Database(path)
    try:
        db.create_schema()
    finally:
        db.close()

    connection = sqlite3.connect(str(path))
    try:
        connection.execute("UPDATE app_meta SET value = '99' WHERE key = 'schema_version'")
        connection.commit()
    finally:
        connection.close()

    guarded = Database(path)
    try:
        with pytest.raises(MigrationError):
            migrate_if_needed(guarded, paths.backups)
        assert read_schema_version(guarded) == 99
    finally:
        guarded.close()
    assert not list(paths.backups.glob("*.pdbk.zip"))


def test_restoring_a_v1_archive_auto_upgrades_to_latest(
    container: object, admin: object, workspace: object
) -> None:
    app = _app(container)
    actor = admin
    assert isinstance(actor, Actor)
    paths = _paths(workspace)

    product_id, batch_id = _seed_and_downgrade(app, actor, paths)
    path = _database_path(paths)

    v1 = Database(path)
    try:
        archive = create_verified_backup_file(
            v1, paths.backups, note="نسخة v1 للاستعادة", kind="manual"
        )
        assert archive.schema_version == 1
    finally:
        v1.close()

    message = app.backup.restore_backup(actor, archive.path, confirmation="استعادة")
    assert "تمت استعادة" in message
    assert app.db.schema_version() == 14

    reopened = Database(path)
    try:
        assert _table_names(reopened) >= STOCKTAKE_TABLES
        _assert_history_intact(reopened, product_id, batch_id)
        assert reopened.integrity_check()[0] is True
    finally:
        reopened.close()

    products = app.catalog.search_products(actor=actor)
    assert [product.name_ar for product in products] == ["باراسيتامول 500 مجم"]


def test_fresh_database_reports_v3(container: object) -> None:
    app = _app(container)
    assert app.db.schema_version() == 14
    assert _table_names(app.db) >= STOCKTAKE_TABLES
