"""Phase 8: one full pharmacy day, then a real backup/restore on a second device.

The day covers two suppliers, several purchase invoices, multi-batch FEFO stock,
a cash supplier payment, cash and credit sales, a sales return, a blind stocktake
with a genuine variance and reason, an expense, shift close and the final
reconciliation of cash, stock, customers and suppliers.

A verified backup is then restored into a *separate* workspace (a second
"device") and used operationally: the restored copy must reproduce every
balance and report and must still accept a new sale.
"""

from __future__ import annotations

import shutil
from pathlib import Path

from sqlalchemy import select
from tests.support import (
    add_customer,
    add_product,
    add_supplier,
    make_ean13,
    open_shift,
)

from pharmadesk.application.dto import PurchaseLineInput, ReturnLineInput
from pharmadesk.application.permissions import Actor
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.bootstrap.paths import WorkspacePaths
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.domain.stocktake import REASON_COUNT_ERROR
from pharmadesk.infrastructure.persistence.models import Batch

AMOX_BARCODE = make_ean13("628000001001")
PARA_BARCODE = make_ean13("628000001002")


def _app(container: object) -> AppContainer:
    assert isinstance(container, AppContainer)
    return container


def _actor(admin: object) -> Actor:
    assert isinstance(admin, Actor)
    return admin


def _supplier_balance(app: AppContainer, actor: Actor, supplier_id: int) -> Money:
    return next(
        row.balance for row in app.purchasing.list_suppliers(actor=actor) if row.id == supplier_id
    )


def _customer_balance(app: AppContainer, actor: Actor, customer_id: int) -> Money:
    return next(
        row.balance for row in app.customers.list_customers(actor=actor) if row.id == customer_id
    )


def _batch_qty(app: AppContainer, batch_no: str) -> Quantity:
    with app.db.read() as session:
        batch = session.scalar(select(Batch).where(Batch.batch_no == batch_no))
        assert batch is not None
        return batch.qty_on_hand_base


def _scan(app: AppContainer, actor: Actor, barcode: str, quantity: str):
    cart = app.pos.new_cart()
    app.pos.scan(actor, cart, barcode, Quantity(quantity))
    return cart


def _purchase(
    app: AppContainer,
    actor: Actor,
    *,
    supplier_id: int,
    product_id: int,
    qty: str,
    cost: str,
    batch_no: str,
    expiry: str,
    invoice_no: str,
) -> int:
    detail = app.catalog.get_product(product_id, actor=actor)
    unit = next(unit for unit in detail.units if unit.is_default_purchase)
    return app.purchasing.create_purchase(
        actor,
        supplier_id=supplier_id,
        invoice_date=app.clock.today(),
        supplier_invoice_no=invoice_no,
        items=[
            PurchaseLineInput(
                product_id=product_id,
                unit_id=unit.id,
                qty_units=Quantity(qty),
                unit_cost=Money(cost),
                batch_no=batch_no,
                expiry_date=expiry,
            )
        ],
    )


