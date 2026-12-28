"""C-01 regression: a posted sale return must block voiding the invoice.

Voiding re-reverses every sold unit and refunds ``paid_total`` in full.  Once a
return is posted, part of that quantity and money was already reversed, so a
void double-counts stock, cash and the customer ledger.  These tests prove that
the service layer refuses the operation and that a refused void leaves every
financial surface untouched.
"""

from __future__ import annotations

import pytest
from sqlalchemy import func, select
from tests.support import add_customer, add_product, add_supplier, open_shift, stock_in

from pharmadesk.application.dto import ReturnLineInput, SaleDetail
from pharmadesk.application.errors import ValidationError
from pharmadesk.application.permissions import Actor
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.infrastructure.persistence.models import (
    AuditLog,
    CashMovement,
    CustomerLedger,
    Payment,
    Sale,
)
from pharmadesk.ui.pages import returns as returns_page

PRICE = "25.00"
OPENING_FLOAT = "500"


def _app(container: object) -> AppContainer:
    assert isinstance(container, AppContainer)
    return container


def _actor(admin: object) -> Actor:
    assert isinstance(admin, Actor)
    return admin


def _cash_sale(app: AppContainer, actor: Actor, *, barcodes: tuple[str, ...], quantity: str) -> int:
    cart = app.pos.new_cart()
    for barcode in barcodes:
        app.pos.scan(actor, cart, barcode, Quantity(quantity))
    return app.sales.post_sale(actor, cart, payment_type="cash", tendered=Money("1000")).sale_id


def _credit_sale(
    app: AppContainer,
    actor: Actor,
    *,
    barcode: str,
    quantity: str,
    customer_id: int,
    down_payment: str = "0",
) -> int:
    cart = app.pos.new_cart()
    app.pos.scan(actor, cart, barcode, Quantity(quantity))
    return app.sales.post_sale(
        actor,
        cart,
        payment_type="credit",
        customer_id=customer_id,
        down_payment=Money(down_payment),
    ).sale_id


def _return(
    app: AppContainer,
    actor: Actor,
    *,
    sale_id: int,
    line_ids: list[int],
    qty: str,
    refund_mode: str = "cash",
) -> None:
    app.sales.return_sale(
        actor,
        sale_id=sale_id,
        lines=[
            ReturnLineInput(sale_item_id=line_id, qty_units=Quantity(qty)) for line_id in line_ids
        ],
        refund_mode=refund_mode,
        reason="مرتجع قبل محاولة الإلغاء",
    )


def _snapshot(
    app: AppContainer,
    actor: Actor,
    *,
    sale_id: int,
    shift_id: int,
    product_ids: tuple[int, ...],
    customer_id: int | None = None,
) -> dict[str, object]:
    """Capture every surface that a void must not change when it is refused."""
    detail = app.sales.get_sale(sale_id, actor=actor)
    today = app.clock.today().isoformat()
    summary = app.reports.financial_summary(actor, date_from=today, date_to=today)
    with app.db.read() as session:
        payments = tuple(
            (direction, int(count), amount)
            for direction, count, amount in session.execute(
                select(
                    Payment.direction,
                    func.count(Payment.id),
                    func.coalesce(func.sum(Payment.amount), 0),
                )
                .where(Payment.sale_id == sale_id)
                .group_by(Payment.direction)
                .order_by(Payment.direction)
            ).all()
        )
        cash_movements = int(session.scalar(select(func.count()).select_from(CashMovement)) or 0)
        if customer_id is None:
            ledger = ()
        else:
            ledger = tuple(
                (row.entry_type, row.debit, row.credit)
                for row in session.scalars(
                    select(CustomerLedger)
                    .where(CustomerLedger.customer_id == customer_id)
                    .order_by(CustomerLedger.id)
                ).all()
            )
        void_audits = int(
            session.scalar(
                select(func.count()).select_from(AuditLog).where(AuditLog.action == "sale.void")
            )
            or 0
        )
    balance = None
    if customer_id is not None:
        balance = next(
            row.balance
            for row in app.customers.list_customers(actor=actor)
            if row.id == customer_id
        )
    return {
        "status": detail.status,
        "total": detail.total,
        "paid_total": detail.paid_total,
        "due_total": detail.due_total,
        "returned": tuple(line.returned_base for line in detail.lines),
        "on_hand": tuple(
            app.catalog.get_product(product_id, actor=actor).on_hand for product_id in product_ids
        ),
        "expected_cash": app.sales.expected_cash_for_shift(shift_id, actor=actor),
        "balance": balance,
        "ledger": ledger,
        "payments": payments,
        "cash_movements": cash_movements,
        "void_audits": void_audits,
        "summary": (
            summary.gross_sales,
            summary.returns_cash,
            summary.returns_credit,
            summary.returns_net,
            summary.net_sales_after_returns,
            summary.cogs_net,
            summary.gross_profit,
            summary.net_profit,
        ),
    }


