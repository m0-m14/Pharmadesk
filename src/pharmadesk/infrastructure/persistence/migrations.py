"""Forward-only SQLite schema migrations.

The application ships one binary per released schema.  A database that is older
than the binary is upgraded at startup; a database that is newer is refused.  The
policy matches ADR-0009: a verified pre-migration backup runs first, the DDL and
the version bump commit in one transaction, and a failure leaves the previous
schema untouched.

v1 -> v2 only **adds** the physical stocktake tables.  No existing table, row or
document is rewritten.

v2 -> v3 only **adds** supplier notes, invoice due dates, the paid-at-purchase
amount and the payment reference/status/reversal/idempotency fields.  Existing
payment rows receive their business date from the stored timestamp; nothing is
deleted and no financial amount is recalculated.

SQLite's default ``pysqlite`` driver implicitly commits before a DDL statement.
To keep ``CREATE TABLE`` atomic with the version bump, the migration opens its
own connection with ``isolation_level = None`` and issues ``BEGIN IMMEDIATE``
explicitly.
"""

from __future__ import annotations

import contextlib
import hashlib
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any, cast

from sqlalchemy import text

from pharmadesk.application.audit import _GENESIS, _canonical
from pharmadesk.application.backup_service import (
    BackupError,
    BackupFile,
    create_verified_backup_file,
)
from pharmadesk.application.ids import new_uid
from pharmadesk.domain.discount import DISCOUNT_BP_SCALE, MAX_DISCOUNT_BP
from pharmadesk.domain.text import fold_search_text
from pharmadesk.infrastructure.persistence.session import (
    APP_VERSION,
    CURRENT_SCHEMA_VERSION,
    Database,
    utc_now_iso,
)

FaultHook = Callable[[int], None]
"""Test hook that fails the transaction after the DDL, before the commit."""

IntegrityProbe = Callable[[int], str | None]
"""Test hook that can override the in-transaction integrity result."""


class MigrationError(RuntimeError):
    """The database cannot be upgraded safely by this binary."""


@dataclass(frozen=True, slots=True)
class MigrationResult:
    from_version: int
    to_version: int
    backup_path: str
    backup_sha256: str
    applied_versions: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class _AddColumn:
    """Additive column change executed only when the column is absent."""

    table: str
    column: str
    ddl: str


_Statement = str | _AddColumn


def read_schema_version(db: Database) -> int | None:
    """Return the stored schema version, or ``None`` for an uninitialised file."""
    with db.engine.connect() as connection:
        table = connection.execute(
            text("SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'app_meta'")
        ).scalar()
        if table is None:
            return None
        row = connection.execute(
            text("SELECT value FROM app_meta WHERE key = 'schema_version'")
        ).scalar()
    if row is None:
        return None
    try:
        return int(row)
    except (TypeError, ValueError) as exc:
        raise MigrationError("قيمة إصدار المخطط في قاعدة البيانات غير صالحة") from exc


def migrate_if_needed(
    db: Database,
    backup_dir: Path | str,
    *,
    fault_hook: FaultHook | None = None,
    integrity_probe: IntegrityProbe | None = None,
) -> MigrationResult | None:
    """Upgrade ``db`` to :data:`CURRENT_SCHEMA_VERSION` when it is older.

    ``fault_hook`` exists only so tests can fail the transaction after the DDL
    and prove that the database rolls back to the previous version.
    ``integrity_probe`` lets a test simulate a failing final ``integrity_check``
    that runs *inside* the transaction, before ``COMMIT``, so the rollback path
    is covered as well.
    """
    version = read_schema_version(db)
    if version is None:
        raise MigrationError("لم يتم العثور على إصدار المخطط في قاعدة البيانات")
    if version > CURRENT_SCHEMA_VERSION:
        raise MigrationError(
            f"قاعدة البيانات أحدث من البرنامج المثبّت. مطلوب إصدار مخطط {version} أو أحدث."
        )
    if version == CURRENT_SCHEMA_VERSION:
        return None

    ok, detail = db.integrity_check()
    if not ok:
        raise MigrationError(f"فحص سلامة قاعدة البيانات قبل الترقية فشل: {detail}")

    try:
        backup = create_verified_backup_file(
            db,
            Path(backup_dir),
            note="نسخة تلقائية قبل ترقية المخطط",
            kind="pre_migration",
            clock=db.clock,
        )
    except BackupError as exc:
        raise MigrationError(f"تعذر إنشاء نسخة احتياطية قبل الترقية: {exc}") from exc
    if backup.schema_version != version:
        raise MigrationError("النسخة الاحتياطية لا تمثل إصدار المخطط المطلوب ترقيته")

    steps: list[tuple[int, int, tuple[_Statement, ...]]] = []
    current = version
    while current < CURRENT_SCHEMA_VERSION:
        statements = _STEPS.get(current)
        if statements is None:
            raise MigrationError(f"لا يوجد مسار ترقية معروف من الإصدار {current}")
        steps.append((current, current + 1, statements))
        current += 1

    # ADR-0009: the whole chain is one transaction.  A failure at any step
    # leaves the database exactly at the original version, never at an
    # intermediate one, even when several versions are applied in one run.
    _apply_chain(
        db,
        from_version=version,
        steps=steps,
        backup=backup,
        fault_hook=fault_hook,
        integrity_probe=integrity_probe,
    )

    ok, detail = db.integrity_check()
    if not ok:
        raise MigrationError(f"فحص سلامة قاعدة البيانات بعد الترقية فشل: {detail}")
    return MigrationResult(
        from_version=version,
        to_version=current,
        backup_path=str(backup.path),
        backup_sha256=backup.sha256,
        applied_versions=tuple(target for _source, target, _statements in steps),
    )


def _column_exists(connection: sqlite3.Connection, table: str, column: str) -> bool:
    """Return whether ``table`` already has ``column`` using ``PRAGMA table_info``."""
    rows = connection.execute(f"PRAGMA table_info({table})").fetchall()
    return any(str(row[1]).casefold() == column.casefold() for row in rows)


