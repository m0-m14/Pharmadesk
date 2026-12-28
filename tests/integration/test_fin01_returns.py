"""FIN-01: invoice-discount-aware, cumulative and capped sale refunds.

Every scenario asserts the money that leaves the drawer, the debt that is
written off and the stock that comes back.  The invoice discount is split over
the lines proportionally to their pre-discount value, so a returned line can
never be refunded at a value the customer did not pay.
"""

from __future__ import annotations

import json

import pytest
from sqlalchemy import func, select
from tests.support import add_customer, add_product, add_supplier, open_shift, stock_in

from pharmadesk.application.dto import ReturnLineInput
from pharmadesk.application.errors import ValidationError
from pharmadesk.application.permissions import Actor
from pharmadesk.application.sql_utils import money_from_sum
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.infrastructure.persistence.models import (
    AuditLog,
    Payment,
    SaleReturn,
)

PRICE = "25.00"


def _app(container: object) -> AppContainer:
    assert isinstance(container, AppContainer)
    return container


def _actor(admin: object) -> Actor:
    assert isinstance(admin, Actor)
    return admin


def _cash_sale(
    app: AppContainer,
    actor: Actor,
    *,
    barcode: str,
    quantity: str,
    discount: str | None = None,
    tendered: str = "500",
) -> int:
    cart = app.pos.new_cart()
    app.pos.scan(actor, cart, barcode, Quantity(quantity))
    if discount is not None:
        app.pos.set_invoice_discount(actor, cart, Money(discount))
    result = app.sales.post_sale(actor, cart, payment_type="cash", tendered=Money(tendered))
    return result.sale_id


def _credit_sale(
    app: AppContainer,
    actor: Actor,
    *,
    barcode: str,
    quantity: str,
    customer_id: int,
    discount: str | None = None,
    down_payment: str = "0",
) -> int:
    cart = app.pos.new_cart()
    app.pos.scan(actor, cart, barcode, Quantity(quantity))
    if discount is not None:
        app.pos.set_invoice_discount(actor, cart, Money(discount))
    result = app.sales.post_sale(
        actor,
        cart,
        payment_type="credit",
        customer_id=customer_id,
        down_payment=Money(down_payment),
    )
    return result.sale_id


def _line(app: AppContainer, sale_id: int, index: int = 0):
    return app.sales.get_sale(sale_id, actor=app.require_actor()).lines[index]


def _out_payments(app: AppContainer, sale_id: int) -> Money:
    with app.db.read() as session:
        total = session.scalar(
            select(func.coalesce(func.sum(Payment.amount), 0)).where(
                Payment.sale_id == sale_id,
                Payment.direction == "out",
            )
        )
    return money_from_sum(total)


def _latest_return_audit(app: AppContainer) -> dict:
    with app.db.read() as session:
        entry = session.scalar(
            select(AuditLog)
            .where(AuditLog.action == "sale.return")
            .order_by(AuditLog.id.desc())
            .limit(1)
        )
        assert entry is not None and entry.after_json is not None
        return json.loads(entry.after_json)


def _return_count(app: AppContainer, sale_id: int) -> int:
    with app.db.read() as session:
        return int(
            session.scalar(
                select(func.count()).select_from(SaleReturn).where(SaleReturn.sale_id == sale_id)
            )
            or 0
        )


def _customer_balance(app: AppContainer, customer_id: int) -> Money:
    return next(
        row.balance
        for row in app.customers.list_customers(actor=app.require_actor())
        if row.id == customer_id
    )


def test_cash_sale_with_invoice_discount_full_return_refunds_net(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="810001", price=PRICE)
    stock_in(app, actor, product_id, qty="10", cost="10.00")
    shift_id = open_shift(app, actor, opening_float="500")
    sale_id = _cash_sale(app, actor, barcode="810001", quantity="4", discount="10")

    detail = app.sales.get_sale(sale_id, actor=admin)
    assert detail.subtotal == Money("100")
    assert detail.invoice_discount == Money("10")
    assert detail.total == Money("90")
    assert detail.paid_total == Money("90")

    line = detail.lines[0]
    app.sales.return_sale(
        actor,
        sale_id=sale_id,
        lines=[ReturnLineInput(sale_item_id=line.id, qty_units=Quantity("4"))],
        refund_mode="cash",
        reason="مرتجع كامل بعد خصم الفاتورة",
    )

    assert _out_payments(app, sale_id) == Money("90")
    assert app.sales.expected_cash_for_shift(shift_id, actor=admin) == Money("500")
    returned = app.sales.get_sale(sale_id, actor=admin)
    assert returned.lines[0].returned_base == Quantity("4")

    audit = _latest_return_audit(app)
    assert Money(audit["total"]) == Money("90")
    assert Money(audit["cash_refund"]) == Money("90")
    assert Money(audit["invoice_discount"]) == Money("10")
    assert Money(audit["lines"][0]["net_value"]) == Money("90")
    assert Money(audit["lines"][0]["allocated_invoice_discount"]) == Money("10")


