"""Phase 8: abrupt termination during sale, purchase and supplier payment.

A child process executes the real service call and calls ``os._exit`` from a
SQLite ``before_cursor_execute`` hook, i.e. after part of the transaction has
been written but before ``COMMIT``.  This is the closest deterministic model of
a power cut.  The parent then proves that:

* the database still passes ``integrity_check`` and ``foreign_key_check``;
* no partial sale, invoice, batch, movement, ledger row or cash row survived;
* the hash-chained audit trail is still valid;
* retrying the operation produces exactly one document, never a duplicate.
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from pathlib import Path

from tests.integration import _phase8_crash_child as child
from tests.support import add_product, add_supplier, make_ean13, open_shift, stock_in

from pharmadesk.application.dto import PurchaseLineInput
from pharmadesk.application.permissions import Actor
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.bootstrap.paths import WorkspacePaths
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.infrastructure.persistence.models import PurchaseInvoice

PROJECT_ROOT = Path(__file__).resolve().parents[2]
BUSINESS_TABLES = (
    "sales",
    "sale_items",
    "sale_item_batches",
    "payments",
    "stock_movements",
    "batches",
    "purchase_invoices",
    "purchase_items",
    "supplier_payments",
    "supplier_payment_allocations",
    "supplier_ledger",
    "customer_ledger",
    "cash_movements",
)


def _supplier_balance(app: AppContainer, actor: Actor, supplier_id: int) -> Money:
    return next(
        row.balance for row in app.purchasing.list_suppliers(actor=actor) if row.id == supplier_id
    )


def _app(container: object) -> AppContainer:
    assert isinstance(container, AppContainer)
    return container


def _actor(admin: object) -> Actor:
    assert isinstance(admin, Actor)
    return admin


def _database_path(workspace: WorkspacePaths) -> Path:
    return workspace.data / "pharmadesk.db"


def _counts(path: Path) -> dict[str, int]:
    connection = sqlite3.connect(str(path))
    try:
        return {
            table: int(connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
            for table in BUSINESS_TABLES
        }
    finally:
        connection.close()


def _integrity(path: Path) -> tuple[str, list[tuple[object, ...]]]:
    connection = sqlite3.connect(str(path))
    try:
        check = connection.execute("PRAGMA integrity_check").fetchone()
        foreign = list(connection.execute("PRAGMA foreign_key_check").fetchall())
        return (str(check[0]) if check else "unknown"), foreign
    finally:
        connection.close()


def _run_crash(
    workspace: WorkspacePaths, operation: str, marker: str, *, idempotency_key: str | None = None
) -> int:
    environment = dict(os.environ)
    environment["PYTHONIOENCODING"] = "utf-8"
    environment["QT_QPA_PLATFORM"] = "offscreen"
    command = [
        sys.executable,
        str(Path(child.__file__)),
        str(workspace.root),
        operation,
        marker,
    ]
    if idempotency_key is not None:
        command.append(idempotency_key)
    completed = subprocess.run(
        command,
        cwd=str(PROJECT_ROOT),
        env=environment,
        capture_output=True,
        timeout=240,
    )
    if completed.returncode != child.CRASH_EXIT_CODE:
        raise AssertionError(
            "child did not reach the crash marker: "
            f"exit={completed.returncode} "
            f"stdout={completed.stdout.decode('utf-8', 'replace')[-800:]} "
            f"stderr={completed.stderr.decode('utf-8', 'replace')[-800:]}"
        )
    return completed.returncode


def _reopen(workspace: WorkspacePaths) -> tuple[AppContainer, Actor]:
    app = AppContainer.create(workspace)
    owner = app.auth.authenticate("admin", "StrongPass1")
    return app, owner


def _assert_clean_after_crash(app: AppContainer, owner: Actor, path: Path) -> None:
    value, foreign = _integrity(path)
    assert value == "ok", value
    assert foreign == []
    assert app.db.integrity_check()[0] is True
    valid, detail = app.audit.verify(owner)
    assert valid is True, detail


def test_power_cut_during_cash_sale_leaves_no_partial_sale(
    container: object, admin: object, workspace: object
) -> None:
    assert isinstance(workspace, WorkspacePaths)
    app = _app(container)
    owner = _actor(admin)
    product_id = add_product(app, owner, barcode=make_ean13("628000000101"))
    stock_in(app, owner, product_id, qty="10")
    open_shift(app, owner)
    path = _database_path(workspace)
    before = _counts(path)
    stock_before = app.catalog.get_product(product_id, actor=owner).on_hand
    app.db.close()

    _run_crash(workspace, "sale", "INTO STOCK_MOVEMENTS")

    reopened, owner2 = _reopen(workspace)
    try:
        _assert_clean_after_crash(reopened, owner2, path)
        assert _counts(path) == before
        assert reopened.catalog.get_product(product_id, actor=owner2).on_hand == stock_before

        detail = reopened.catalog.get_product(product_id, actor=owner2)
        cart = reopened.pos.new_cart()
        barcode = next(
            unit.barcodes[0] for unit in detail.units if unit.barcodes and unit.is_default_sale
        )
        reopened.pos.scan(owner2, cart, barcode, Quantity("1"))
        result = reopened.sales.post_sale(owner2, cart, payment_type="cash", tendered=Money("1000"))
        assert result.sale_id > 0
        after = _counts(path)
        assert after["sales"] == before["sales"] + 1
        assert after["sale_items"] == before["sale_items"] + 1
        assert after["stock_movements"] == before["stock_movements"] + 1
        assert reopened.catalog.get_product(
            product_id, actor=owner2
        ).on_hand == stock_before - Quantity("1")
    finally:
        reopened.close()


def test_power_cut_during_purchase_rolls_back_invoice_batches_and_ledger(
    container: object, admin: object, workspace: object
) -> None:
    assert isinstance(workspace, WorkspacePaths)
    app = _app(container)
    owner = _actor(admin)
    supplier_id = add_supplier(app, owner, name="مورد انقطاع الكهرباء")
    product_id = add_product(app, owner, barcode=make_ean13("628000000102"))
    stock_in(app, owner, product_id, qty="3", supplier_id=supplier_id)
    path = _database_path(workspace)
    before = _counts(path)
    supplier_before = _supplier_balance(app, owner, supplier_id)
    app.db.close()

    _run_crash(workspace, "purchase", "INTO STOCK_MOVEMENTS")

    reopened, owner2 = _reopen(workspace)
    try:
        _assert_clean_after_crash(reopened, owner2, path)
        assert _counts(path) == before
        assert _supplier_balance(reopened, owner2, supplier_id) == supplier_before

        detail = reopened.catalog.get_product(product_id, actor=owner2)
        unit = next(unit for unit in detail.units if unit.is_default_purchase)
        reopened.purchasing.create_purchase(
            owner2,
            supplier_id=supplier_id,
            invoice_date=reopened.clock.today(),
            supplier_invoice_no="RETRY-PUR-1",
            items=[
                PurchaseLineInput(
                    product_id=product_id,
                    unit_id=unit.id,
                    qty_units=Quantity("5"),
                    unit_cost=Money("10.00"),
                    batch_no="RETRY-BATCH",
                    expiry_date="2031-12-31",
                )
            ],
        )
        after = _counts(path)
        assert after["purchase_invoices"] == before["purchase_invoices"] + 1
        assert after["purchase_items"] == before["purchase_items"] + 1
        assert after["batches"] == before["batches"] + 1
        assert after["stock_movements"] == before["stock_movements"] + 1
        assert after["supplier_ledger"] == before["supplier_ledger"] + 1
        assert _supplier_balance(reopened, owner2, supplier_id) == (
            supplier_before + Money("50.00")
        )
    finally:
        reopened.close()


def test_power_cut_during_supplier_payment_is_retried_once(
    container: object, admin: object, workspace: object
) -> None:
    assert isinstance(workspace, WorkspacePaths)
    app = _app(container)
    owner = _actor(admin)
    supplier_id = add_supplier(app, owner, name="مورد دفعة الانقطاع")
    product_id = add_product(app, owner, barcode=make_ean13("628000000103"))
    detail = app.catalog.get_product(product_id, actor=owner)
    unit = next(unit for unit in detail.units if unit.is_default_purchase)
    app.purchasing.create_purchase(
        owner,
        supplier_id=supplier_id,
        invoice_date=app.clock.today(),
        supplier_invoice_no="PAY-CRASH-1",
        items=[
            PurchaseLineInput(
                product_id=product_id,
                unit_id=unit.id,
                qty_units=Quantity("5"),
                unit_cost=Money("10.00"),
                batch_no="PAY-CRASH-BATCH",
                expiry_date="2031-12-31",
            )
        ],
    )
    open_shift(app, owner)
    path = _database_path(workspace)
    before = _counts(path)
    balance_before = _supplier_balance(app, owner, supplier_id)
    assert balance_before == Money("50.00")
    app.db.close()

    _run_crash(workspace, "payment", "INTO CASH_MOVEMENTS")

    reopened, owner2 = _reopen(workspace)
    try:
        _assert_clean_after_crash(reopened, owner2, path)
        assert _counts(path) == before
        assert _supplier_balance(reopened, owner2, supplier_id) == balance_before

        reopened.purchasing.pay_supplier(
            owner2,
            supplier_id=supplier_id,
            amount=Money("10.00"),
            method="cash",
            idempotency_key="phase8-crash-payment",
            auto_allocate=True,
        )
        after = _counts(path)
        assert after["supplier_payments"] == before["supplier_payments"] + 1
        assert after["supplier_payment_allocations"] == (before["supplier_payment_allocations"] + 1)
        assert after["cash_movements"] == before["cash_movements"] + 1
        assert _supplier_balance(reopened, owner2, supplier_id) == (balance_before - Money("10.00"))
    finally:
        reopened.close()


def test_power_cut_during_keyed_purchase_retries_to_one_invoice(
    container: object, admin: object, workspace: object
) -> None:
    assert isinstance(workspace, WorkspacePaths)
    app = _app(container)
    owner = _actor(admin)
    supplier_id = add_supplier(app, owner, name="مورد انقطاع بمفتاح")
    product_id = add_product(app, owner, barcode=make_ean13("628000000104"))
    stock_in(app, owner, product_id, qty="3", supplier_id=supplier_id)
    path = _database_path(workspace)
    before = _counts(path)
    balance_before = _supplier_balance(app, owner, supplier_id)
    app.db.close()

    key = "phase8-crash-purchase-key"
    _run_crash(workspace, "purchase", "INTO STOCK_MOVEMENTS", idempotency_key=key)

    reopened, owner2 = _reopen(workspace)
    try:
        _assert_clean_after_crash(reopened, owner2, path)
        assert _counts(path) == before
        assert _supplier_balance(reopened, owner2, supplier_id) == balance_before

        detail = reopened.catalog.get_product(product_id, actor=owner2)
        unit = next(unit for unit in detail.units if unit.is_default_purchase)

        def _retry() -> int:
            return reopened.purchasing.create_purchase(
                owner2,
                supplier_id=supplier_id,
                invoice_date=reopened.clock.today(),
                supplier_invoice_no="RETRY-KEYED-1",
                items=[
                    PurchaseLineInput(
                        product_id=product_id,
                        unit_id=unit.id,
                        qty_units=Quantity("5"),
                        unit_cost=Money("10.00"),
                        batch_no="CRASH-BATCH",
                        expiry_date="2031-12-31",
                    )
                ],
                idempotency_key=key,
            )

        first = _retry()
        after_first = _counts(path)
        second = _retry()
        after_second = _counts(path)

        assert first == second
        assert after_first == after_second
        assert after_first["purchase_invoices"] == before["purchase_invoices"] + 1
        assert after_first["purchase_items"] == before["purchase_items"] + 1
        assert after_first["batches"] == before["batches"] + 1
        assert after_first["stock_movements"] == before["stock_movements"] + 1
        assert after_first["supplier_ledger"] == before["supplier_ledger"] + 1
        assert _supplier_balance(reopened, owner2, supplier_id) == (balance_before + Money("50.00"))
        with reopened.db.read() as session:
            invoice = session.get(PurchaseInvoice, first)
            assert invoice is not None
            assert invoice.idempotency_key == key
    finally:
        reopened.close()
