"""CLK-02: one guarded clock supplies every persisted timestamp and business date.

The fixed instant is deliberately chosen so that the UTC calendar day
(2031-03-04) differs from the local business day (2031-03-05) in Egypt
(UTC+02:00).  A write that still read the operating system clock, or that used
the raw UTC date, would therefore be visible as the wrong day.
"""

from __future__ import annotations

import json
import zipfile
from datetime import UTC, date, datetime
from pathlib import Path
from typing import cast

from openpyxl import Workbook
from sqlalchemy import select
from tests.support import add_product, add_supplier, open_shift, stock_in

from pharmadesk.application.audit import verify_audit_chain
from pharmadesk.application.backup_service import MANIFEST_NAME
from pharmadesk.application.permissions import Actor
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.bootstrap.paths import WorkspacePaths
from pharmadesk.domain.clock import FixedClock
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.infrastructure.persistence.models import (
    AuditLog,
    BackupLog,
    Batch,
    ImportJob,
    Product,
    PurchaseInvoice,
    Sale,
    Setting,
    Shift,
    StockMovement,
    Supplier,
    User,
)
from pharmadesk.ui.main_window import MainWindow
from pharmadesk.ui.pages.reports import ReportsPage

BUSINESS_DAY = date(2031, 3, 5)
INSTANT = datetime(2031, 3, 4, 22, 30, tzinfo=UTC)
OFFSET_MINUTES = 120
ISO_TS = "2031-03-04T22:30:00.000Z"
IMPORT_HEADERS = [
    "الاسم العربي",
    "الاسم الانجليزي",
    "الباركود",
    "سعر البيع",
    "سعر الشراء",
    "الكمية الافتتاحية",
    "التشغيلة",
    "تاريخ الصلاحية",
]


def _fixed_clock() -> FixedClock:
    return FixedClock(
        current=BUSINESS_DAY,
        current_instant=INSTANT,
        offset_minutes=OFFSET_MINUTES,
    )


def _workspace(value: object) -> WorkspacePaths:
    assert isinstance(value, WorkspacePaths)
    return value


def _seed_business(clock: FixedClock, paths: WorkspacePaths) -> tuple[AppContainer, Actor, int]:
    app = AppContainer.create(paths, clock=clock)
    admin = app.create_initial_admin(
        full_name="مدير النظام", username="admin", password="StrongPass1"
    )
    supplier_id = add_supplier(app, admin, name="مورد الساعة")
    product_id = add_product(app, admin, barcode="995001", price="25.00", min_stock="5")
    stock_in(
        app,
        admin,
        product_id,
        qty="20",
        cost="10.00",
        batch_no="CLK-032",
        expiry_date="2035-12-31",
        supplier_id=supplier_id,
    )
    open_shift(app, admin)
    return app, admin, product_id


def test_every_persisted_timestamp_and_business_date_uses_the_clock(
    workspace: object,
) -> None:
    paths = _workspace(workspace)
    app, admin, _product_id = _seed_business(_fixed_clock(), paths)
    try:
        cart = app.pos.new_cart()
        app.pos.scan(admin, cart, "995001", Quantity("2"))
        result = app.sales.post_sale(admin, cart, payment_type="cash", tendered=Money("100"))

        with app.db.read() as session:
            user = session.scalar(select(User))
            assert user is not None
            assert user.created_at == ISO_TS

            supplier = session.scalar(select(Supplier))
            assert supplier is not None
            assert supplier.created_at == ISO_TS

            product = session.scalar(select(Product))
            assert product is not None
            assert product.created_at == ISO_TS

            purchase = session.scalar(select(PurchaseInvoice))
            assert purchase is not None
            assert purchase.doc_no == "PUR-2031-000001"
            assert purchase.created_at == ISO_TS
            assert purchase.posted_at == ISO_TS
            assert purchase.invoice_date == BUSINESS_DAY.isoformat()

            batch = session.scalar(select(Batch))
            assert batch is not None
            assert batch.received_at == ISO_TS
            assert batch.created_at == ISO_TS

            assert set(session.scalars(select(StockMovement.ts)).all()) == {ISO_TS}
            assert set(session.scalars(select(StockMovement.business_date)).all()) == {
                BUSINESS_DAY.isoformat()
            }

            shift = session.scalar(select(Shift))
            assert shift is not None
            assert shift.opened_at == ISO_TS
            assert shift.business_date == BUSINESS_DAY.isoformat()

            stored_sale = session.scalar(select(Sale))
            assert stored_sale is not None
            assert stored_sale.doc_no == "SAL-2031-000001"
            assert stored_sale.created_at == ISO_TS
            assert stored_sale.business_date == BUSINESS_DAY.isoformat()

            setting = session.get(Setting, "pharmacy.name")
            assert setting is not None
            assert setting.updated_at == ISO_TS

            assert set(session.scalars(select(AuditLog.ts)).all()) == {ISO_TS}
            ok, message = verify_audit_chain(session)
            assert ok, message

        assert result.doc_no == "SAL-2031-000001"
    finally:
        app.close()