def _execute_statement(connection: sqlite3.Connection, statement: _Statement) -> None:
    if isinstance(statement, _AddColumn):
        if not _column_exists(connection, statement.table, statement.column):
            connection.execute(statement.ddl)
        return
    connection.execute(statement)


def _apply_chain(
    db: Database,
    *,
    from_version: int,
    steps: list[tuple[int, int, tuple[_Statement, ...]]],
    backup: BackupFile,
    fault_hook: FaultHook | None,
    integrity_probe: IntegrityProbe | None,
) -> None:
    """Run every pending migration step inside one atomic transaction."""
    holder, connection = _open_connection(db)
    try:
        connection.execute("BEGIN IMMEDIATE")
        try:
            for source, target, statements in steps:
                for statement in statements:
                    _execute_statement(connection, statement)
                backfill = _BACKFILLS.get(target)
                if backfill is not None:
                    backfill(connection)
                if fault_hook is not None:
                    fault_hook(target)
                _append_audit(
                    connection,
                    timestamp=utc_now_iso(db.clock),
                    action="schema.migrate",
                    entity_type="schema",
                    entity_uid=f"v{source}-v{target}",
                    before={"schema_version": source},
                    after={
                        "schema_version": target,
                        "backup": backup.path.name,
                        "backup_sha256": backup.sha256,
                    },
                    reason="ترقية مخطط تلقائية عند بدء التشغيل بعد نسخة احتياطية متحققة",
                )
            final_version = steps[-1][1]
            connection.execute(
                "UPDATE app_meta SET value = ? WHERE key = 'schema_version'",
                (str(final_version),),
            )
            connection.execute(
                "INSERT INTO backup_log "
                "(path, sha256, size_bytes, kind, app_version, schema_version, "
                "created_at, verified_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    str(backup.path),
                    backup.sha256,
                    backup.size_bytes,
                    "pre_migration",
                    APP_VERSION,
                    from_version,
                    backup.created_at,
                    utc_now_iso(db.clock),
                ),
            )
            check = connection.execute("PRAGMA integrity_check").fetchone()
            result = str(check[0]) if check else "unknown"
            if integrity_probe is not None:
                override = integrity_probe(final_version)
                if override is not None:
                    result = override
            if result != "ok":
                raise MigrationError(f"فحص سلامة قاعدة البيانات داخل الترقية فشل: {result}")
            connection.execute("COMMIT")
        except BaseException:
            _rollback_quietly(connection)
            raise
    except sqlite3.Error as exc:
        raise MigrationError(f"فشلت ترقية المخطط وأُعيدت المعاملة بالكامل: {exc}") from exc
    finally:
        _close_connection(holder, connection)


def _open_connection(db: Database) -> tuple[object | None, sqlite3.Connection]:
    """Return a connection whose transaction is fully under our control."""
    if db.is_memory:
        raw = db.engine.raw_connection()
        connection = cast(sqlite3.Connection, raw.connection)
        connection.isolation_level = None
        return raw, connection
    connection = sqlite3.connect(str(db.path), isolation_level=None)
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA busy_timeout = 5000")
    return None, connection


def _close_connection(holder: object | None, connection: sqlite3.Connection) -> None:
    if holder is not None:
        connection.isolation_level = "DEFERRED"
        holder.close()  # type: ignore[attr-defined]
    else:
        connection.close()


def _rollback_quietly(connection: sqlite3.Connection) -> None:
    with contextlib.suppress(sqlite3.Error):
        connection.execute("ROLLBACK")


def _append_audit(
    connection: sqlite3.Connection,
    *,
    timestamp: str,
    action: str,
    entity_type: str,
    entity_uid: str,
    before: dict[str, object] | None,
    after: dict[str, object] | None,
    reason: str,
) -> None:
    """Append the schema migration to the hash chain without an ORM session."""
    row = connection.execute("SELECT chain_hash FROM audit_log ORDER BY id DESC LIMIT 1").fetchone()
    prev_hash = str(row[0]) if row else _GENESIS
    payload = {
        "ts": timestamp,
        "user_id": None,
        "action": action,
        "entity_type": entity_type,
        "entity_uid": entity_uid,
        "before": before,
        "after": after,
        "reason": reason,
    }
    chain_hash = hashlib.sha256((prev_hash + _canonical(payload)).encode("utf-8")).hexdigest()
    connection.execute(
        "INSERT INTO audit_log "
        "(ts, user_id, action, entity_type, entity_uid, before_json, after_json, "
        "reason, prev_hash, chain_hash) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            timestamp,
            None,
            action,
            entity_type,
            entity_uid,
            _canonical(before) if before is not None else None,
            _canonical(after) if after is not None else None,
            reason,
            prev_hash,
            chain_hash,
        ),
    )