def test_cash_sale_with_invoice_discount_partial_return_is_prorated(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="810002", price=PRICE)
    stock_in(app, actor, product_id, qty="10", cost="10.00")
    shift_id = open_shift(app, actor, opening_float="500")
    sale_id = _cash_sale(app, actor, barcode="810002", quantity="4", discount="10")
    line = _line(app, sale_id)

    app.sales.return_sale(
        actor,
        sale_id=sale_id,
        lines=[ReturnLineInput(sale_item_id=line.id, qty_units=Quantity("1"))],
        refund_mode="cash",
        reason="مرتجع جزئي بعد خصم الفاتورة",
    )

    # 25.00 line value minus its 2.50 share of the 10.00 invoice discount.
    assert _out_payments(app, sale_id) == Money("22.50")
    assert app.sales.expected_cash_for_shift(shift_id, actor=admin) == Money("567.50")


def test_credit_sale_with_discount_return_reduces_receivable_first(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="810003", price=PRICE)
    stock_in(app, actor, product_id, qty="10", cost="10.00")
    open_shift(app, actor, opening_float="500")
    customer_id = add_customer(app, actor, name="عميل خصم آجل", credit_limit="1000")
    sale_id = _credit_sale(
        app, actor, barcode="810003", quantity="4", customer_id=customer_id, discount="10"
    )
    detail = app.sales.get_sale(sale_id, actor=admin)
    assert detail.total == Money("90")
    assert detail.due_total == Money("90")
    line = detail.lines[0]

    app.sales.return_sale(
        actor,
        sale_id=sale_id,
        lines=[ReturnLineInput(sale_item_id=line.id, qty_units=Quantity("1"))],
        refund_mode="cash",
        reason="مرتجع من فاتورة آجلة بخصم",
    )

    after = app.sales.get_sale(sale_id, actor=admin)
    assert _out_payments(app, sale_id) == Money.zero()
    assert after.due_total == Money("67.50")
    assert after.paid_total == Money.zero()
    assert _customer_balance(app, customer_id) == Money("67.50")
    audit = _latest_return_audit(app)
    assert Money(audit["receivable_reduction"]) == Money("22.50")
    assert Money(audit["cash_refund"]) == Money.zero()


def test_credit_sale_with_down_payment_refunds_only_the_paid_part(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="810004", price=PRICE)
    stock_in(app, actor, product_id, qty="10", cost="10.00")
    shift_id = open_shift(app, actor, opening_float="500")
    customer_id = add_customer(app, actor, name="عميل دفعة مقدمة", credit_limit="1000")
    sale_id = _credit_sale(
        app,
        actor,
        barcode="810004",
        quantity="4",
        customer_id=customer_id,
        discount="10",
        down_payment="30",
    )
    detail = app.sales.get_sale(sale_id, actor=admin)
    assert detail.total == Money("90")
    assert detail.paid_total == Money("30")
    assert detail.due_total == Money("60")

    app.sales.return_sale(
        actor,
        sale_id=sale_id,
        lines=[ReturnLineInput(sale_item_id=detail.lines[0].id, qty_units=Quantity("4"))],
        refund_mode="cash",
        reason="مرتجع كامل لفاتورة بدفعة مقدمة",
    )

    after = app.sales.get_sale(sale_id, actor=admin)
    assert after.due_total == Money.zero()
    assert after.paid_total == Money("30")
    assert _out_payments(app, sale_id) == Money("30")
    assert _customer_balance(app, customer_id) == Money.zero()
    assert app.sales.expected_cash_for_shift(shift_id, actor=admin) == Money("500")
    audit = _latest_return_audit(app)
    assert Money(audit["receivable_reduction"]) == Money("60")
    assert Money(audit["cash_refund"]) == Money("30")


