"""Run the Demo scenarios against one isolated Demo workspace.

The script never imports or opens the development database.  It writes its
evidence to ``<workspace>/evidence/scenario_results.json`` and prints a PASS/FAIL
line per scenario.

Reproducibility rules:
* the run is anchored to an open shift's ``business_date``.  If the seed leaves
  a stale shift from an earlier calendar day, that shift is closed and replaced
  with a fresh shift for today's local business date before any scenario runs;
* every date used by the scenarios comes from that opening shift's
  ``business_date``, never from "today" as assumed by the host;
* the expiry/FEFO expectation is derived from the seeded batches, not from a
  hard-coded date;
* the last step opens a fresh shift for the local business day, so the demo is
  immediately usable for a new sale after the run;
* failures are recorded as FAIL.  No assertion is relaxed to force a PASS.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import traceback
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

DEMO_ROOT = Path(__file__).resolve().parent
PROJECT_ROOT = DEMO_ROOT.parent
DEV_DATA = (PROJECT_ROOT / ".devdata").resolve()
DEV_DATABASE = (DEV_DATA / "data" / "pharmadesk.db").resolve()

ADMIN_USERNAME = "demo_admin"
ADMIN_PASSWORD = "Demo#Admin2026"

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest().upper()


def _barcode(body: str) -> str:
    from pharmadesk.domain.barcode import ean13_check_digit

    return body + ean13_check_digit(body)


def _expiry_from(business_date: str, days: int) -> str:
    """Return an ISO expiry far enough in the future for any run date."""
    return (date.fromisoformat(business_date) + timedelta(days=days)).isoformat()


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run the PharmaDesk demo scenarios.")
    parser.add_argument(
        "--workspace",
        type=Path,
        default=DEMO_ROOT,
        help="Demo workspace root (defaults to this script's folder).",
    )
    return parser.parse_args(argv)


class Recorder:
    def __init__(self) -> None:
        self.rows: list[dict[str, object]] = []

    def ok(self, number: int, name: str, detail: str) -> None:
        self.rows.append({"step": number, "name": name, "status": "PASS", "detail": detail})
        print(f"[SCENARIO {number:02d}] {name}: PASS - {detail}")

    def fail(self, number: int, name: str, error: str) -> None:
        self.rows.append({"step": number, "name": name, "status": "FAIL", "detail": error})
        print(f"[SCENARIO {number:02d}] {name}: FAIL - {error}")


def main(argv: list[str] | None = None) -> int:
    from sqlalchemy import func, select, text

    from pharmadesk.application.dto import PurchaseLineInput, ReturnLineInput
    from pharmadesk.bootstrap.paths import WorkspacePaths, is_within
    from pharmadesk.bootstrap.startup import initialize_application
    from pharmadesk.domain.money import Money
    from pharmadesk.domain.quantity import Quantity
    from pharmadesk.infrastructure.persistence import models
    from pharmadesk.infrastructure.persistence.models import (
        Batch,
        Customer,
        Product,
        PurchaseInvoice,
        Sale,
        Supplier,
    )
    from pharmadesk.infrastructure.persistence.session import local_today_iso

    args = _parse_args(argv)
    workspace = args.workspace.resolve()

    if workspace == PROJECT_ROOT or is_within(workspace, PROJECT_ROOT):
        print(
            f"[ABORT] workspace must be below the project root, not a parent of it: {workspace}",
            file=sys.stderr,
        )
        return 2
    if workspace == DEV_DATA or is_within(DEV_DATA, workspace):
        print(
            f"[ABORT] workspace points at the development data folder: {workspace}", file=sys.stderr
        )
        return 2

    paths = WorkspacePaths.development(workspace)
    demo_db = (paths.data / "pharmadesk.db").resolve()
    evidence_dir = workspace / "evidence"

    # ------------------------------------------------------------- isolation
    if not is_within(workspace, demo_db):
        print(f"[ABORT] demo database escapes the demo workspace: {demo_db}", file=sys.stderr)
        return 2
    if demo_db == DEV_DATABASE:
        print("[ABORT] demo database equals the development database", file=sys.stderr)
        return 2
    if not demo_db.exists():
        print(
            "[ABORT] demo database is missing; run reset_demo.py or prepare_demo.py",
            file=sys.stderr,
        )
        return 2

    run_started_at = datetime.now(UTC).isoformat()
    dev_present_before = DEV_DATABASE.is_file()
    dev_sha_before = _sha256(DEV_DATABASE) if dev_present_before else ""
    dev_mtime_before = DEV_DATABASE.stat().st_mtime if dev_present_before else 0.0
    demo_sha_before = _sha256(demo_db)

    print(f"[ISOLATION] demo db        : {demo_db}")
    print(f"[ISOLATION] development db : {DEV_DATABASE}")
    print(f"[ISOLATION] dev present    : {dev_present_before}")
    print("[ISOLATION] paths differ   : yes")
    print(f"[ISOLATION] dev sha before : {dev_sha_before or 'ABSENT'}")

    container = initialize_application(paths)
    recorder = Recorder()
    window = None
    _app = None
    counts_before: dict[str, int] = {}
    counts_after: dict[str, int] = {}
    business_date = ""
    today_local = ""
    open_shift_after: str | None = None
    schema_version = ""
    integrity_ok = False
    integrity_detail = ""
    foreign_key_violations = -1
    today_gross = ""
    shift_day_gross = ""
    journal_mode = ""

    def counts() -> dict[str, int]:
        mapping: dict[str, object] = {
            "products": Product,
            "product_units": models.ProductUnit,
            "barcodes": models.Barcode,
            "categories": models.Category,
            "manufacturers": models.Manufacturer,
            "suppliers": Supplier,
            "customers": Customer,
            "batches": Batch,
            "purchase_invoices": PurchaseInvoice,
            "sales": Sale,
            "sale_returns": models.SaleReturn,
            "customer_payments": models.CustomerPayment,
            "expenses": models.Expense,
            "users": models.User,
            "audit_log": models.AuditLog,
            "stock_movements": models.StockMovement,
        }
        with container.db.read() as session:
            result = {
                name: int(session.scalar(select(func.count()).select_from(model)) or 0)
                for name, model in mapping.items()
            }
            result["open_shifts"] = int(
                session.scalar(
                    select(func.count())
                    .select_from(models.Shift)
                    .where(models.Shift.status == "open")
                )
                or 0
            )
        return result

    try:
        actual = container.db.path.resolve()
        if actual != demo_db or actual == DEV_DATABASE:
            print(f"[ABORT] runtime database path mismatch: {actual}", file=sys.stderr)
            return 2
        with container.db.read() as session:
            rows = session.execute(text("PRAGMA database_list")).all()
        main_file = next((Path(row[2]).resolve() for row in rows if row[1] == "main"), None)
        if main_file != demo_db:
            print(f"[ABORT] SQLite main file mismatch: {main_file}", file=sys.stderr)
            return 2
        print(f"[ISOLATION] SQLite main    : {main_file}")
        ok, detail = container.db.integrity_check()
        if not ok:
            print(f"[ABORT] demo integrity check failed: {detail}", file=sys.stderr)
            return 2

        # ------------------------------------------------------- 1) login/UI
        try:
            from PySide6.QtWidgets import QApplication

            from pharmadesk.ui.login import LoginDialog

            _app = QApplication.instance() or QApplication([sys.argv[0]])
            dialog = LoginDialog(container)
            dialog.username.setText(ADMIN_USERNAME)
            dialog.password.setText(ADMIN_PASSWORD)
            dialog._submit()
            actor = container.actor
            if actor is None or dialog.actor is None:
                raise AssertionError("login did not establish an actor")
            recorder.ok(
                1,
                "تسجيل الدخول عبر نافذة الدخول",
                f"user={actor.username} role={actor.role_code} "
                f"permissions={len(actor.permissions)} must_change={actor.must_change_password}",
            )
        except Exception:
            recorder.fail(1, "تسجيل الدخول عبر نافذة الدخول", traceback.format_exc(limit=3))
            raise

        # The whole run is anchored to an open shift.  If the seed was created
        # on an earlier calendar day, roll the stale shift over to today before
        # any scenario runs so checkout is not blocked by the OD-40 guard.
        shift = container.cash.current_shift(actor=actor)
        if shift is None:
            print("[ABORT] the demo has no open shift; run reset_demo.py", file=sys.stderr)
            return 2
        today_local = local_today_iso(container.clock)
        if shift.business_date != today_local:
            stale_shift_id = shift.shift_id
            stale_business_date = shift.business_date
            expected = container.sales.expected_cash_for_shift(shift.shift_id, actor=actor)
            container.cash.close_shift(actor, counted_cash=expected)
            container.cash.open_shift(actor, opening_float=Money("500"))
            shift = container.cash.current_shift(actor=actor)
            if shift is None or shift.business_date != today_local:
                print(
                    "[ABORT] failed to open a fresh shift for the current business date",
                    file=sys.stderr,
                )
                return 2
            print(
                f"[SCENARIO] stale shift {stale_shift_id} ({stale_business_date}) closed; "
                f"opened shift {shift.shift_id} ({shift.business_date})"
            )
        business_date = shift.business_date
        counts_before = counts()
        print(f"[SCENARIO] shift business_date: {business_date}")
        print(f"[SCENARIO] local business date: {today_local}")

        # ------------------------------------------------- 2) dashboard + UI
        try:
            from pharmadesk.ui.main_window import MainWindow

            data = container.reports.dashboard(actor)
            window = MainWindow(container)
            window.show()
            window.open_page("dashboard")
            if window.current_page() is None:
                raise AssertionError("dashboard page did not open")
            opened = 0
            for key in window.available_pages():
                window.open_page(key)
                opened += 1
            recorder.ok(
                2,
                "لوحة التحكم وفتح كل صفحات الواجهة",
                f"products={data.product_count} low_stock={data.low_stock_count} "
                f"expiring={data.expiring_count} page_count={opened}",
            )
        except Exception:
            recorder.fail(2, "لوحة التحكم وفتح كل صفحات الواجهة", traceback.format_exc(limit=3))

        # ------------------------------------------------- 3) purchase invoice
        supplier_id = container.purchasing.list_suppliers(actor=actor)[0].id
        po_match_a = container.catalog.find_by_barcode(_barcode("622100000001"), actor=actor)
        po_match_b = container.catalog.find_by_barcode(_barcode("622100000002"), actor=actor)
        try:
            invoice_id = container.purchasing.create_purchase(
                actor,
                supplier_id=supplier_id,
                invoice_date=business_date,
                items=[
                    PurchaseLineInput(
                        product_id=po_match_a.product_id,
                        unit_id=po_match_a.unit_id,
                        qty_units=Quantity("20"),
                        unit_cost=Money("15.50"),
                        batch_no="B-2701",
                        expiry_date=_expiry_from(business_date, 900),
                    ),
                    PurchaseLineInput(
                        product_id=po_match_b.product_id,
                        unit_id=po_match_b.unit_id,
                        qty_units=Quantity("10"),
                        unit_cost=Money("31.00"),
                        batch_no="B-2702",
                        expiry_date=_expiry_from(business_date, 960),
                    ),
                ],
                supplier_invoice_no="DEMO-PO-2701",
                notes="فاتورة شراء عرض تجريبي",
            )
            payment_id = container.purchasing.pay_supplier(
                actor,
                supplier_id=supplier_id,
                amount=Money("300"),
                method="cash",
                notes="سداد جزئي تجريبي",
                auto_allocate=True,
            )
            account = container.purchasing.supplier_account(supplier_id, actor=actor)
            recorder.ok(
                3,
                "تسجيل فاتورة شراء وسداد جزئي",
                f"invoice={invoice_id} payment={payment_id} balance={account.balance}",
            )
        except Exception:
            recorder.fail(3, "تسجيل فاتورة شراء وسداد جزئي", traceback.format_exc(limit=3))

        # ------------------------------------------------------- 4) cash sale
        try:
            cart = container.pos.new_cart()
            container.pos.scan(actor, cart, _barcode("622100000001"), Quantity("2"))
            result = container.sales.post_sale(
                actor, cart, payment_type="cash", tendered=Money("100")
            )
            if result.total != Money("50") or result.change_amount != Money("50"):
                raise AssertionError(f"unexpected totals: {result}")
            cash_sale_id = result.sale_id
            recorder.ok(
                4,
                "بيع نقدي",
                f"sale={result.sale_id} doc={result.doc_no} total={result.total} "
                f"change={result.change_amount}",
            )
        except Exception:
            recorder.fail(4, "بيع نقدي", traceback.format_exc(limit=3))

        # ----------------------------------- 5) credit sale + partial collect
        try:
            customer_id = container.customers.list_customers(actor=actor)[0].id
            cart = container.pos.new_cart()
            container.pos.scan(actor, cart, _barcode("622100000004"), Quantity("3"))
            result = container.sales.post_sale(
                actor,
                cart,
                payment_type="credit",
                customer_id=customer_id,
                down_payment=Money("0"),
            )
            if result.due_total != Money("165"):
                raise AssertionError(f"unexpected due: {result}")
            collection_id = container.customers.collect_payment(
                actor, customer_id=customer_id, amount=Money("65"), notes="تحصيل جزئي تجريبي"
            )
            statement = container.customers.statement(customer_id, actor=actor)
            balance = statement[-1].balance if statement else Money("?")
            recorder.ok(
                5,
                "بيع آجل وتحصيل جزئي",
                f"sale={result.sale_id} due={result.due_total} collection={collection_id} "
                f"customer_balance={balance}",
            )
        except Exception:
            recorder.fail(5, "بيع آجل وتحصيل جزئي", traceback.format_exc(limit=3))

        # --------------------------------------------------- 6) customer return
        try:
            detail = container.sales.get_sale(cash_sale_id, actor=actor)
            line = detail.lines[0]
            return_id = container.sales.return_sale(
                actor,
                sale_id=cash_sale_id,
                lines=[
                    ReturnLineInput(
                        sale_item_id=line.id,
                        qty_units=Quantity("1"),
                        disposition="restock",
                        inspection_reference="DEMO-INSPECT-01",
                    )
                ],
                refund_mode="cash",
                reason="مرتجع عميل تجريبي بعد فحص",
            )
            recorder.ok(
                6,
                "مرتجع عميل",
                f"return={return_id} sale={cash_sale_id} qty=1 disposition=restock",
            )
        except Exception:
            recorder.fail(6, "مرتجع عميل", traceback.format_exc(limit=3))

        # ------------------------------------- 7) stock / batches / expiry/FEFO
        try:
            batches = container.inventory.list_batches(actor=actor, limit=5000)
            stock = container.reports.stock_report(actor=actor)
            expiry = container.reports.expiry_report(actor=actor, days=90)
            fefo_product = container.catalog.find_by_barcode(_barcode("622100000008"), actor=actor)
            with container.db.read() as session:
                expected_expiry = session.scalar(
                    select(func.min(Batch.expiry_date)).where(
                        Batch.product_id == fefo_product.product_id,
                        Batch.status == "active",
                        Batch.qty_on_hand_base > Quantity.zero(),
                    )
                )
            fefo_cart = container.pos.new_cart()
            container.pos.scan(actor, fefo_cart, _barcode("622100000008"), Quantity("1"))
            plan = container.pos.cart_batch_plan(actor, fefo_cart)
            first_batch = plan[0].batch_no if plan else "?"
            first_expiry = plan[0].expiry_date if plan else "?"
            if expected_expiry is None:
                raise AssertionError("no active batch found for the FEFO product")
            if first_expiry != expected_expiry:
                raise AssertionError(
                    "FEFO did not pick the nearest expiry first: "
                    f"{first_expiry} != {expected_expiry}"
                )
            if first_expiry <= business_date:
                raise AssertionError(
                    f"FEFO picked a batch that is not sellable on {business_date}: {first_expiry}"
                )
            if window is not None:
                window.open_page("inventory")
            recorder.ok(
                7,
                "المخزون والتشغيلات والصلاحية وFEFO",
                f"batches={len(batches)} stock_rows={len(stock)} expiry_rows={len(expiry)} "
                f"fefo_first={first_batch}@{first_expiry}",
            )
        except Exception:
            recorder.fail(7, "المخزون والتشغيلات والصلاحية وFEFO", traceback.format_exc(limit=3))

        # ------------------------------------------------------ 8) close shift
        try:
            shift = container.cash.current_shift(actor=actor)
            if shift is None:
                raise AssertionError("no open shift")
            expected = container.sales.expected_cash_for_shift(shift.shift_id, actor=actor)
            summary = container.cash.close_shift(actor, counted_cash=expected)
            if summary.variance != Money("0"):
                raise AssertionError(f"unexpected variance: {summary.variance}")
            recorder.ok(
                8,
                "إغلاق الوردية",
                f"shift={summary.shift_id} sales={summary.sales_total} "
                f"credit={summary.credit_total} expenses={summary.expenses_total} "
                f"expected={summary.expected_cash} variance={summary.variance}",
            )
        except Exception:
            recorder.fail(8, "إغلاق الوردية", traceback.format_exc(limit=3))

        # ---------------------------------------------------------- 9) reports
        try:
            summary = container.reports.financial_summary(
                actor, date_from=business_date, date_to=business_date
            )
            sales_rows = container.reports.sales_report(
                actor, date_from=business_date, date_to=business_date
            )
            expenses = container.reports.expenses_report(
                actor, date_from=business_date, date_to=business_date
            )
            if summary.gross_sales != Money("215"):
                raise AssertionError(f"gross sales mismatch: {summary.gross_sales}")
            if summary.returns_cash != Money("25"):
                raise AssertionError(f"cash returns mismatch: {summary.returns_cash}")
            if summary.net_sales_after_returns != Money("190"):
                raise AssertionError(
                    f"net after returns mismatch: {summary.net_sales_after_returns}"
                )
            if window is not None:
                window.open_page("reports")
            recorder.ok(
                9,
                "التقارير المالية",
                f"business_date={business_date} gross={summary.gross_sales} "
                f"returns_cash={summary.returns_cash} "
                f"net_after_returns={summary.net_sales_after_returns} "
                f"cogs={summary.cogs_net} profit={summary.gross_profit} "
                f"expenses={summary.expenses} report_days={len(sales_rows)} "
                f"expense_rows={len(expenses)}",
            )
        except Exception:
            recorder.fail(9, "التقارير المالية", traceback.format_exc(limit=3))

        # --------------------------------------- 10) backup + restore (demo only)
        try:

            def count(model: object) -> int:
                with container.db.read() as session:
                    return int(session.scalar(select(func.count()).select_from(model)) or 0)

            backup = container.backup.create_backup(actor, note="نسخة عرض تجريبية")
            backup_path = Path(backup.path).resolve()
            if not is_within(paths.backups, backup_path):
                raise AssertionError(f"backup is outside the demo backups folder: {backup_path}")
            verified, message = container.backup.verify_backup(backup_path, actor=actor)
            if not verified:
                raise AssertionError(f"backup verification failed: {message}")

            invoices_before = count(PurchaseInvoice)
            container.purchasing.create_purchase(
                actor,
                supplier_id=supplier_id,
                invoice_date=business_date,
                items=[
                    PurchaseLineInput(
                        product_id=po_match_b.product_id,
                        unit_id=po_match_b.unit_id,
                        qty_units=Quantity("5"),
                        unit_cost=Money("31.00"),
                        batch_no="B-POST-BACKUP",
                        expiry_date=_expiry_from(business_date, 1020),
                    )
                ],
                supplier_invoice_no="DEMO-PO-MARKER",
                notes="حركة بعد النسخة لإثبات الاستعادة",
            )
            invoices_after_marker = count(PurchaseInvoice)
            if invoices_after_marker != invoices_before + 1:
                raise AssertionError("marker purchase was not written")

            container.backup.restore_backup(actor, backup_path, confirmation="استعادة")
            invoices_restored = count(PurchaseInvoice)
            if invoices_restored != invoices_before:
                raise AssertionError(
                    f"restore did not roll back: {invoices_restored} != {invoices_before}"
                )
            db_ok, db_detail = container.db.integrity_check()
            audit_ok, audit_detail = container.audit.verify(actor)
            if not db_ok or not audit_ok:
                raise AssertionError(f"post-restore checks failed: {db_detail} / {audit_detail}")
            recorder.ok(
                10,
                "نسخة احتياطية واستعادة داخل Demo",
                f"backup={backup.file_name} verified={verified} "
                f"invoices {invoices_before}->{invoices_after_marker}->{invoices_restored} "
                f"integrity=ok audit=ok",
            )
        except Exception:
            recorder.fail(10, "نسخة احتياطية واستعادة داخل Demo", traceback.format_exc(limit=3))

        # ---------------------------- persistence after restart (extra proof)
        try:
            container.close()
            container = initialize_application(paths)
            actor = container.login(ADMIN_USERNAME, ADMIN_PASSWORD)
            with container.db.read() as session:
                sales_count = int(session.scalar(select(func.count()).select_from(Sale)) or 0)
                batch_count = int(session.scalar(select(func.count()).select_from(Batch)) or 0)
            recorder.ok(
                11,
                "إعادة التشغيل بعد الاستعادة (تحقق إضافي)",
                f"login=ok sales={sales_count} batches={batch_count} db={container.db.path}",
            )
        except Exception:
            recorder.fail(
                11, "إعادة التشغيل بعد الاستعادة (تحقق إضافي)", traceback.format_exc(limit=3)
            )

        # ------------------------------- 12) demo ready for another sale today
        try:
            same_day = local_today_iso(container.clock)
            existing = container.cash.current_shift(actor=actor)
            if existing is not None:
                raise AssertionError(
                    f"a shift is still open after the scenario: {existing.business_date}; "
                    "step 8 did not close it"
                )
            container.cash.open_shift(actor, opening_float=Money("500"))
            reopened = container.cash.current_shift(actor=actor)
            if reopened is None or reopened.business_date != same_day:
                raise AssertionError(
                    f"reopened shift date is wrong: "
                    f"{None if reopened is None else reopened.business_date} != {same_day}"
                )
            open_shift_after = reopened.business_date
            recorder.ok(
                12,
                "وردية جديدة جاهزة للعرض",
                f"shift={reopened.shift_id} business_date={reopened.business_date} "
                f"opening_float={reopened.opening_float}",
            )
        except Exception:
            recorder.fail(12, "وردية جديدة جاهزة للعرض", traceback.format_exc(limit=3))

        # ------------------------------------------------ final state captures
        try:
            counts_after = counts()
            with container.db.read() as session:
                schema_version = str(
                    session.execute(
                        text("select value from app_meta where key='schema_version'")
                    ).scalar()
                )
                foreign_key_violations = len(
                    session.execute(text("PRAGMA foreign_key_check")).all()
                )
                journal_mode = str(session.execute(text("PRAGMA journal_mode")).scalar())
            integrity_ok, integrity_detail = container.db.integrity_check()
            today_local = local_today_iso(container.clock)
            today_gross = str(
                container.reports.financial_summary(
                    actor, date_from=today_local, date_to=today_local
                ).gross_sales
            )
            shift_day_gross = str(
                container.reports.financial_summary(
                    actor, date_from=business_date, date_to=business_date
                ).gross_sales
            )
        except Exception:
            recorder.fail(0, "التقاط حالة Demo النهائية", traceback.format_exc(limit=3))
            integrity_ok = False
            integrity_detail = "capture failed"
    finally:
        if window is not None:
            window.close()
        container.close()

    dev_present_after = DEV_DATABASE.is_file()
    dev_sha_after = _sha256(DEV_DATABASE) if dev_present_after else ""
    dev_mtime_after = DEV_DATABASE.stat().st_mtime if dev_present_after else 0.0
    demo_sha_after = _sha256(demo_db)
    demo_size = demo_db.stat().st_size
    wal_path = demo_db.with_name(demo_db.name + "-wal")
    wal_bytes = wal_path.stat().st_size if wal_path.exists() else 0
    if not dev_present_before and not dev_present_after:
        isolation_ok = True
    else:
        isolation_ok = (
            dev_present_before
            and dev_present_after
            and dev_sha_before == dev_sha_after
            and dev_mtime_before == dev_mtime_after
        )
    run_finished_at = datetime.now(UTC).isoformat()

    print(f"[ISOLATION] dev sha after  : {dev_sha_after or 'ABSENT'}")
    print(f"[ISOLATION] dev unchanged  : {isolation_ok}")
    print(f"[ISOLATION] demo sha       : {demo_sha_after}")
    print(f"[COUNTS] {json.dumps(counts_after, ensure_ascii=False)}")

    evidence_dir.mkdir(parents=True, exist_ok=True)
    evidence = {
        "schema": "pharmadesk.demo.scenario_evidence/2",
        "generated_for": "PharmaDesk demo scenario",
        "state": "after_scenarios",
        "run_started_at": run_started_at,
        "run_finished_at": run_finished_at,
        "today_local": today_local,
        "scenario_business_date": business_date,
        "open_shift_after": open_shift_after,
        "usable_for_new_sale": open_shift_after == today_local,
        "counts_before_scenarios": counts_before,
        "counts_after_scenarios": counts_after,
        "reports": {
            "today_gross_sales": today_gross,
            "shift_day_gross_sales": shift_day_gross,
        },
        "database": {
            "path": str(demo_db),
            "sha256_start": demo_sha_before,
            "sha256_end": demo_sha_after,
            "size_bytes": demo_size,
            "wal_bytes": wal_bytes,
            "journal_mode": journal_mode,
            "schema_version": schema_version,
            "integrity_ok": integrity_ok,
            "integrity_detail": integrity_detail,
            "foreign_key_violations": foreign_key_violations,
        },
        "isolation": {
            "development_database": str(DEV_DATABASE),
            "development_present": dev_present_before,
            "development_sha256_start": dev_sha_before,
            "development_sha256_end": dev_sha_after,
            "development_mtime_start": dev_mtime_before,
            "development_mtime_end": dev_mtime_after,
            "development_unchanged": isolation_ok,
        },
        "scenarios": recorder.rows,
    }
    (evidence_dir / "scenario_results.json").write_text(
        json.dumps(evidence, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    failures = [row for row in recorder.rows if row["status"] != "PASS"]
    print(f"[RESULT] {len(recorder.rows) - len(failures)} passed, {len(failures)} failed")
    if not isolation_ok:
        print("[RESULT] ISOLATION FAILED: development database changed", file=sys.stderr)
        return 3
    return 0 if not failures else 1


if __name__ == "__main__":
    raise SystemExit(main())