_V2_DDL: tuple[str, ...] = (
    """
    CREATE TABLE stocktake_sessions (
        id INTEGER NOT NULL,
        uid VARCHAR(26) NOT NULL,
        doc_no VARCHAR(40) NOT NULL,
        status VARCHAR(20) NOT NULL,
        scope_type VARCHAR(20) NOT NULL,
        scope_value VARCHAR(80) NOT NULL,
        is_blind BOOLEAN NOT NULL,
        business_date VARCHAR(10) NOT NULL,
        snapshot_at VARCHAR(32) NOT NULL,
        snapshot_movement_id INTEGER NOT NULL,
        started_by INTEGER NOT NULL,
        reviewed_at VARCHAR(32),
        reviewed_by INTEGER,
        posted_at VARCHAR(32),
        posted_by INTEGER,
        cancelled_at VARCHAR(32),
        cancelled_by INTEGER,
        cancel_reason TEXT NOT NULL,
        notes TEXT NOT NULL,
        created_at VARCHAR(32) NOT NULL,
        PRIMARY KEY (id),
        UNIQUE (uid),
        UNIQUE (doc_no),
        FOREIGN KEY(started_by) REFERENCES users (id),
        FOREIGN KEY(reviewed_by) REFERENCES users (id),
        FOREIGN KEY(posted_by) REFERENCES users (id),
        FOREIGN KEY(cancelled_by) REFERENCES users (id)
    )
    """,
    "CREATE INDEX ix_stocktake_sessions_status_date ON stocktake_sessions (status, business_date)",
    """
    CREATE TABLE stocktake_lines (
        id INTEGER NOT NULL,
        session_id INTEGER NOT NULL,
        product_id INTEGER NOT NULL,
        batch_id INTEGER NOT NULL,
        expected_qty_base INTEGER NOT NULL,
        counted_qty_base INTEGER,
        variance_qty_base INTEGER,
        unit_cost_base INTEGER NOT NULL,
        variance_value INTEGER,
        reason_code VARCHAR(30),
        notes TEXT NOT NULL,
        counted_at VARCHAR(32),
        counted_by INTEGER,
        created_at VARCHAR(32) NOT NULL,
        PRIMARY KEY (id),
        CONSTRAINT uq_stocktake_lines_session_batch UNIQUE (session_id, batch_id),
        FOREIGN KEY(session_id) REFERENCES stocktake_sessions (id),
        FOREIGN KEY(product_id) REFERENCES products (id),
        FOREIGN KEY(batch_id) REFERENCES batches (id),
        FOREIGN KEY(counted_by) REFERENCES users (id)
    )
    """,
    "CREATE INDEX ix_stocktake_lines_session ON stocktake_lines (session_id)",
    "CREATE INDEX ix_stocktake_lines_product ON stocktake_lines (product_id)",
    """
    CREATE TABLE stocktake_counts (
        id INTEGER NOT NULL,
        session_id INTEGER NOT NULL,
        line_id INTEGER NOT NULL,
        batch_id INTEGER NOT NULL,
        attempt_no INTEGER NOT NULL,
        counted_qty_base INTEGER NOT NULL,
        previous_qty_base INTEGER,
        counted_by INTEGER NOT NULL,
        counted_at VARCHAR(32) NOT NULL,
        notes TEXT NOT NULL,
        PRIMARY KEY (id),
        CONSTRAINT uq_stocktake_counts_line_attempt UNIQUE (line_id, attempt_no),
        FOREIGN KEY(session_id) REFERENCES stocktake_sessions (id),
        FOREIGN KEY(line_id) REFERENCES stocktake_lines (id),
        FOREIGN KEY(batch_id) REFERENCES batches (id),
        FOREIGN KEY(counted_by) REFERENCES users (id)
    )
    """,
    "CREATE INDEX ix_stocktake_counts_session ON stocktake_counts (session_id)",
)

_V3_DDL: tuple[str, ...] = (
    "ALTER TABLE suppliers ADD COLUMN notes TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE purchase_invoices ADD COLUMN due_date VARCHAR(10)",
    "ALTER TABLE purchase_invoices ADD COLUMN paid_at_purchase INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE purchase_invoices ADD COLUMN paid_at_purchase_method "
    "VARCHAR(20) NOT NULL DEFAULT 'cash'",
    "ALTER TABLE purchase_invoices ADD COLUMN paid_at_purchase_reference "
    "VARCHAR(80) NOT NULL DEFAULT ''",
    "ALTER TABLE supplier_payments ADD COLUMN business_date VARCHAR(10) NOT NULL DEFAULT ''",
    "ALTER TABLE supplier_payments ADD COLUMN reference VARCHAR(80) NOT NULL DEFAULT ''",
    "ALTER TABLE supplier_payments ADD COLUMN status VARCHAR(20) NOT NULL DEFAULT 'posted'",
    "ALTER TABLE supplier_payments ADD COLUMN idempotency_key VARCHAR(120)",
    "ALTER TABLE supplier_payments ADD COLUMN reversed_at VARCHAR(32)",
    "ALTER TABLE supplier_payments ADD COLUMN reversed_by INTEGER REFERENCES users (id)",
    "ALTER TABLE supplier_payments ADD COLUMN reversal_reason TEXT NOT NULL DEFAULT ''",
    "UPDATE supplier_payments SET business_date = substr(ts, 1, 10) WHERE business_date = ''",
    "CREATE INDEX ix_purchase_invoices_due_date ON purchase_invoices (due_date)",
    "CREATE INDEX ix_supplier_payments_supplier_date "
    "ON supplier_payments (supplier_id, business_date)",
    "CREATE INDEX ix_supplier_payments_status ON supplier_payments (status)",
    "CREATE UNIQUE INDEX ux_supplier_payments_idempotency "
    "ON supplier_payments (idempotency_key) WHERE idempotency_key IS NOT NULL",
)

_V4_DDL: tuple[str, ...] = (
    "ALTER TABLE products ADD COLUMN route VARCHAR(40) NOT NULL DEFAULT ''",
    "ALTER TABLE products ADD COLUMN pack_size VARCHAR(80) NOT NULL DEFAULT ''",
    "ALTER TABLE products ADD COLUMN atc_code VARCHAR(16) NOT NULL DEFAULT ''",
    "ALTER TABLE products ADD COLUMN registration_no VARCHAR(80) NOT NULL DEFAULT ''",
    "ALTER TABLE products ADD COLUMN storage_conditions VARCHAR(120) NOT NULL DEFAULT ''",
    """
    CREATE TABLE product_ingredients (
        id INTEGER NOT NULL,
        product_id INTEGER NOT NULL,
        name VARCHAR(160) NOT NULL,
        normalized_name VARCHAR(160) NOT NULL,
        strength_value INTEGER NOT NULL,
        strength_unit VARCHAR(16) NOT NULL,
        per_quantity INTEGER,
        per_unit VARCHAR(16),
        sort_order INTEGER NOT NULL,
        created_at VARCHAR(32) NOT NULL,
        PRIMARY KEY (id),
        CONSTRAINT uq_product_ingredient_strength
            UNIQUE (product_id, normalized_name, strength_value, strength_unit),
        FOREIGN KEY(product_id) REFERENCES products (id)
    )
    """,
    "CREATE INDEX ix_product_ingredients_product_id ON product_ingredients (product_id)",
    "CREATE INDEX ix_product_ingredients_normalized ON product_ingredients (normalized_name)",
)