def test_partial_collection_before_return_refunds_only_the_collected_part(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="810005", price=PRICE)
    stock_in(app, actor, product_id, qty="10", cost="10.00")
    open_shift(app, actor, opening_float="500")
    customer_id = add_customer(app, actor, name="عميل تحصيل جزئي", credit_limit="1000")
    sale_id = _credit_sale(
        app,
        actor,
        barcode="810005",
        quantity="4",
        customer_id=customer_id,
        discount="10",
    )
    app.customers.collect_payment(
        actor, customer_id=customer_id, amount=Money("40"), notes="تحصيل قبل المرتجع"
    )
    detail = app.sales.get_sale(sale_id, actor=admin)
    assert detail.paid_total == Money("40")
    assert detail.due_total == Money("50")

    app.sales.return_sale(
        actor,
        sale_id=sale_id,
        lines=[ReturnLineInput(sale_item_id=detail.lines[0].id, qty_units=Quantity("4"))],
        refund_mode="cash",
        reason="مرتجع بعد تحصيل جزئي",
    )

    after = app.sales.get_sale(sale_id, actor=admin)
    assert after.due_total == Money.zero()
    assert after.paid_total == Money("40")
    assert _out_payments(app, sale_id) == Money("40")
    assert _customer_balance(app, customer_id) == Money.zero()
    audit = _latest_return_audit(app)
    assert Money(audit["receivable_reduction"]) == Money("50")
    assert Money(audit["cash_refund"]) == Money("40")


def test_repeated_partial_returns_never_double_refund(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="810006", price=PRICE)
    stock_in(app, actor, product_id, qty="10", cost="10.00")
    shift_id = open_shift(app, actor, opening_float="500")
    sale_id = _cash_sale(app, actor, barcode="810006", quantity="4", discount="10")
    line = _line(app, sale_id)

    expected_after = [Money("567.50"), Money("545.00"), Money("500.00")]
    cumulative_refunds = [Money("22.50"), Money("45.00"), Money("90.00")]
    for quantity, cumulative, cash_after in zip(
        ["1", "1", "2"], cumulative_refunds, expected_after, strict=True
    ):
        app.sales.return_sale(
            actor,
            sale_id=sale_id,
            lines=[ReturnLineInput(sale_item_id=line.id, qty_units=Quantity(quantity))],
            refund_mode="cash",
            reason="مرتجع جزئي متكرر",
        )
        assert app.sales.expected_cash_for_shift(shift_id, actor=admin) == cash_after
        assert _out_payments(app, sale_id) == cumulative

    assert _out_payments(app, sale_id) == Money("90")
    assert app.sales.get_sale(sale_id, actor=admin).lines[0].returned_base == Quantity("4")


def test_return_larger_than_remaining_quantity_is_rejected(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="810007", price=PRICE)
    stock_in(app, actor, product_id, qty="10", cost="10.00")
    open_shift(app, actor, opening_float="500")
    sale_id = _cash_sale(app, actor, barcode="810007", quantity="4", discount="10")
    line = _line(app, sale_id)

    with pytest.raises(ValidationError):
        app.sales.return_sale(
            actor,
            sale_id=sale_id,
            lines=[ReturnLineInput(sale_item_id=line.id, qty_units=Quantity("5"))],
            refund_mode="cash",
            reason="كمية أكبر من المتبقي",
        )

    assert _return_count(app, sale_id) == 0
    assert _out_payments(app, sale_id) == Money.zero()
    assert app.sales.get_sale(sale_id, actor=admin).lines[0].returned_base == Quantity.zero()


