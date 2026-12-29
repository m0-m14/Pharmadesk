"""Composition root: builds the database, services and the signed-in actor."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from pharmadesk.application.audit import verify_audit_chain
from pharmadesk.application.audit_service import AuditService
from pharmadesk.application.auth_service import AuthService
from pharmadesk.application.backup_service import BackupService
from pharmadesk.application.cash_service import CashService
from pharmadesk.application.catalog_keys import CatalogKeyring
from pharmadesk.application.catalog_online import HttpCatalogClient
from pharmadesk.application.catalog_service import CatalogService
from pharmadesk.application.catalog_sync_service import CatalogSyncService
from pharmadesk.application.clock_guard import ClockGuard, ClockVerdict
from pharmadesk.application.customer_service import CustomerService
from pharmadesk.application.dashboard_service import DashboardService
from pharmadesk.application.errors import AuthenticationError
from pharmadesk.application.import_service import ImportService
from pharmadesk.application.inventory_service import InventoryService
from pharmadesk.application.licensing import LicenseService
from pharmadesk.application.permissions import Actor
from pharmadesk.application.purchasing_service import PurchasingService
from pharmadesk.application.replenishment_service import ReplenishmentService
from pharmadesk.application.report_service import ReportService
from pharmadesk.application.sales_service import PosService, SalesService
from pharmadesk.application.scanning import ScanConfig
from pharmadesk.application.settings_service import SettingsService
from pharmadesk.application.stocktake_service import StocktakeService
from pharmadesk.application.update_service import UpdateService
from pharmadesk.bootstrap.paths import WorkspacePaths
from pharmadesk.domain.clock import Clock, SystemClock
from pharmadesk.infrastructure.persistence.session import Database

DATABASE_FILE_NAME = "pharmadesk.db"


@dataclass
class AppContainer:
    """One wired application instance; services own short-lived sessions."""

    paths: WorkspacePaths
    db: Database
    clock: Clock
    clock_guard: ClockGuard
    auth: AuthService
    settings: SettingsService
    catalog: CatalogService
    catalog_keyring: CatalogKeyring
    catalog_sync: CatalogSyncService
    catalog_online: HttpCatalogClient
    inventory: InventoryService
    stocktake: StocktakeService
    purchasing: PurchasingService
    replenishment: ReplenishmentService
    customers: CustomerService
    cash: CashService
    sales: SalesService
    pos: PosService
    reports: ReportService
    dashboard: DashboardService
    backup: BackupService
    updates: UpdateService
    importer: ImportService
    audit: AuditService
    licensing: LicenseService
    actor: Actor | None = field(default=None)
    audit_chain_ok: bool = True
    audit_chain_message: str = ""

    @classmethod
    def create(cls, paths: WorkspacePaths, *, clock: Clock | None = None) -> AppContainer:
        return cls.for_database(paths, paths.data / DATABASE_FILE_NAME, clock=clock)

    @classmethod
    def for_database(
        cls,
        paths: WorkspacePaths,
        database_path: Path | str,
        *,
        clock: Clock | None = None,
    ) -> AppContainer:
        db = Database(database_path, clock=clock or SystemClock())
        clock = db.clock
        fresh = db.is_memory
        if not fresh:
            path = db.path
            fresh = not path.exists() or path.stat().st_size == 0
        if fresh:
            db.create_schema()
        elif db.schema_version() is None and db.is_interrupted_initialization():
            # A crash between ``create_all`` and the seed transaction leaves an
            # empty, versionless database.  Initialising it again is idempotent
            # and lets the user recover instead of failing on every launch.
            db.create_schema()
        else:
            # Existing databases are upgraded forward-only after a verified
            # backup; a database newer than this binary is refused.
            db.migrate_if_needed(paths.backups)
        db.verify_schema()
        clock_guard = ClockGuard(db, clock, enforce_monotonic=isinstance(clock, SystemClock))
        clock_guard.initialize()
        with db.read() as session:
            audit_chain_ok, audit_chain_message = verify_audit_chain(session)
        purchasing = PurchasingService(db, clock, clock_guard=clock_guard)
        catalog_keyring = CatalogKeyring.from_env()
        catalog_online = HttpCatalogClient.from_env()
        return cls(
            paths=paths,
            db=db,
            clock=clock,
            clock_guard=clock_guard,
            auth=AuthService(db, clock),
            settings=SettingsService(db),
            catalog=CatalogService(db, clock),
            catalog_keyring=catalog_keyring,
            catalog_sync=CatalogSyncService(
                db,
                clock,
                keyring=catalog_keyring,
                online=catalog_online,
                staging_dir=paths.tmp / "catalog_updates",
            ),
            catalog_online=catalog_online,
            inventory=InventoryService(db, clock, clock_guard=clock_guard),
            stocktake=StocktakeService(db, clock, clock_guard=clock_guard),
            purchasing=purchasing,
            replenishment=ReplenishmentService(db, clock, purchasing=purchasing),
            customers=CustomerService(db, clock, clock_guard=clock_guard),
            cash=CashService(db, clock, clock_guard=clock_guard),
            sales=SalesService(db, clock, clock_guard=clock_guard),
            pos=PosService(db, clock),
            reports=ReportService(db, clock),
            dashboard=DashboardService(db, clock),
            backup=BackupService(db, paths, clock),
            updates=UpdateService(db, paths, clock),
            importer=ImportService(db, clock, clock_guard=clock_guard),
            audit=AuditService(db),
            licensing=LicenseService(db, clock),
            audit_chain_ok=audit_chain_ok,
            audit_chain_message=audit_chain_message,
        )

    # ------------------------------------------------------------------ auth
    def is_first_run(self) -> bool:
        return self.auth.user_count() == 0

    def create_initial_admin(self, *, full_name: str, username: str, password: str) -> Actor:
        self.actor = self.auth.create_initial_admin(
            full_name=full_name, username=username, password=password
        )
        return self.actor

    def login(self, username: str, password: str) -> Actor:
        self.actor = self.auth.authenticate(username, password)
        return self.actor

    def logout(self) -> None:
        self.actor = None

    def require_actor(self) -> Actor:
        if self.actor is None:
            raise AuthenticationError("يجب تسجيل الدخول أولًا")
        return self.actor

    # ----------------------------------------------------------------- clock
    def clock_status(self) -> ClockVerdict:
        return self.clock_guard.status()

    def correct_clock(
        self,
        *,
        reason: str,
        verified_source: str,
        backup_ref: str = "",
    ) -> ClockVerdict:
        return self.clock_guard.correct(
            self.require_actor(),
            reason=reason,
            verified_source=verified_source,
            backup_ref=backup_ref,
        )

    # -------------------------------------------------------------- scanner
    def scanner_config(self) -> ScanConfig:
        terminator = self.settings.get_str("barcode.terminator", "enter")
        if terminator not in {"enter", "tab", "both"}:
            terminator = "enter"
        return ScanConfig(
            min_length=max(1, self.settings.get_int("barcode.min_length", 6)),
            max_gap_ms=max(10, self.settings.get_int("barcode.max_gap_ms", 60)),
            terminator=terminator,
            prefix=self.settings.get_str("barcode.prefix", ""),
            suffix=self.settings.get_str("barcode.suffix", ""),
            duplicate_window_ms=max(0, self.settings.get_int("barcode.duplicate_window_ms", 250)),
        )

    # --------------------------------------------------------------- lifecycle
    def close(self) -> None:
        self.logout()
        self.db.close()
