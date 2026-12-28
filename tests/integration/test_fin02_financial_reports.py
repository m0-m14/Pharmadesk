"""FIN-02 / FIN-05: profit is never shown as net while discounts or returns are missing.

The financial summary separates gross sales, both discount kinds, returns (cash
and credit), COGS, the cost reversal of returns, gross profit, expenses and net
profit.  Returned cost is reversed at the original batch cost, never at the
current WAC, and an invoice discount is allocated to the lines before any line
profit is computed.
"""

from __future__ import annotations

import pytest
from sqlalchemy import update
from tests.support import (
    add_customer,
    add_product,
    add_supplier,
    cashier,
    open_shift,
    stock_in,
)

from pharmadesk.application.dto import FinancialSummary, ProductSalesRow, ReturnLineInput
from pharmadesk.application.permissions import Actor
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.infrastructure.persistence.models import SaleItem
from pharmadesk.infrastructure.persistence.session import local_today_iso

PRICE = "100.00"


def _app(container: object) -> AppContainer:
    assert isinstance(container, AppContainer)
    return container


def _actor(admin: object) -> Actor:
    assert isinstance(admin, Actor)
    return admin


def _sale(
    app: AppContainer,
    actor: Actor,
    *,
    barcode: str,
    quantity: str,
    discount: str | None = None,
    payment_type: str = "cash",
    customer_id: int | None = None,
    down_payment: str = "0",
) -> int:
    cart = app.pos.new_cart()
    app.pos.scan(actor, cart, barcode, Quantity(quantity))
    if discount is not None:
        app.pos.set_invoice_discount(actor, cart, Money(discount))
    result = app.sales.post_sale(
        actor,
        cart,
        payment_type=payment_type,
        customer_id=customer_id,
        down_payment=Money(down_payment),
        tendered=Money("1000") if payment_type == "cash" else None,
    )
    return result.sale_id


def _return(
    app: AppContainer,
    actor: Actor,
    sale_id: int,
    *,
    qty: str,
    mode: str = "cash",
) -> None:
    line = app.sales.get_sale(sale_id, actor=actor).lines[0]
    app.sales.return_sale(
        actor,
        sale_id=sale_id,
        lines=[ReturnLineInput(sale_item_id=line.id, qty_units=Quantity(qty))],
        refund_mode=mode,
        reason="مرتجع اختبار التقارير المالية",
    )


def _summary(app: AppContainer, actor: Actor) -> FinancialSummary:
    today = local_today_iso()
    return app.reports.financial_summary(actor, date_from=today, date_to=today)


def _sales_row(app: AppContainer, actor: Actor):
    today = local_today_iso()
    rows = app.reports.sales_report(actor, date_from=today, date_to=today, include_cost=True)
    assert len(rows) == 1
    return rows[0]


def test_discount_then_full_cash_return_leaves_zero_sales_and_zero_profit(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="820001", price=PRICE)
    stock_in(app, actor, product_id, qty="10", cost="60.00")
    open_shift(app, actor)

    sale_id = _sale(app, actor, barcode="820001", quantity="2", discount="40")
    _return(app, actor, sale_id, qty="2", mode="cash")

    summary = _summary(app, actor)
    assert summary.gross_sales == Money("200")
    assert summary.invoice_discounts == Money("40")
    assert summary.net_sales == Money("160")
    assert summary.returns_cash == Money("160")
    assert summary.returns_net == Money("160")
    assert summary.net_sales_after_returns == Money.zero()
    assert summary.cogs_sales == Money("120")
    assert summary.cogs_returned == Money("120")
    assert summary.cogs_net == Money.zero()
    assert summary.gross_profit == Money.zero()
    assert summary.net_profit == Money.zero()

    row = _sales_row(app, actor)
    assert row.subtotal == Money("200")
    assert row.discount == Money("40")
    assert row.returns == Money("160")
    assert row.net_sales == Money.zero()
    assert row.cost == Money("120")
    assert row.returns_cost == Money("120")
    assert row.net_cost == Money.zero()
    assert row.profit == Money.zero()


def test_returned_cost_uses_original_batch_cost_not_current_wac(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="820002", price=PRICE)
    supplier_id = add_supplier(app, actor)
    stock_in(
        app, actor, product_id, qty="5", cost="60.00", batch_no="FIN-B1", supplier_id=supplier_id
    )
    open_shift(app, actor)
    sale_id = _sale(app, actor, barcode="820002", quantity="2")

    # A new expensive purchase changes the product WAC afterwards.
    stock_in(
        app, actor, product_id, qty="10", cost="90.00", batch_no="FIN-B2", supplier_id=supplier_id
    )
    _return(app, actor, sale_id, qty="1", mode="cash")

    summary = _summary(app, actor)
    assert summary.cogs_sales == Money("120")
    assert summary.cogs_returned == Money("60")
    assert summary.cogs_net == Money("60")

    today = local_today_iso()
    products = app.reports.product_sales_report(actor, date_from=today, date_to=today)
    row = next(item for item in products if isinstance(item, ProductSalesRow))
    assert row.returns_cost == Money("60")
    assert row.profit == Money("40")