_V5_DDL: tuple[str, ...] = (
    "ALTER TABLE suppliers ADD COLUMN lead_time_days INTEGER NOT NULL DEFAULT 0",
)

_V6_DDL: tuple[str, ...] = (
    "ALTER TABLE products ADD COLUMN search_name_ar VARCHAR(240) NOT NULL DEFAULT ''",
    "ALTER TABLE products ADD COLUMN search_name_en VARCHAR(240) NOT NULL DEFAULT ''",
    "ALTER TABLE products ADD COLUMN search_scientific VARCHAR(240) NOT NULL DEFAULT ''",
    "ALTER TABLE products ADD COLUMN search_code VARCHAR(80) NOT NULL DEFAULT ''",
)

_V7_DDL: tuple[str, ...] = (
    "ALTER TABLE purchase_invoices ADD COLUMN idempotency_key VARCHAR(120)",
    "CREATE UNIQUE INDEX ux_purchase_invoices_idempotency "
    "ON purchase_invoices (idempotency_key) WHERE idempotency_key IS NOT NULL",
)

_V8_DDL: tuple[str, ...] = (
    "ALTER TABLE purchase_invoices ADD COLUMN request_fingerprint VARCHAR(64)",
)

_V9_DDL: tuple[str, ...] = (
    """
    CREATE TABLE supplier_credit_entries (
        id INTEGER NOT NULL,
        uid VARCHAR(26) NOT NULL,
        supplier_id INTEGER NOT NULL,
        source_type VARCHAR(20) NOT NULL,
        source_id INTEGER,
        business_date VARCHAR(10) NOT NULL,
        ts VARCHAR(32) NOT NULL,
        amount INTEGER NOT NULL,
        remaining_amount INTEGER NOT NULL,
        status VARCHAR(20) NOT NULL,
        notes TEXT NOT NULL,
        PRIMARY KEY (id),
        CONSTRAINT uq_supplier_credit_entries_uid UNIQUE (uid),
        CONSTRAINT uq_supplier_credit_entries_source UNIQUE (source_type, source_id),
        CONSTRAINT ck_supplier_credit_entries_amounts
            CHECK (amount > 0 AND remaining_amount >= 0 AND remaining_amount <= amount),
        FOREIGN KEY(supplier_id) REFERENCES suppliers (id)
    )
    """,
    "CREATE INDEX ix_supplier_credit_entries_supplier_status "
    "ON supplier_credit_entries (supplier_id, status)",
    """
    CREATE TABLE supplier_credit_operations (
        id INTEGER NOT NULL,
        uid VARCHAR(26) NOT NULL,
        supplier_id INTEGER NOT NULL,
        operation_type VARCHAR(20) NOT NULL,
        amount INTEGER NOT NULL,
        business_date VARCHAR(10) NOT NULL,
        ts VARCHAR(32) NOT NULL,
        user_id INTEGER NOT NULL,
        invoice_id INTEGER,
        cash_movement_id INTEGER,
        idempotency_key VARCHAR(120),
        request_fingerprint VARCHAR(64) NOT NULL,
        reference VARCHAR(80) NOT NULL,
        notes TEXT NOT NULL,
        PRIMARY KEY (id),
        CONSTRAINT uq_supplier_credit_operations_uid UNIQUE (uid),
        CONSTRAINT ck_supplier_credit_operations_amount CHECK (amount > 0),
        CONSTRAINT ck_supplier_credit_operations_operation_type
            CHECK (operation_type IN ('apply', 'refund')),
        FOREIGN KEY(supplier_id) REFERENCES suppliers (id),
        FOREIGN KEY(user_id) REFERENCES users (id),
        FOREIGN KEY(invoice_id) REFERENCES purchase_invoices (id),
        FOREIGN KEY(cash_movement_id) REFERENCES cash_movements (id)
    )
    """,
    "CREATE UNIQUE INDEX ux_supplier_credit_operations_idempotency "
    "ON supplier_credit_operations (idempotency_key) WHERE idempotency_key IS NOT NULL",
    "CREATE INDEX ix_supplier_credit_operations_supplier_date "
    "ON supplier_credit_operations (supplier_id, business_date)",
    """
    CREATE TABLE supplier_credit_allocations (
        id INTEGER NOT NULL,
        operation_id INTEGER NOT NULL,
        entry_id INTEGER NOT NULL,
        invoice_id INTEGER,
        amount INTEGER NOT NULL,
        PRIMARY KEY (id),
        CONSTRAINT ck_supplier_credit_allocations_amount CHECK (amount > 0),
        FOREIGN KEY(operation_id) REFERENCES supplier_credit_operations (id),
        FOREIGN KEY(entry_id) REFERENCES supplier_credit_entries (id),
        FOREIGN KEY(invoice_id) REFERENCES purchase_invoices (id)
    )
    """,
    "CREATE INDEX ix_supplier_credit_allocations_operation_id "
    "ON supplier_credit_allocations (operation_id)",
    "CREATE INDEX ix_supplier_credit_allocations_entry_id "
    "ON supplier_credit_allocations (entry_id)",
)


_V10_DDL: tuple[str, ...] = (
    "ALTER TABLE sale_returns ADD COLUMN reversed_at VARCHAR(32)",
    "ALTER TABLE sale_returns ADD COLUMN reversed_by INTEGER REFERENCES users (id)",
    "ALTER TABLE sale_returns ADD COLUMN reversal_reason TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE purchase_returns ADD COLUMN reversed_at VARCHAR(32)",
    "ALTER TABLE purchase_returns ADD COLUMN reversed_by INTEGER REFERENCES users (id)",
    "ALTER TABLE purchase_returns ADD COLUMN reversal_reason TEXT NOT NULL DEFAULT ''",
    "CREATE INDEX ix_sale_returns_status ON sale_returns (status)",
    "CREATE INDEX ix_purchase_returns_status ON purchase_returns (status)",
)