def test_full_day_then_backup_restore_and_operate_on_second_device(
    container: object, admin: object, workspace: object
) -> None:
    assert isinstance(workspace, WorkspacePaths)
    app = _app(container)
    owner = _actor(admin)

    supplier_a = add_supplier(app, owner, name="شركة النور")
    supplier_b = add_supplier(app, owner, name="مخازن الشفاء")
    amox = add_product(app, owner, name="أموكسيسيلين 500 مجم", barcode=AMOX_BARCODE, price="25.00")
    para = add_product(app, owner, name="باراسيتامول 500 مجم", barcode=PARA_BARCODE, price="30.00")
    customer_id = add_customer(app, owner, name="عميل اليوم الكامل", credit_limit="2000")

    shift_id = open_shift(app, owner, opening_float="500")

    # Purchases: amoxicillin on two batches with different expiry dates (FEFO),
    # paracetamol on a third batch.  All are credit purchases.
    _purchase(
        app,
        owner,
        supplier_id=supplier_a,
        product_id=amox,
        qty="10",
        cost="10.00",
        batch_no="AMOX-A1",
        expiry="2030-01-31",
        invoice_no="PUR-A-1",
    )
    _purchase(
        app,
        owner,
        supplier_id=supplier_a,
        product_id=para,
        qty="5",
        cost="12.00",
        batch_no="PARA-P1",
        expiry="2030-06-30",
        invoice_no="PUR-A-2",
    )
    _purchase(
        app,
        owner,
        supplier_id=supplier_b,
        product_id=amox,
        qty="4",
        cost="11.00",
        batch_no="AMOX-A2",
        expiry="2029-12-31",
        invoice_no="PUR-B-1",
    )

    # Cash payment to supplier A; the earlier invoice is 160.00, so 100.00 is
    # allocated and 60.00 stays outstanding.
    app.purchasing.pay_supplier(
        owner,
        supplier_id=supplier_a,
        amount=Money("100.00"),
        method="cash",
        auto_allocate=True,
        idempotency_key="phase8-day-payment-a",
    )

    # Cash sale: FEFO must consume the 2029 batch first.
    cash_sale = app.sales.post_sale(
        owner,
        _scan(app, owner, AMOX_BARCODE, "2"),
        payment_type="cash",
        tendered=Money("200.00"),
    )
    assert _batch_qty(app, "AMOX-A2") == Quantity("2")
    para_cart = _scan(app, owner, PARA_BARCODE, "1")
    app.sales.post_sale(owner, para_cart, payment_type="cash", tendered=Money("100.00"))

    # Credit sale to a customer.
    credit = app.sales.post_sale(
        owner,
        _scan(app, owner, PARA_BARCODE, "2"),
        payment_type="credit",
        customer_id=customer_id,
    )
    assert credit.due_total == Money("60.00")

    # Return one amoxicillin box from the cash sale; it is restocked to its batch.
    detail = app.sales.get_sale(cash_sale.sale_id, actor=owner)
    line = next(item for item in detail.lines if item.product_id == amox)
    app.sales.return_sale(
        owner,
        sale_id=cash_sale.sale_id,
        lines=[
            ReturnLineInput(
                sale_item_id=line.id,
                qty_units=Quantity("1"),
                disposition="restock",
                inspection_reference="PHASE8-INSPECTION",
            )
        ],
        refund_mode="cash",
        reason="عميل أعاد علبة سليمة",
    )
    assert _batch_qty(app, "AMOX-A2") == Quantity("3")

    # Blind stocktake of every batch: count truthfully except one intentional
    # variance on the earliest amoxicillin batch.
    stocktake_id = app.stocktake.create_session(owner, notes="جرد نهاية يوم Phase 8")
    counted = {
        "AMOX-A1": Quantity("10"),
        "AMOX-A2": Quantity("2"),  # one box missing in the drawer
        "PARA-P1": Quantity("2"),
    }
    with app.db.read() as session:
        batches = list(session.scalars(select(Batch).order_by(Batch.batch_no)).all())
        batch_ids = {batch.batch_no: batch.id for batch in batches}
    for batch_no, quantity in counted.items():
        app.stocktake.count(owner, stocktake_id, batch_id=batch_ids[batch_no], quantity=quantity)
    app.stocktake.start_review(owner, stocktake_id)
    app.stocktake.set_line_reason(
        owner,
        stocktake_id,
        batch_id=batch_ids["AMOX-A2"],
        reason_code=REASON_COUNT_ERROR,
    )
    posted = app.stocktake.post(owner, stocktake_id)
    assert posted.session_id == stocktake_id
    assert _batch_qty(app, "AMOX-A2") == Quantity("2")

    # Daily expense.
    app.cash.add_expense(owner, category="نظافة", amount=Money("15.00"), note="مستلزمات")

    summary = app.cash.shift_summary(shift_id, actor=owner)
    assert summary.sales_total == Money("140.00")  # 80 cash + 60 credit
    assert summary.credit_total == Money("60.00")
    assert summary.expenses_total == Money("15.00")
    expected_cash = app.sales.expected_cash_for_shift(shift_id, actor=owner)
    # 500 float + 80 cash sale - 25 cash refund - 15 expense - 100 supplier payment
    assert expected_cash == Money("440.00")
    assert summary.expected_cash == expected_cash

    closed = app.cash.close_shift(
        owner, counted_cash=expected_cash, reason="إغلاق يوم التشغيل الكامل"
    )
    assert closed.variance == Money.zero()
    assert closed.expected_cash == expected_cash

    assert _supplier_balance(app, owner, supplier_a) == Money("60.00")
    assert _supplier_balance(app, owner, supplier_b) == Money("44.00")
    assert _customer_balance(app, owner, customer_id) == Money("60.00")
    assert app.catalog.get_product(amox, actor=owner).on_hand == Quantity("12")
    assert app.catalog.get_product(para, actor=owner).on_hand == Quantity("2")
    assert app.inventory.integrity_check(actor=owner)[0] is True
    assert app.customers.balance_equals_ledger(customer_id, actor=owner)[0] is True
    assert app.purchasing.supplier_balance_equals_ledger(supplier_a, actor=owner)[0] is True
    assert app.purchasing.supplier_balance_equals_ledger(supplier_b, actor=owner)[0] is True
    valid, detail_message = app.audit.verify(owner)
    assert valid is True, detail_message

    dashboard = app.reports.dashboard(actor=owner)
    assert dashboard.sales_total == Money("140.00")
    assert dashboard.credit_total == Money("60.00")
    assert dashboard.expenses_total == Money("15.00")
    assert dashboard.customer_debt == Money("60.00")
    assert dashboard.shift_open is False
    assert app.reports.total_stock_value(actor=owner) > Money.zero()

    # Verified backup of the closed day.
    backup = app.backup.create_backup(owner, note="Phase 8 full-day pilot backup")
    verified, message = app.backup.verify_backup(backup.path, actor=owner)
    assert verified is True, message

    # Restore into a separately rooted workspace: a different "device".
    device_root = workspace.root.parent / f"{workspace.root.name}-restore-device"
    if device_root.exists():
        shutil.rmtree(device_root)
    device = WorkspacePaths.development(device_root)
    device.ensure_directories()
    copied = device.backups / Path(backup.path).name
    shutil.copy2(backup.path, copied)

    second = AppContainer.create(device)
    try:
        restore_message = second.backup.restore_backup(owner, copied, confirmation="استعادة")
        assert "تمت استعادة" in restore_message
        assert second.db.schema_version() == 13
        assert second.db.integrity_check()[0] is True

        assert second.catalog.get_product(amox, actor=owner).on_hand == Quantity("12")
        assert second.catalog.get_product(para, actor=owner).on_hand == Quantity("2")
        assert _supplier_balance(second, owner, supplier_a) == Money("60.00")
        assert _supplier_balance(second, owner, supplier_b) == Money("44.00")
        assert _customer_balance(second, owner, customer_id) == Money("60.00")
        assert second.cash.current_shift(actor=owner) is None
        restored_shift = second.cash.shift_summary(shift_id, actor=owner)
        assert restored_shift.status == "closed"
        assert restored_shift.variance == Money.zero()

        restored_dashboard = second.reports.dashboard(actor=owner)
        assert restored_dashboard.sales_total == Money("140.00")
        assert restored_dashboard.credit_total == Money("60.00")
        assert restored_dashboard.expenses_total == Money("15.00")
        assert restored_dashboard.customer_debt == Money("60.00")
        assert second.reports.total_quantity(actor=owner) == Quantity("14")

        valid, detail_message = second.audit.verify(owner)
        assert valid is True, detail_message

        # The restored copy is usable, not just readable.
        open_shift(second, owner, opening_float="200")
        sale = second.sales.post_sale(
            owner,
            _scan(second, owner, AMOX_BARCODE, "1"),
            payment_type="cash",
            tendered=Money("25.00"),
        )
        assert sale.total == Money("25.00")
        assert second.catalog.get_product(amox, actor=owner).on_hand == Quantity("11")
        assert second.reports.dashboard(actor=owner).sales_total == Money("165.00")
        assert second.inventory.integrity_check(actor=owner)[0] is True
    finally:
        second.close()