def _assert_void_refused(
    app: AppContainer,
    actor: Actor,
    *,
    sale_id: int,
    shift_id: int,
    product_ids: tuple[int, ...],
    customer_id: int | None = None,
) -> None:
    before = _snapshot(
        app,
        actor,
        sale_id=sale_id,
        shift_id=shift_id,
        product_ids=product_ids,
        customer_id=customer_id,
    )
    with pytest.raises(ValidationError) as excinfo:
        app.sales.void_sale(actor, sale_id, "محاولة إلغاء بعد مرتجع")
    message = str(excinfo.value)
    assert "مرتجع" in message
    assert "إلغاء" in message
    after = _snapshot(
        app,
        actor,
        sale_id=sale_id,
        shift_id=shift_id,
        product_ids=product_ids,
        customer_id=customer_id,
    )
    assert after == before


def test_void_without_returns_still_works(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="819001", price=PRICE)
    stock_in(app, actor, product_id, qty="10", cost="10.00")
    shift_id = open_shift(app, actor, opening_float=OPENING_FLOAT)
    sale_id = _cash_sale(app, actor, barcodes=("819001",), quantity="4")

    assert app.catalog.get_product(product_id, actor=actor).on_hand == Quantity("6")
    app.sales.void_sale(actor, sale_id, "إلغاء بدون مرتجع")

    detail = app.sales.get_sale(sale_id, actor=actor)
    assert detail.status == "voided"
    assert app.catalog.get_product(product_id, actor=actor).on_hand == Quantity("10")
    assert app.sales.expected_cash_for_shift(shift_id, actor=actor) == Money(OPENING_FLOAT)


def test_void_after_partial_cash_return_is_refused(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="819002", price=PRICE)
    stock_in(app, actor, product_id, qty="10", cost="10.00")
    shift_id = open_shift(app, actor, opening_float=OPENING_FLOAT)
    sale_id = _cash_sale(app, actor, barcodes=("819002",), quantity="4")
    detail = app.sales.get_sale(sale_id, actor=actor)
    _return(app, actor, sale_id=sale_id, line_ids=[detail.lines[0].id], qty="1")

    _assert_void_refused(
        app,
        actor,
        sale_id=sale_id,
        shift_id=shift_id,
        product_ids=(product_id,),
    )


def test_void_after_full_cash_return_is_refused(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="819003", price=PRICE)
    stock_in(app, actor, product_id, qty="10", cost="10.00")
    shift_id = open_shift(app, actor, opening_float=OPENING_FLOAT)
    sale_id = _cash_sale(app, actor, barcodes=("819003",), quantity="4")
    detail = app.sales.get_sale(sale_id, actor=actor)
    _return(app, actor, sale_id=sale_id, line_ids=[detail.lines[0].id], qty="4")

    _assert_void_refused(
        app,
        actor,
        sale_id=sale_id,
        shift_id=shift_id,
        product_ids=(product_id,),
    )


def test_void_after_partial_credit_return_is_refused(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="819004", price=PRICE)
    stock_in(app, actor, product_id, qty="10", cost="10.00")
    shift_id = open_shift(app, actor, opening_float=OPENING_FLOAT)
    customer_id = add_customer(app, actor, name="عميل C-01 آجل", credit_limit="1000")
    sale_id = _credit_sale(app, actor, barcode="819004", quantity="4", customer_id=customer_id)
    detail = app.sales.get_sale(sale_id, actor=actor)
    _return(
        app,
        actor,
        sale_id=sale_id,
        line_ids=[detail.lines[0].id],
        qty="1",
        refund_mode="credit_note",
    )

    _assert_void_refused(
        app,
        actor,
        sale_id=sale_id,
        shift_id=shift_id,
        product_ids=(product_id,),
        customer_id=customer_id,
    )