_V11_DDL: tuple[str, ...] = (
    "ALTER TABLE manufacturers ADD COLUMN catalog_key VARCHAR(80)",
    "ALTER TABLE manufacturers ADD COLUMN catalog_source VARCHAR(20) NOT NULL DEFAULT 'local'",
    "ALTER TABLE manufacturers ADD COLUMN catalog_sequence INTEGER",
    "ALTER TABLE products ADD COLUMN catalog_global_code VARCHAR(80)",
    "ALTER TABLE products ADD COLUMN catalog_source VARCHAR(20) NOT NULL DEFAULT 'local'",
    "ALTER TABLE products ADD COLUMN catalog_sequence INTEGER",
    "ALTER TABLE products ADD COLUMN trade_status VARCHAR(20) NOT NULL DEFAULT 'active'",
    "ALTER TABLE product_units ADD COLUMN catalog_source VARCHAR(20) NOT NULL DEFAULT 'local'",
    "ALTER TABLE barcodes ADD COLUMN catalog_source VARCHAR(20) NOT NULL DEFAULT 'local'",
    "ALTER TABLE product_ingredients ADD COLUMN catalog_source "
    "VARCHAR(20) NOT NULL DEFAULT 'local'",
    "ALTER TABLE product_price_history ADD COLUMN source VARCHAR(20) NOT NULL DEFAULT 'manual'",
    "ALTER TABLE product_price_history ADD COLUMN catalog_sequence INTEGER",
    "CREATE UNIQUE INDEX ux_manufacturers_catalog_key "
    "ON manufacturers (catalog_key) WHERE catalog_key IS NOT NULL",
    "CREATE UNIQUE INDEX ux_products_catalog_global_code "
    "ON products (catalog_global_code) WHERE catalog_global_code IS NOT NULL",
    """
    CREATE TABLE catalog_state (
        id INTEGER NOT NULL,
        last_sequence INTEGER NOT NULL,
        last_package_id VARCHAR(80) NOT NULL,
        last_key_id VARCHAR(80) NOT NULL,
        last_plan_hash VARCHAR(64) NOT NULL,
        updated_at VARCHAR(32) NOT NULL,
        CONSTRAINT pk_catalog_state PRIMARY KEY (id)
    )
    """,
    """
    CREATE TABLE catalog_applied_packages (
        id INTEGER NOT NULL,
        package_id VARCHAR(80) NOT NULL,
        sequence INTEGER NOT NULL,
        key_id VARCHAR(80) NOT NULL,
        plan_hash VARCHAR(64) NOT NULL,
        applied_at VARCHAR(32) NOT NULL,
        applied_by INTEGER,
        manufacturer_count INTEGER NOT NULL,
        drug_count INTEGER NOT NULL,
        created_product_count INTEGER NOT NULL,
        updated_product_count INTEGER NOT NULL,
        skipped_count INTEGER NOT NULL,
        summary_json TEXT NOT NULL,
        CONSTRAINT pk_catalog_applied_packages PRIMARY KEY (id),
        CONSTRAINT uq_catalog_applied_packages_package_id UNIQUE (package_id),
        CONSTRAINT uq_catalog_applied_packages_sequence UNIQUE (sequence),
        CONSTRAINT fk_catalog_applied_packages_applied_by_users
            FOREIGN KEY(applied_by) REFERENCES users (id)
    )
    """,
)


_V12_DDL: tuple[_Statement, ...] = (
    _AddColumn(
        "products",
        "tax_category",
        "ALTER TABLE products ADD COLUMN tax_category "
        "VARCHAR(20) NOT NULL DEFAULT 'exempt'",
    ),
    _AddColumn(
        "sales",
        "taxable_total",
        "ALTER TABLE sales ADD COLUMN taxable_total INTEGER NOT NULL DEFAULT 0",
    ),
    _AddColumn(
        "sale_items",
        "tax_category",
        "ALTER TABLE sale_items ADD COLUMN tax_category "
        "VARCHAR(20) NOT NULL DEFAULT 'exempt'",
    ),
    _AddColumn(
        "sale_items",
        "tax_rate_bp",
        "ALTER TABLE sale_items ADD COLUMN tax_rate_bp INTEGER NOT NULL DEFAULT 0",
    ),
    _AddColumn(
        "sale_returns",
        "tax_total",
        "ALTER TABLE sale_returns ADD COLUMN tax_total INTEGER NOT NULL DEFAULT 0",
    ),
    _AddColumn(
        "sale_return_items",
        "tax_amount",
        "ALTER TABLE sale_return_items ADD COLUMN tax_amount INTEGER NOT NULL DEFAULT 0",
    ),
    _AddColumn(
        "payments",
        "sale_return_id",
        "ALTER TABLE payments ADD COLUMN sale_return_id INTEGER "
        "REFERENCES sale_returns (id)",
    ),
    "CREATE INDEX IF NOT EXISTS ix_payments_sale_return_id "
    "ON payments (sale_return_id)",
)