def test_main_window_and_report_filters_use_the_injected_clock(
    qtbot: object, workspace: object
) -> None:
    paths = _workspace(workspace)
    app = AppContainer.create(paths, clock=_fixed_clock())
    try:
        app.create_initial_admin(full_name="مدير النظام", username="admin", password="StrongPass1")
        window = MainWindow(app)
        assert hasattr(qtbot, "addWidget")
        qtbot.addWidget(window)  # type: ignore[attr-defined]
        assert window.clock_label.text() == "2031-03-05 00:30"

        window.open_page("reports")
        page = cast(ReportsPage, window.current_page())
        assert isinstance(page, ReportsPage)
        assert page.date_to.iso() == BUSINESS_DAY.isoformat()
        assert page.date_from.iso() == "2031-03-01"
        window.close()
    finally:
        app.close()


def test_backup_name_and_manifest_use_the_clock(workspace: object) -> None:
    paths = _workspace(workspace)
    app = AppContainer.create(paths, clock=_fixed_clock())
    try:
        admin = app.create_initial_admin(
            full_name="مدير النظام", username="admin", password="StrongPass1"
        )
        info = app.backup.create_backup(admin, note="اختبار الساعة")

        file_name = Path(info.path).name
        assert file_name.startswith("pharmadesk-20310305-003000-")
        assert file_name.endswith(".pdbk.zip")

        with zipfile.ZipFile(info.path) as archive:
            manifest = json.loads(archive.read(MANIFEST_NAME).decode("utf-8"))
        assert manifest["created_at"] == ISO_TS

        with app.db.read() as session:
            log = session.scalar(select(BackupLog))
            assert log is not None
            assert log.created_at == ISO_TS
            assert log.verified_at == ISO_TS
    finally:
        app.close()


def test_import_opening_stock_uses_the_local_business_day(workspace: object) -> None:
    paths = _workspace(workspace)
    app = AppContainer.create(paths, clock=_fixed_clock())
    try:
        admin = app.create_initial_admin(
            full_name="مدير النظام", username="admin", password="StrongPass1"
        )
        workbook = Workbook()
        sheet = workbook.active
        sheet.append(IMPORT_HEADERS)
        sheet.append(
            [
                "دواء الساعة",
                "ClockDrug",
                "995777",
                "15.00",
                "9.00",
                "7",
                "CLK-IMP",
                "2030-06-30",
            ]
        )
        path = paths.exports / "clock_import.xlsx"
        workbook.save(path)
        workbook.close()

        preview = app.importer.stage(admin, path)
        app.importer.commit(admin, preview.job_id)

        with app.db.read() as session:
            job = session.scalar(select(ImportJob))
            assert job is not None
            assert job.started_at == ISO_TS
            assert job.finished_at == ISO_TS

            batch = session.scalar(select(Batch).where(Batch.batch_no == "CLK-IMP"))
            assert batch is not None
            assert batch.received_at == ISO_TS
            assert batch.created_at == ISO_TS

            movement = session.scalar(
                select(StockMovement).where(StockMovement.ref_type == "import_job")
            )
            assert movement is not None
            assert movement.ts == ISO_TS
            assert movement.business_date == BUSINESS_DAY.isoformat()
    finally:
        app.close()
