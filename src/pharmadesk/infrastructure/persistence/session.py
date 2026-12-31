"""SQLite engine, PRAGMAs, transactions and first-run seeding.

Every timestamp and business date written by the persistence helpers is derived
from the injected :class:`~pharmadesk.domain.clock.Clock`.  The clock is bound
to the active unit of work through a :class:`~contextvars.ContextVar`, so a
service transaction can never mix the guarded application clock with the raw
operating-system clock.  Code that runs outside a transaction falls back to
:class:`~pharmadesk.domain.clock.SystemClock`, which preserves the historical
behaviour for scripts and one-off tooling.
"""

from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC
from pathlib import Path
from typing import TYPE_CHECKING

from sqlalchemy import Engine, create_engine, event, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from pharmadesk.application.errors import BusyDatabaseError
from pharmadesk.application.permissions import (
    PERMISSION_LABELS,
    ROLE_LABELS,
    ROLE_PERMISSIONS,
)
from pharmadesk.domain.clock import Clock, SystemClock
from pharmadesk.infrastructure.persistence.models import (
    AppMeta,
    Base,
    Cashbox,
    CatalogState,
    Permission,
    Role,
    RolePermission,
    Setting,
)
from pharmadesk.infrastructure.persistence.retry import (
    RETRY_BASE_DELAY_SECONDS,
    RETRY_MAX_DELAY_SECONDS,
    WRITE_ATTEMPTS,
    is_lock_error,
    retry_delay,
)

if TYPE_CHECKING:
    from pharmadesk.infrastructure.persistence.migrations import MigrationResult

CURRENT_SCHEMA_VERSION = 14
APP_VERSION = "0.1.0"
LOGGER = logging.getLogger("pharmadesk.persistence")
#: Official catalogue package source.  Stored with a trailing slash; the HTTP
#: client normalizes it to ``https://m0-m14.github.io/Pharmadesk``.
DEFAULT_CATALOG_URL = "https://m0-m14.github.io/Pharmadesk/"

DEFAULT_SETTINGS: dict[str, object] = {
    "pharmacy.name": "صيدلية",
    "pharmacy.phone": "",
    "pharmacy.address": "",
    "pharmacy.license_no": "",
    "pharmacy.cr_no": "",
    "pharmacy.tax_id": "",
    "sales.require_open_shift": True,
    "expiry.warning_days": 90,
    "barcode.min_length": 6,
    "barcode.max_gap_ms": 60,
    "barcode.terminator": "enter",
    "barcode.prefix": "",
    "barcode.suffix": "",
    "barcode.duplicate_window_ms": 250,
    "backup.retention_days": 30,
    "backup.retention_monthly": 12,
    "backup.external_dir": "",
    "dashboard.dormant_days": 60,
    "dashboard.sales_lookback_days": 30,
    "receipt.footer": "شكرًا لتعاملكم معنا",
    # Printable widths measured on the real printer.  Empty means *not
    # calibrated*: the nominal roll width is never assumed to be printable.
    "receipt.printable_width_80mm": "",
    "receipt.printable_width_58mm": "",
    "credit.overpayment_policy": "reject",
    "tax.rate_bp": 0,
    "receipt.show_tax": True,
    "receipt.show_discount": True,
    # Online catalogue updates are checked silently against the official
    # source by default; automatic apply stays off until explicitly enabled.
    "catalog.auto_check_enabled": True,
    "catalog.online_url": DEFAULT_CATALOG_URL,
    "catalog.auto_apply_enabled": False,
    "daily_report.branch_name": "",
    "daily_report.whatsapp_phone": "",
    "daily_report.telegram_bot_token": "",
    "daily_report.telegram_chat_id": "",
    "ui.sidebar.mode": "expanded",
}


class SchemaCompatibilityError(RuntimeError):
    """The database schema version is not supported by this binary."""