def test_multiple_partial_returns_are_not_counted_twice(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="820003", price="25.00")
    stock_in(app, actor, product_id, qty="10", cost="10.00")
    open_shift(app, actor)
    sale_id = _sale(app, actor, barcode="820003", quantity="4", discount="10")

    _return(app, actor, sale_id, qty="1", mode="cash")
    first = _summary(app, actor)
    assert first.returns_net == Money("22.50")
    assert first.cogs_returned == Money("10")
    assert first.net_sales_after_returns == Money("67.50")
    assert first.cogs_net == Money("30")
    assert first.gross_profit == Money("37.50")

    _return(app, actor, sale_id, qty="1", mode="cash")
    second = _summary(app, actor)
    assert second.returns_net == Money("45")
    assert second.cogs_returned == Money("20")
    assert second.net_sales_after_returns == Money("45")
    assert second.cogs_net == Money("20")
    assert second.gross_profit == Money("25")


def test_cash_and_credit_returns_are_reported_separately(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    cash_product = add_product(app, actor, barcode="820004", price=PRICE)
    credit_product = add_product(app, actor, barcode="820005", price=PRICE)
    supplier_id = add_supplier(app, actor)
    stock_in(
        app,
        actor,
        cash_product,
        qty="5",
        cost="60.00",
        batch_no="FIN-CASH",
        supplier_id=supplier_id,
    )
    stock_in(
        app,
        actor,
        credit_product,
        qty="5",
        cost="60.00",
        batch_no="FIN-CREDIT",
        supplier_id=supplier_id,
    )
    open_shift(app, actor)
    customer_id = add_customer(app, actor, name="عميل مرتجع آجل", credit_limit="1000")

    cash_sale = _sale(app, actor, barcode="820004", quantity="1")
    credit_sale = _sale(
        app,
        actor,
        barcode="820005",
        quantity="1",
        payment_type="credit",
        customer_id=customer_id,
    )
    _return(app, actor, cash_sale, qty="1", mode="cash")
    _return(app, actor, credit_sale, qty="1", mode="credit_note")

    summary = _summary(app, actor)
    assert summary.returns_cash == Money("100")
    assert summary.returns_credit == Money("100")
    assert summary.returns_net == Money("200")
    assert summary.net_sales == Money("200")
    assert summary.net_sales_after_returns == Money.zero()


def test_collections_and_expenses_do_not_rewrite_sales_and_profit(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="820006", price=PRICE)
    stock_in(app, actor, product_id, qty="10", cost="60.00")
    open_shift(app, actor)
    customer_id = add_customer(app, actor, name="عميل تحصيل", credit_limit="1000")

    _sale(
        app,
        actor,
        barcode="820006",
        quantity="2",
        payment_type="credit",
        customer_id=customer_id,
    )
    app.customers.collect_payment(actor, customer_id=customer_id, amount=Money("50"))
    app.cash.add_expense(actor, category="إيجار", amount=Money("20"), note="اختبار")

    summary = _summary(app, actor)
    assert summary.gross_sales == Money("200")
    assert summary.net_sales == Money("200")
    assert summary.collections == Money("50")
    assert summary.expenses == Money("20")
    assert summary.gross_profit == Money("80")
    assert summary.net_profit == Money("60")


def test_cost_and_profit_are_hidden_without_reports_cost(container: object, admin: object) -> None:
    app = _app(container)
    owner = _actor(admin)
    product_id = add_product(app, owner, barcode="820007", price=PRICE)
    stock_in(app, owner, product_id, qty="10", cost="60.00")
    open_shift(app, owner)
    _sale(app, owner, barcode="820007", quantity="2", discount="40")

    reader = cashier(app, owner)
    summary = _summary(app, reader)
    assert summary.cost_available is False
    assert summary.net_profit is None
    assert summary.cogs_sales == Money.zero()
    assert summary.gross_profit == Money.zero()
    assert any("مخفية" in note for note in summary.notes)
    # Sale, discount and return figures are not cost data and stay visible.
    assert summary.net_sales == Money("160")

    row = _sales_row(app, reader)
    assert row.net_sales == Money("160")
    assert row.cost == Money.zero()
    assert row.profit == Money.zero()


def test_legacy_rows_without_cost_show_incomplete_net_profit(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="820008", price=PRICE)
    stock_in(app, actor, product_id, qty="10", cost="60.00")
    open_shift(app, actor)
    sale_id = _sale(app, actor, barcode="820008", quantity="1")

    # Simulate a historical sales line booked before cost tracking existed.
    with app.db.transaction() as session:
        session.execute(
            update(SaleItem).where(SaleItem.sale_id == sale_id).values(cost_total=Money.zero())
        )

    summary = _summary(app, actor)
    assert summary.cost_available is True
    assert summary.net_profit is None
    assert any("بلا تكلفة" in note for note in summary.notes)


def test_financial_summary_requires_reports_view(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    without_reports = Actor(
        user_id=actor.user_id,
        username="noreports",
        full_name="مستخدم بلا تقارير",
        role_code="CASHIER",
        permissions=frozenset(),
    )
    today = local_today_iso()
    with pytest.raises(Exception, match="صلاحية"):
        app.reports.financial_summary(without_reports, date_from=today, date_to=today)