def test_void_after_partial_collection_and_return_is_refused(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="819005", price=PRICE)
    stock_in(app, actor, product_id, qty="10", cost="10.00")
    shift_id = open_shift(app, actor, opening_float=OPENING_FLOAT)
    customer_id = add_customer(app, actor, name="عميل C-01 تحصيل جزئي", credit_limit="1000")
    sale_id = _credit_sale(app, actor, barcode="819005", quantity="4", customer_id=customer_id)
    app.customers.collect_payment(
        actor, customer_id=customer_id, amount=Money("40"), notes="تحصيل جزئي قبل المرتجع"
    )
    detail = app.sales.get_sale(sale_id, actor=actor)
    _return(
        app,
        actor,
        sale_id=sale_id,
        line_ids=[detail.lines[0].id],
        qty="1",
        refund_mode="credit_note",
    )
    assert app.customers.balance_equals_ledger(customer_id, actor=actor)[0] is True

    _assert_void_refused(
        app,
        actor,
        sale_id=sale_id,
        shift_id=shift_id,
        product_ids=(product_id,),
        customer_id=customer_id,
    )


def test_void_after_multi_line_return_is_refused(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    first_product = add_product(app, actor, barcode="819006", price=PRICE)
    second_product = add_product(app, actor, barcode="819007", price="10.00", name="صنف ثانٍ")
    supplier_id = add_supplier(app, actor)
    stock_in(
        app, actor, first_product, qty="10", cost="10.00", batch_no="C01-A", supplier_id=supplier_id
    )
    stock_in(
        app, actor, second_product, qty="10", cost="5.00", batch_no="C01-B", supplier_id=supplier_id
    )
    shift_id = open_shift(app, actor, opening_float=OPENING_FLOAT)

    cart = app.pos.new_cart()
    app.pos.scan(actor, cart, "819006", Quantity("3"))
    app.pos.scan(actor, cart, "819007", Quantity("2"))
    sale_id = app.sales.post_sale(actor, cart, payment_type="cash", tendered=Money("500")).sale_id
    detail = app.sales.get_sale(sale_id, actor=actor)
    first_line, second_line = detail.lines
    _return(app, actor, sale_id=sale_id, line_ids=[first_line.id, second_line.id], qty="1")

    _assert_void_refused(
        app,
        actor,
        sale_id=sale_id,
        shift_id=shift_id,
        product_ids=(first_product, second_product),
    )


def test_ui_guard_flags_invoice_with_a_posted_return(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="819008", price=PRICE)
    stock_in(app, actor, product_id, qty="10", cost="10.00")
    open_shift(app, actor, opening_float=OPENING_FLOAT)
    sale_id = _cash_sale(app, actor, barcodes=("819008",), quantity="2")

    before = app.sales.get_sale(sale_id, actor=actor)
    assert isinstance(before, SaleDetail)
    assert returns_page._has_posted_returns(before) is False

    _return(app, actor, sale_id=sale_id, line_ids=[before.lines[0].id], qty="1")

    after = app.sales.get_sale(sale_id, actor=actor)
    assert returns_page._has_posted_returns(after) is True


def test_refused_void_does_not_change_invoice_status(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="819009", price=PRICE)
    stock_in(app, actor, product_id, qty="10", cost="10.00")
    open_shift(app, actor, opening_float=OPENING_FLOAT)
    sale_id = _cash_sale(app, actor, barcodes=("819009",), quantity="4")
    detail = app.sales.get_sale(sale_id, actor=actor)
    _return(app, actor, sale_id=sale_id, line_ids=[detail.lines[0].id], qty="1")

    with pytest.raises(ValidationError):
        app.sales.void_sale(actor, sale_id, "محاولة إلغاء مرفوضة")

    with app.db.read() as session:
        sale = session.get(Sale, sale_id)
        assert sale is not None
        assert sale.status == "posted"
    assert app.sales.get_sale(sale_id, actor=actor).status == "posted"