_ACTIVE_CLOCK: ContextVar[Clock | None] = ContextVar("pharmadesk_active_clock", default=None)

#: Nesting depth of :meth:`Database.write_transaction`.  Clock incidents detected
#: inside the body are queued rather than written immediately, because the write
#: lock is held; they are flushed once the outermost write transaction ends.
_WRITE_DEPTH: ContextVar[int] = ContextVar("pharmadesk_write_depth", default=0)


def current_clock() -> Clock:
    """Return the clock of the active unit of work, or the system clock."""
    return _ACTIVE_CLOCK.get() or SystemClock()


@contextmanager
def clock_scope(clock: Clock) -> Iterator[None]:
    """Bind ``clock`` to the current context for the duration of one unit of work."""
    token = _ACTIVE_CLOCK.set(clock)
    try:
        yield
    finally:
        _ACTIVE_CLOCK.reset(token)


def utc_now_iso(clock: Clock | None = None) -> str:
    """Return the current UTC instant as a millisecond ISO-8601 string."""
    instant = (clock or current_clock()).now()
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=UTC)
    return instant.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def local_today_iso(clock: Clock | None = None) -> str:
    """Return the business day of the active clock as an ISO date."""
    return (clock or current_clock()).today().isoformat()


def _configure_connection(dbapi_connection: object, _record: object, *, memory: bool) -> None:
    cursor = dbapi_connection.cursor()  # type: ignore[attr-defined]
    try:
        cursor.execute("PRAGMA foreign_keys = ON")
        cursor.execute("PRAGMA busy_timeout = 5000")
        cursor.execute("PRAGMA temp_store = MEMORY")
        cursor.execute("PRAGMA trusted_schema = OFF")
        cursor.execute("PRAGMA synchronous = FULL")
        if not memory:
            cursor.execute("PRAGMA journal_mode = WAL")
            cursor.execute("PRAGMA wal_autocheckpoint = 1000")
    finally:
        cursor.close()