def test_mid_return_failure_rolls_back_stock_cash_and_header(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    first_product = add_product(app, actor, barcode="810008", price=PRICE)
    second_product = add_product(app, actor, barcode="810009", price="10.00")
    supplier_id = add_supplier(app, actor)
    stock_in(
        app, actor, first_product, qty="10", cost="10.00", batch_no="FIN-A", supplier_id=supplier_id
    )
    stock_in(
        app, actor, second_product, qty="10", cost="5.00", batch_no="FIN-B", supplier_id=supplier_id
    )
    shift_id = open_shift(app, actor, opening_float="500")

    cart = app.pos.new_cart()
    app.pos.scan(actor, cart, "810008", Quantity("4"))
    app.pos.scan(actor, cart, "810009", Quantity("2"))
    app.pos.set_invoice_discount(actor, cart, Money("10"))
    result = app.sales.post_sale(actor, cart, payment_type="cash", tendered=Money("500"))
    sale_id = result.sale_id
    detail = app.sales.get_sale(sale_id, actor=admin)
    first_line, second_line = detail.lines

    stock_before = app.catalog.get_product(first_product, actor=admin).on_hand
    cash_before = app.sales.expected_cash_for_shift(shift_id, actor=admin)

    with pytest.raises(ValidationError):
        app.sales.return_sale(
            actor,
            sale_id=sale_id,
            lines=[
                ReturnLineInput(sale_item_id=first_line.id, qty_units=Quantity("1")),
                ReturnLineInput(sale_item_id=second_line.id, qty_units=Quantity("99")),
            ],
            refund_mode="cash",
            reason="فشل في منتصف العملية",
        )

    assert _return_count(app, sale_id) == 0
    assert _out_payments(app, sale_id) == Money.zero()
    assert app.catalog.get_product(first_product, actor=admin).on_hand == stock_before
    assert app.sales.expected_cash_for_shift(shift_id, actor=admin) == cash_before
    after = app.sales.get_sale(sale_id, actor=admin)
    assert after.total == detail.total
    assert after.due_total == detail.due_total
    assert after.lines[0].returned_base == Quantity.zero()


def test_legacy_gross_refund_is_not_refunded_twice(container: object, admin: object) -> None:
    """Old rows could refund the pre-discount value; the cumulative cap is safe."""
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="810010", price=PRICE)
    stock_in(app, actor, product_id, qty="10", cost="10.00")
    shift_id = open_shift(app, actor, opening_float="500")
    sale_id = _cash_sale(app, actor, barcode="810010", quantity="4", discount="10")
    detail = app.sales.get_sale(sale_id, actor=admin)
    line = detail.lines[0]

    from pharmadesk.application.ids import new_uid
    from pharmadesk.infrastructure.persistence.models import (
        SaleItemBatch,
        SaleReturnItem,
    )

    with app.db.transaction() as session:
        batch_id = session.scalar(
            select(SaleItemBatch.batch_id).where(SaleItemBatch.sale_item_id == line.id)
        )
        assert batch_id is not None
        legacy = SaleReturn(
            uid=new_uid(),
            doc_no="RET-LEGACY-1",
            sale_id=sale_id,
            ts=detail.created_at,
            business_date=detail.business_date,
            total=Money("25"),
            refund_mode="cash",
            refund_amount=Money("25"),
            reason="مرتجع قديم بالقيمة قبل الخصم",
            user_id=actor.user_id,
            shift_id=shift_id,
            status="posted",
        )
        session.add(legacy)
        session.flush()
        session.add(
            SaleReturnItem(
                return_id=legacy.id,
                sale_item_id=line.id,
                product_id=line.product_id,
                batch_id=batch_id,
                qty_base=Quantity("1"),
                unit_price=Money(PRICE),
                refund_amount=Money("25"),
                disposition="quarantine",
            )
        )

    app.sales.return_sale(
        actor,
        sale_id=sale_id,
        lines=[ReturnLineInput(sale_item_id=line.id, qty_units=Quantity("3"))],
        refund_mode="cash",
        reason="إكمال مرتجع قديم",
    )

    # The line net value is 90.00.  The legacy row already paid 25.00, so the
    # remaining refund is capped at 65.00 instead of 67.50 and never exceeds 90.
    audit = _latest_return_audit(app)
    assert Money(audit["lines"][0]["previously_refunded"]) == Money("25")
    assert Money(audit["lines"][0]["refund_now"]) == Money("65")
    with app.db.read() as session:
        total_refunded = session.scalar(
            select(func.coalesce(func.sum(SaleReturnItem.refund_amount), 0)).where(
                SaleReturnItem.sale_item_id == line.id
            )
        )
    assert money_from_sum(total_refunded) == Money("90")