_V13_DDL: tuple[_Statement, ...] = (
    """
    CREATE TABLE IF NOT EXISTS credit_transactions (
        id INTEGER NOT NULL,
        uid VARCHAR(26) NOT NULL,
        customer_id INTEGER NOT NULL,
        ledger_entry_id INTEGER,
        audit_log_id INTEGER,
        ts VARCHAR(32) NOT NULL,
        business_date VARCHAR(10) NOT NULL,
        transaction_type VARCHAR(30) NOT NULL,
        debit INTEGER NOT NULL DEFAULT 0,
        credit INTEGER NOT NULL DEFAULT 0,
        balance_after INTEGER NOT NULL DEFAULT 0,
        ref_type VARCHAR(40) NOT NULL DEFAULT '',
        ref_id INTEGER,
        user_id INTEGER,
        notes TEXT NOT NULL DEFAULT '',
        PRIMARY KEY (id),
        CONSTRAINT uq_credit_transactions_uid UNIQUE (uid),
        CONSTRAINT uq_credit_transactions_ledger_entry_id UNIQUE (ledger_entry_id),
        FOREIGN KEY(customer_id) REFERENCES customers (id),
        FOREIGN KEY(ledger_entry_id) REFERENCES customer_ledger (id),
        FOREIGN KEY(audit_log_id) REFERENCES audit_log (id),
        FOREIGN KEY(user_id) REFERENCES users (id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_credit_transactions_customer_ts "
    "ON credit_transactions (customer_id, ts)",
    "CREATE INDEX IF NOT EXISTS ix_credit_transactions_audit_log_id "
    "ON credit_transactions (audit_log_id)",
)


_V14_DDL: tuple[_Statement, ...] = (
    """
    CREATE TABLE IF NOT EXISTS supplier_product_offers (
        id INTEGER NOT NULL,
        uid VARCHAR(26) NOT NULL,
        supplier_id INTEGER NOT NULL,
        product_id INTEGER NOT NULL,
        best_discount_bp INTEGER NOT NULL DEFAULT 0,
        last_discount_bp INTEGER NOT NULL DEFAULT 0,
        lowest_unit_cost_base INTEGER,
        last_unit_cost_base INTEGER,
        last_purchase_date VARCHAR(10) NOT NULL DEFAULT '',
        last_purchase_invoice_id INTEGER,
        source VARCHAR(20) NOT NULL DEFAULT 'purchase',
        notes TEXT NOT NULL DEFAULT '',
        updated_by INTEGER,
        updated_at VARCHAR(32) NOT NULL DEFAULT '',
        created_at VARCHAR(32) NOT NULL DEFAULT '',
        PRIMARY KEY (id),
        CONSTRAINT uq_supplier_product_offers_uid UNIQUE (uid),
        CONSTRAINT uq_supplier_product_offers_supplier_product
            UNIQUE (supplier_id, product_id),
        CONSTRAINT ck_supplier_product_offers_best_discount_range
            CHECK (best_discount_bp >= 0 AND best_discount_bp <= 10000),
        CONSTRAINT ck_supplier_product_offers_last_discount_range
            CHECK (last_discount_bp >= 0 AND last_discount_bp <= 10000),
        FOREIGN KEY(supplier_id) REFERENCES suppliers (id),
        FOREIGN KEY(product_id) REFERENCES products (id),
        FOREIGN KEY(last_purchase_invoice_id) REFERENCES purchase_invoices (id),
        FOREIGN KEY(updated_by) REFERENCES users (id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_supplier_product_offers_product_discount "
    "ON supplier_product_offers (product_id, best_discount_bp)",
    "CREATE INDEX IF NOT EXISTS ix_supplier_product_offers_supplier_id "
    "ON supplier_product_offers (supplier_id)",
)


def _backfill_supplier_product_offers(connection: sqlite3.Connection) -> None:
    """Build best supplier offers from posted purchase invoice lines.

    The backfill is idempotent and non-destructive: an existing offer for the
    same (supplier, product) is merged (highest discount, lowest cost, newest
    invoice date) instead of being duplicated.  Amounts are read directly from
    the exact integer storage columns; nothing in the source documents changes.
    """
    existing = {
        (int(row[0]), int(row[1])): int(row[2])
        for row in connection.execute(
            "SELECT supplier_id, product_id, id FROM supplier_product_offers"
        ).fetchall()
    }
    rows = connection.execute(
        "SELECT i.supplier_id, pi.product_id, pi.unit_cost_base, pi.qty_base, "
        "pi.line_discount, pi.line_total, i.invoice_date, i.id "
        "FROM purchase_items pi "
        "JOIN purchase_invoices i ON i.id = pi.invoice_id "
        "WHERE i.status = 'posted' "
        "ORDER BY i.invoice_date, i.id, pi.id"
    ).fetchall()
    merged: dict[tuple[int, int], dict[str, Any]] = {}
    for (
        supplier_id,
        product_id,
        unit_cost_base,
        qty_base,
        line_discount,
        line_total,
        invoice_date,
        invoice_id,
    ) in rows:
        key = (int(supplier_id), int(product_id))
        gross_storage = int(line_total or 0) + int(line_discount or 0)
        net_storage = Decimal(int(unit_cost_base or 0)) * Decimal(int(qty_base or 0)) / Decimal(
            1000
        )
        if gross_storage <= 0:
            discount_bp = 0
        else:
            raw_bp = (
                (Decimal(gross_storage) - net_storage)
                / Decimal(gross_storage)
                * Decimal(DISCOUNT_BP_SCALE)
            )
            discount_bp = max(
                0,
                min(MAX_DISCOUNT_BP, int(raw_bp.quantize(Decimal("1"), rounding=ROUND_HALF_UP))),
            )
        cost_storage = int(unit_cost_base) if unit_cost_base is not None else None
        data = merged.get(key)
        if data is None:
            merged[key] = {
                "best_discount_bp": discount_bp,
                "last_discount_bp": discount_bp,
                "lowest_cost": cost_storage,
                "last_cost": cost_storage,
                "last_date": str(invoice_date or ""),
                "invoice_id": int(invoice_id),
            }
            continue
        data["best_discount_bp"] = max(int(data["best_discount_bp"]), discount_bp)
        best_cost = data["lowest_cost"]
        if cost_storage is not None and (best_cost is None or cost_storage < int(best_cost)):
            data["lowest_cost"] = cost_storage
        if str(invoice_date or "") >= str(data["last_date"]):
            data["last_discount_bp"] = discount_bp
            data["last_cost"] = cost_storage
            data["last_date"] = str(invoice_date or "")
            data["invoice_id"] = int(invoice_id)

    now = utc_now_iso()
    for (supplier_id, product_id), data in merged.items():
        offer_id = existing.get((supplier_id, product_id))
        if offer_id is None:
            connection.execute(
                "INSERT INTO supplier_product_offers "
                "(uid, supplier_id, product_id, best_discount_bp, last_discount_bp, "
                "lowest_unit_cost_base, last_unit_cost_base, last_purchase_date, "
                "last_purchase_invoice_id, source, notes, updated_by, updated_at, "
                "created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'purchase', '', NULL, ?, ?)",
                (
                    new_uid(),
                    supplier_id,
                    product_id,
                    int(data["best_discount_bp"]),
                    int(data["last_discount_bp"]),
                    data["lowest_cost"],
                    data["last_cost"],
                    str(data["last_date"]),
                    int(data["invoice_id"]),
                    now,
                    now,
                ),
            )
            continue
        connection.execute(
            "UPDATE supplier_product_offers SET "
            "best_discount_bp = MAX(best_discount_bp, ?), "
            "lowest_unit_cost_base = CASE "
            "WHEN lowest_unit_cost_base IS NULL THEN ? "
            "WHEN ? IS NULL THEN lowest_unit_cost_base "
            "WHEN ? < lowest_unit_cost_base THEN ? "
            "ELSE lowest_unit_cost_base END, "
            "last_discount_bp = CASE WHEN last_purchase_date <= ? THEN ? "
            "ELSE last_discount_bp END, "
            "last_unit_cost_base = CASE WHEN last_purchase_date <= ? THEN ? "
            "ELSE last_unit_cost_base END, "
            "last_purchase_invoice_id = CASE WHEN last_purchase_date <= ? THEN ? "
            "ELSE last_purchase_invoice_id END, "
            "last_purchase_date = CASE WHEN last_purchase_date <= ? THEN ? "
            "ELSE last_purchase_date END "
            "WHERE id = ?",
            (
                int(data["best_discount_bp"]),
                data["lowest_cost"],
                data["lowest_cost"],
                data["lowest_cost"],
                data["lowest_cost"],
                str(data["last_date"]),
                int(data["last_discount_bp"]),
                str(data["last_date"]),
                data["last_cost"],
                str(data["last_date"]),
                int(data["invoice_id"]),
                str(data["last_date"]),
                str(data["last_date"]),
                offer_id,
            ),
        )


_LEDGER_TO_CREDIT_TRANSACTION_TYPE: dict[str, str] = {
    "opening": "opening",
    "sale": "credit_sale",
    "payment": "payment",
    "return": "credit_return",
    "return_reversal": "return_reversal",
    "void": "void",
    "writeoff": "writeoff",
}


def _backfill_credit_transactions(connection: sqlite3.Connection) -> None:
    """Mirror historical ``customer_ledger`` rows into ``credit_transactions``.

    The backfill is idempotent: rows already linked by ``ledger_entry_id`` are
    skipped.  Legacy rows keep ``audit_log_id`` empty because the original audit
    row cannot be reconstructed reliably after the fact.
    """
    existing = {
        int(row[0])
        for row in connection.execute(
            "SELECT ledger_entry_id FROM credit_transactions "
            "WHERE ledger_entry_id IS NOT NULL"
        ).fetchall()
    }
    rows = connection.execute(
        "SELECT id, customer_id, ts, business_date, entry_type, debit, credit, "
        "ref_type, ref_id, user_id, notes FROM customer_ledger "
        "ORDER BY customer_id, ts, id"
    ).fetchall()
    running_customer: int | None = None
    running_balance = 0
    for (
        ledger_id,
        customer_id,
        ts,
        business_date,
        entry_type,
        debit,
        credit,
        ref_type,
        ref_id,
        user_id,
        notes,
    ) in rows:
        if int(customer_id) != running_customer:
            running_customer = int(customer_id)
            running_balance = 0
        running_balance += int(debit or 0) - int(credit or 0)
        if int(ledger_id) in existing:
            continue
        transaction_type = _LEDGER_TO_CREDIT_TRANSACTION_TYPE.get(
            str(entry_type), str(entry_type)
        )
        connection.execute(
            "INSERT INTO credit_transactions "
            "(uid, customer_id, ledger_entry_id, audit_log_id, ts, business_date, "
            "transaction_type, debit, credit, balance_after, ref_type, ref_id, "
            "user_id, notes) "
            "VALUES (?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                new_uid(),
                int(customer_id),
                int(ledger_id),
                str(ts or ""),
                str(business_date or ""),
                transaction_type,
                int(debit or 0),
                int(credit or 0),
                running_balance,
                str(ref_type or ""),
                int(ref_id) if ref_id is not None else None,
                int(user_id) if user_id is not None else None,
                str(notes or ""),
            ),
        )


def _backfill_tax_and_returns(connection: sqlite3.Connection) -> None:
    """Normalize tax categories and snapshot legacy taxable totals exactly."""
    connection.execute(
        "UPDATE products SET tax_category = 'exempt' "
        "WHERE tax_category IS NULL OR tax_category = '' "
        "OR tax_category NOT IN ('exempt', 'inclusive', 'exclusive')"
    )
    connection.execute(
        "UPDATE sales SET taxable_total = COALESCE("
        "(SELECT SUM(sale_items.line_total) FROM sale_items "
        "WHERE sale_items.sale_id = sales.id), 0)"
    )


def _backfill_catalog_sync(connection: sqlite3.Connection) -> None:
    """Default existing local catalogue rows and seed the single catalog state row."""
    connection.execute(
        "UPDATE manufacturers SET catalog_source = 'local' "
        "WHERE catalog_source IS NULL OR catalog_source = ''"
    )
    connection.execute(
        "UPDATE products SET catalog_source = 'local', trade_status = 'active' "
        "WHERE catalog_source IS NULL OR catalog_source = '' OR trade_status IS NULL "
        "OR trade_status = ''"
    )
    for table in ("product_units", "barcodes", "product_ingredients"):
        connection.execute(
            f"UPDATE {table} SET catalog_source = 'local' "
            "WHERE catalog_source IS NULL OR catalog_source = ''"
        )
    connection.execute(
        "UPDATE product_price_history SET source = 'manual' WHERE source IS NULL OR source = ''"
    )
    exists = connection.execute("SELECT 1 FROM catalog_state WHERE id = 1").fetchone()
    if exists is None:
        connection.execute(
            "INSERT INTO catalog_state "
            "(id, last_sequence, last_package_id, last_key_id, last_plan_hash, updated_at) "
            "VALUES (1, 0, '', '', '', ?)",
            (utc_now_iso(),),
        )


def _backfill_product_search_keys(connection: sqlite3.Connection) -> None:
    """Fill the derived search keys for rows that predate schema v6.

    The original name columns are read only.  ``fold_search_text`` is the same
    function the ORM listener uses, so old and new rows produce identical keys.
    """
    rows = connection.execute(
        "SELECT id, name_ar, name_en, scientific_name, internal_code FROM products"
    ).fetchall()
    connection.executemany(
        "UPDATE products SET search_name_ar = ?, search_name_en = ?, "
        "search_scientific = ?, search_code = ? WHERE id = ?",
        [
            (
                fold_search_text(name_ar or ""),
                fold_search_text(name_en or ""),
                fold_search_text(scientific or ""),
                fold_search_text(code or ""),
                product_id,
            )
            for product_id, name_ar, name_en, scientific, code in rows
        ],
    )


def _backfill_supplier_credits(connection: sqlite3.Connection) -> None:
    """Create v9 credit origins from historical payments and returns only.

    Neither ``supplier_ledger`` nor ``purchase_invoices`` is rewritten: the
    backfill only inserts append-only credit-origin rows so previously hidden
    overpayments and return excesses become explicitly usable.  Amounts are
    copied from the exact integer storage columns.
    """
    payment_rows = connection.execute(
        "SELECT p.id, p.supplier_id, p.business_date, p.ts, p.amount, p.reference, "
        "COALESCE((SELECT SUM(a.amount) FROM supplier_payment_allocations a "
        "WHERE a.payment_id = p.id), 0) "
        "FROM supplier_payments p WHERE p.status = 'posted' ORDER BY p.id"
    ).fetchall()
    for payment_id, supplier_id, business_date, ts, amount, reference, allocated in payment_rows:
        unallocated = int(amount) - int(allocated)
        if unallocated <= 0:
            continue
        notes = "رصيد دائن مرحّل من دفعة مورد سابقة"
        if str(reference or "").strip():
            notes = f"{notes} — {str(reference).strip()}"
        business_day = str(business_date or "")[:10] or str(ts or "")[:10]
        connection.execute(
            "INSERT INTO supplier_credit_entries "
            "(uid, supplier_id, source_type, source_id, business_date, ts, amount, "
            "remaining_amount, status, notes) VALUES (?, ?, 'payment', ?, ?, ?, ?, ?, "
            "'active', ?)",
            (
                new_uid(),
                int(supplier_id),
                int(payment_id),
                business_day,
                str(ts or ""),
                unallocated,
                unallocated,
                notes,
            ),
        )

    invoice_rows = connection.execute(
        "SELECT i.id, i.total, i.paid_total FROM purchase_invoices i "
        "WHERE i.status = 'posted' AND EXISTS ("
        "SELECT 1 FROM purchase_returns r WHERE r.invoice_id = i.id AND r.status = 'posted') "
        "ORDER BY i.id"
    ).fetchall()
    for invoice_id, invoice_total, invoice_paid in invoice_rows:
        returns = connection.execute(
            "SELECT r.id, r.supplier_id, r.total, r.ts, r.reason FROM purchase_returns r "
            "WHERE r.invoice_id = ? AND r.status = 'posted' ORDER BY r.ts, r.id",
            (int(invoice_id),),
        ).fetchall()
        returned_so_far = 0
        for return_id, supplier_id, return_total, ts, reason in returns:
            due_before = int(invoice_total) - int(invoice_paid) - returned_so_far
            if due_before < 0:
                due_before = 0
            excess = int(return_total) - due_before
            if excess > 0:
                connection.execute(
                    "INSERT INTO supplier_credit_entries "
                    "(uid, supplier_id, source_type, source_id, business_date, ts, amount, "
                    "remaining_amount, status, notes) VALUES (?, ?, 'return', ?, ?, ?, ?, ?, "
                    "'active', ?)",
                    (
                        new_uid(),
                        int(supplier_id),
                        int(return_id),
                        str(ts or "")[:10],
                        str(ts or ""),
                        excess,
                        excess,
                        str(reason or "").strip() or "رصيد دائن مرحّل من مرتجع شراء سابق",
                    ),
                )
            returned_so_far += int(return_total)


_STEPS: dict[int, tuple[_Statement, ...]] = {
    1: _V2_DDL,
    2: _V3_DDL,
    3: _V4_DDL,
    4: _V5_DDL,
    5: _V6_DDL,
    6: _V7_DDL,
    7: _V8_DDL,
    8: _V9_DDL,
    9: _V10_DDL,
    10: _V11_DDL,
    11: _V12_DDL,
    12: _V13_DDL,
    13: _V14_DDL,
}

_BACKFILLS: dict[int, Callable[[sqlite3.Connection], None]] = {
    6: _backfill_product_search_keys,
    9: _backfill_supplier_credits,
    11: _backfill_catalog_sync,
    12: _backfill_tax_and_returns,
    13: _backfill_credit_transactions,
    14: _backfill_supplier_product_offers,
}

__all__ = [
    "FaultHook",
    "MigrationError",
    "MigrationResult",
    "migrate_if_needed",
    "read_schema_version",
]