class Database:
    """Owns one SQLite file and creates short-lived transactional sessions."""

    def __init__(
        self,
        path: Path | str,
        *,
        clock: Clock | None = None,
        write_attempts: int = WRITE_ATTEMPTS,
        retry_base_delay: float = RETRY_BASE_DELAY_SECONDS,
        retry_max_delay: float = RETRY_MAX_DELAY_SECONDS,
    ) -> None:
        if write_attempts < 1:
            raise ValueError("write_attempts must be at least 1")
        self.path = Path(path)
        self.clock = clock or SystemClock()
        self.write_attempts = write_attempts
        self.retry_base_delay = retry_base_delay
        self.retry_max_delay = retry_max_delay
        #: Serialises write transactions *inside this process*.  SQLite's busy
        #: handler is a randomised sleep/retry loop, so a thread competing with
        #: several others can starve past the busy timeout even though every
        #: transaction is short.  Parking the losers on a mutex (instead of
        #: letting them race for the file lock) keeps the bounded SQLite retry
        #: for *cross-process* contention only.  Re-entrant because a write
        #: transaction may legitimately be nested in the same thread.
        self._write_lock = threading.RLock()
        self.is_memory = str(path) == ":memory:"
        if self.is_memory:
            self.engine: Engine = create_engine(
                "sqlite+pysqlite:///:memory:",
                future=True,
                poolclass=StaticPool,
                connect_args={"check_same_thread": False},
            )
        else:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.engine = create_engine(
                f"sqlite+pysqlite:///{self.path}",
                future=True,
                connect_args={"check_same_thread": False},
            )
        memory = self.is_memory
        event.listen(
            self.engine,
            "connect",
            lambda connection, record: _configure_connection(connection, record, memory=memory),
        )
        self._factory: sessionmaker[Session] = sessionmaker(
            bind=self.engine, expire_on_commit=False, future=True
        )

    @classmethod
    def in_memory(cls, *, clock: Clock | None = None) -> Database:
        return cls(":memory:", clock=clock)

    @contextmanager
    def transaction(self) -> Iterator[Session]:
        session = self._factory()
        try:
            with clock_scope(self.clock), session.begin():
                yield session
        finally:
            session.close()
            self._flush_clock_incidents()

    @contextmanager
    def write_transaction(self) -> Iterator[Session]:
        """Open a transaction that takes the SQLite write lock immediately.

        ``session.begin()`` alone issues a *deferred* ``BEGIN``: two connections
        can both read a row that does not exist yet and then race to insert it.
        ``BEGIN IMMEDIATE`` acquires the write lock up front (honouring the
        ``busy_timeout``), so a check-then-insert inside this block is atomic
        across connections.  The block commits on success and rolls back on any
        exception, exactly like :meth:`transaction`.

        Lock contention from *other processes* is retried with exponential
        backoff, but only around ``BEGIN IMMEDIATE`` itself.  Application code
        runs after the write lock is held, so a retry can never replay a sale, a
        collection or a stock movement.  When the budget is exhausted
        :class:`BusyDatabaseError` is raised and nothing from this unit of work
        has been persisted.  Writers in the same process first queue on
        ``_write_lock`` so they do not starve each other inside SQLite's
        randomised busy handler.
        """
        last_error: BaseException | None = None
        depth_token = _WRITE_DEPTH.set(_WRITE_DEPTH.get() + 1)
        with self._write_lock:
            try:
                for attempt in range(1, self.write_attempts + 1):
                    session = self._factory()
                    try:
                        with clock_scope(self.clock):
                            session.begin()
                            try:
                                self._begin_immediate(session)
                            except OperationalError as exc:
                                if not is_lock_error(exc):
                                    raise
                                last_error = exc
                            else:
                                try:
                                    yield session
                                    session.commit()
                                except OperationalError as exc:
                                    # The body already ran, so it must not be
                                    # replayed; rollback happens in the finally.
                                    if is_lock_error(exc):
                                        raise BusyDatabaseError() from exc
                                    raise
                                return
                    finally:
                        session.close()
                    if attempt < self.write_attempts:
                        time.sleep(
                            retry_delay(
                                attempt,
                                base=self.retry_base_delay,
                                maximum=self.retry_max_delay,
                            )
                        )
                raise BusyDatabaseError() from last_error
            finally:
                _WRITE_DEPTH.reset(depth_token)
                self._flush_clock_incidents()

    def _flush_clock_incidents(self) -> None:
        """Write clock incidents queued while the write lock was held."""
        if _WRITE_DEPTH.get():
            # A nested unit of work; the outermost one flushes after releasing.
            return
        from pharmadesk.application.clock_guard import flush_pending_incidents

        flush_pending_incidents()

    @staticmethod
    def _begin_immediate(session: Session) -> None:
        session.connection().exec_driver_sql("BEGIN IMMEDIATE")

    @contextmanager
    def read(self) -> Iterator[Session]:
        session = self._factory()
        try:
            with clock_scope(self.clock):
                yield session
        finally:
            session.close()

    def create_schema(self) -> None:
        Base.metadata.create_all(self.engine)
        with self.transaction() as session:
            ensure_audit_guards(session)
            seed_database(session)

    def schema_version(self) -> int | None:
        """Return the stored schema version, or ``None`` for a fresh file."""
        from pharmadesk.infrastructure.persistence.migrations import read_schema_version

        return read_schema_version(self)

    def is_interrupted_initialization(self) -> bool:
        """Detect a file left behind by a crash during the very first run.

        ``create_schema`` commits ``create_all`` before it seeds the reference
        rows, so an interruption between the two leaves every table present but
        completely empty and without ``schema_version``.  Such a file must be
        initialised again; it is not a legacy database that needs migrating.
        A file that already holds any row is never treated this way.
        """
        with self.engine.connect() as connection:
            tables = {
                str(row[0])
                for row in connection.exec_driver_sql(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            if not {"users", "app_meta"} <= tables:
                return False
            for table in sorted(tables):
                if table.startswith("sqlite_"):
                    continue
                quoted = table.replace('"', '""')
                if connection.exec_driver_sql(f'SELECT 1 FROM "{quoted}" LIMIT 1').scalar():
                    return False
        return True

    def migrate_if_needed(
        self,
        backup_dir: Path | str,
        *,
        fault_hook: Callable[[int], None] | None = None,
        integrity_probe: Callable[[int], str | None] | None = None,
    ) -> MigrationResult | None:
        """Run forward-only migrations when the file is older than this binary.

        Imported lazily to avoid a module cycle with the backup service, which
        itself imports this module for the current schema version.
        """
        from pharmadesk.infrastructure.persistence.migrations import migrate_if_needed

        return migrate_if_needed(
            self,
            backup_dir,
            fault_hook=fault_hook,
            integrity_probe=integrity_probe,
        )

    def verify_schema(self) -> None:
        with self.engine.connect() as connection:
            check = connection.exec_driver_sql("PRAGMA quick_check").scalar()
            if check != "ok":
                raise SchemaCompatibilityError(f"فحص سلامة قاعدة البيانات فشل: {check}")
            row = connection.execute(
                text("SELECT value FROM app_meta WHERE key = 'schema_version'")
            ).scalar()
        if row is None:
            return
        version = int(row)
        if version > CURRENT_SCHEMA_VERSION:
            raise SchemaCompatibilityError(
                f"قاعدة البيانات أحدث من البرنامج المثبّت. مطلوب إصدار مخطط {version} أو أحدث."
            )
        if version < CURRENT_SCHEMA_VERSION:
            raise SchemaCompatibilityError(
                "قاعدة البيانات أقدم من البرنامج. "
                f"يلزم ترقية المخطط من {version} إلى {CURRENT_SCHEMA_VERSION}."
            )
        # Additive permission additions must reach an existing pilot database.
        # Only newly introduced permissions are granted defaults, so a manually
        # removed legacy permission is never silently restored.
        with self.transaction() as session:
            ensure_audit_guards(session)
            ensure_permission_catalogue(session)

    def integrity_check(self) -> tuple[bool, str]:
        with self.engine.connect() as connection:
            check = connection.exec_driver_sql("PRAGMA integrity_check").scalar()
        return check == "ok", str(check)

    def close(self) -> None:
        self.engine.dispose()


def ensure_audit_guards(session: Session) -> None:
    """Refuse UPDATE/DELETE on the audit trail at the SQLite level.

    These triggers stop accidental or in-application silent modification.  A
    user with direct file access can still drop them or rewrite the file, so the
    hash chain remains the primary tamper-evidence mechanism and is verified on
    every startup and in the audit screen.
    """
    connection = session.connection()
    for operation in ("UPDATE", "DELETE"):
        connection.exec_driver_sql(
            f"CREATE TRIGGER IF NOT EXISTS audit_log_no_{operation.lower()} "
            f"BEFORE {operation} ON audit_log "
            "BEGIN "
            "SELECT RAISE(ABORT, 'audit_log is append-only'); "
            "END"
        )


def ensure_permission_catalogue(session: Session) -> None:
    """Insert newly introduced permissions and grant their role defaults.

    Existing role grants are never revoked or recreated; only a permission code
    that did not exist in the database is linked to the roles whose defaults
    include it.
    """
    new_codes: set[str] = set()
    for code, label in PERMISSION_LABELS.items():
        permission = session.get(Permission, code)
        if permission is None:
            session.add(Permission(code=code, name_ar=label))
            new_codes.add(code)
        else:
            permission.name_ar = label
    if not new_codes:
        return
    session.flush()
    role_by_code = {role.code: role for role in session.scalars(select(Role)).all()}
    for role_code, permissions in ROLE_PERMISSIONS.items():
        role = role_by_code.get(role_code)
        if role is None:
            continue
        for permission_code in sorted(new_codes & permissions):
            if session.get(RolePermission, (role.id, permission_code)) is None:
                session.add(RolePermission(role_id=role.id, permission_id=permission_code))


def seed_database(session: Session) -> None:
    """Seed roles, permissions, settings and the default cashbox exactly once."""
    for code, label in ROLE_LABELS.items():
        role = session.scalar(select(Role).where(Role.code == code))
        if role is None:
            role = Role(code=code, name_ar=label, is_system=True)
            session.add(role)
            session.flush()
        else:
            role.name_ar = label
    for code, label in PERMISSION_LABELS.items():
        permission = session.get(Permission, code)
        if permission is None:
            session.add(Permission(code=code, name_ar=label))
        else:
            permission.name_ar = label
    session.flush()
    role_by_code = {role.code: role for role in session.scalars(select(Role)).all()}
    for role_code, permissions in ROLE_PERMISSIONS.items():
        role = role_by_code[role_code]
        existing = {
            link.permission_id
            for link in session.scalars(
                select(RolePermission).where(RolePermission.role_id == role.id)
            ).all()
        }
        for permission_code in sorted(permissions - existing):
            session.add(RolePermission(role_id=role.id, permission_id=permission_code))

    if session.get(AppMeta, "schema_version") is None:
        session.add(AppMeta(key="schema_version", value=str(CURRENT_SCHEMA_VERSION)))
    if session.get(AppMeta, "install_id") is None:
        session.add(AppMeta(key="install_id", value=str(uuid.uuid4())))
    if session.get(AppMeta, "device_id") is None:
        session.add(AppMeta(key="device_id", value=str(uuid.uuid4())))
    if session.get(AppMeta, "db_created_at") is None:
        session.add(AppMeta(key="db_created_at", value=utc_now_iso()))

    timestamp = utc_now_iso()
    for key, value in DEFAULT_SETTINGS.items():
        if session.get(Setting, key) is None:
            session.add(
                Setting(
                    key=key,
                    value_json=json.dumps(value, ensure_ascii=False),
                    updated_at=timestamp,
                )
            )
    if session.scalar(select(Cashbox).limit(1)) is None:
        session.add(Cashbox(name="الخزينة الرئيسية", is_default=True))
    if session.get(CatalogState, 1) is None:
        session.add(
            CatalogState(
                id=1,
                last_sequence=0,
                last_package_id="",
                last_key_id="",
                last_plan_hash="",
                updated_at=timestamp,
            )
        )


def get_setting(session: Session, key: str, default: object = None) -> object:
    setting = session.get(Setting, key)
    if setting is None:
        return DEFAULT_SETTINGS.get(key, default)
    try:
        return json.loads(setting.value_json)
    except json.JSONDecodeError:
        return setting.value_json


def set_setting(session: Session, key: str, value: object, user_id: int | None = None) -> None:
    setting = session.get(Setting, key)
    encoded = json.dumps(value, ensure_ascii=False)
    if setting is None:
        session.add(
            Setting(key=key, value_json=encoded, updated_at=utc_now_iso(), updated_by=user_id)
        )
    else:
        setting.value_json = encoded
        setting.updated_at = utc_now_iso()
        setting.updated_by = user_id


def next_sequence(session: Session, name: str, period: str | None = None) -> str:
    """Allocate the next document number inside the posting transaction."""
    from pharmadesk.infrastructure.persistence.models import Sequence

    year = period or current_clock().today().strftime("%Y")
    row = session.get(Sequence, (name, year))
    if row is None:
        row = Sequence(name=name, period=year, last_value=0)
        session.add(row)
        session.flush()
    row.last_value += 1
    session.flush()
    return f"{name}-{year}-{row.last_value:06d}"
