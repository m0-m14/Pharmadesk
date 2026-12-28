"""End-to-end pharmacy day: purchase, checkout, credit, return, collection, close."""

from __future__ import annotations

from tests.support import add_customer, add_product, open_shift, stock_in

from pharmadesk.application.dto import ReturnLineInput
from pharmadesk.application.permissions import Actor
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity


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
    quantity: str = "2",
    tendered: str = "100",
) -> int:
    cart = app.pos.new_cart()
    app.pos.scan(actor, cart, barcode, Quantity(quantity))
    result = app.sales.post_sale(actor, cart, payment_type="cash", tendered=Money(tendered))
    return result.sale_id


def test_dashboard_and_shift_summary_use_posted_money_totals(
    container: object, admin: object
) -> None:
    """Regression: coalesce defaults must be bindable integers, not Money objects."""
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="111111", price="25.00")
    stock_in(app, actor, product_id, qty="10", cost="10.00")
    shift_id = open_shift(app, actor, opening_float="500")
    _cash_sale(app, actor, barcode="111111", quantity="2", tendered="100")

    dashboard = app.reports.dashboard(actor=admin)
    assert dashboard.sales_total == Money("50")
    assert dashboard.sales_count == 1
    assert dashboard.cash_total == Money("50")
    assert dashboard.credit_total == Money.zero()
    assert dashboard.expenses_total == Money.zero()
    assert dashboard.shift_open is True

    summary = app.cash.shift_summary(shift_id, actor=admin)
    assert summary.sales_total == Money("50")
    assert summary.sales_count == 1
    assert summary.cash_in == Money("50")
    assert summary.expected_cash == Money("550")

    stock = app.reports.stock_report(actor)
    assert len(stock) == 1
    assert stock[0].on_hand == Quantity("8")

    sales_rows = app.reports.sales_report(
        actor, date_from=summary.business_date, date_to=summary.business_date, include_cost=True
    )
    assert len(sales_rows) == 1
    assert sales_rows[0].total == Money("50")
    assert sales_rows[0].cost == Money("20")
    assert sales_rows[0].profit == Money("30")


def test_full_pharmacy_day_closes_balanced(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="222222", price="20.00", min_stock="5")
    # Purchase: 30 units at 12.00 on an expiry-based batch.
    stock_in(app, actor, product_id, qty="30", cost="12.00", batch_no="DAY-1")
    shift_id = open_shift(app, actor, opening_float="500")

    cash_sale = _cash_sale(app, actor, barcode="222222", quantity="3", tendered="100")
    cash_detail = app.sales.get_sale(cash_sale, actor=admin)
    assert cash_detail.total == Money("60")
    assert cash_detail.paid_total == Money("60")
    assert cash_detail.due_total == Money.zero()

    customer_id = add_customer(app, actor, name="عميل اليوم", credit_limit="1000")
    credit_cart = app.pos.new_cart()
    app.pos.scan(actor, credit_cart, "222222", Quantity("5"))
    credit_sale = app.sales.post_sale(
        actor,
        credit_cart,
        payment_type="credit",
        customer_id=customer_id,
        down_payment=Money("20"),
    )
    assert credit_sale.total == Money("100")
    assert credit_sale.paid_total == Money("20")
    assert credit_sale.due_total == Money("80")

    detail = app.sales.get_sale(cash_sale, actor=admin)
    line = detail.lines[0]
    app.sales.return_sale(
        actor,
        sale_id=cash_sale,
        lines=[
            ReturnLineInput(
                sale_item_id=line.id,
                qty_units=Quantity("1"),
                disposition="restock",
                inspection_reference="INSP-DAY-1",
            )
        ],
        refund_mode="cash",
        reason="عميل أعاد علبة",
    )
    returned = app.sales.get_sale(cash_sale, actor=admin)
    assert returned.lines[0].returned_base == Quantity("1")

    collection = app.customers.collect_payment(
        actor, customer_id=customer_id, amount=Money("30"), notes="تحصيل جزئي"
    )
    assert collection > 0
    customer = next(
        row
        for row in app.customers.list_customers(text="عميل اليوم", actor=admin)
        if row.id == customer_id
    )
    assert customer.balance == Money("50")

    app.cash.add_expense(actor, category="نظافة", amount=Money("15"), note="مستلزمات")

    summary_before = app.cash.shift_summary(shift_id, actor=admin)
    assert summary_before.sales_total == Money("160")
    assert summary_before.credit_total == Money("80")
    assert summary_before.expenses_total == Money("15")
    expected = app.sales.expected_cash_for_shift(shift_id, actor=admin)
    # 500 float + 60 cash sale + 20 down payment + 30 collection - 20 refund - 15 expense
    assert expected == Money("575")

    closed = app.cash.close_shift(actor, counted_cash=expected, reason="إغلاق اليوم")
    assert closed.status == "closed"
    assert closed.variance == Money.zero()
    assert closed.expected_cash == expected

    dashboard = app.reports.dashboard(actor=admin)
    assert dashboard.shift_open is False
    assert dashboard.sales_total == Money("160")
    assert dashboard.credit_total == Money("80")
    assert dashboard.expenses_total == Money("15")
    assert dashboard.customer_debt == Money("50")

    backup = app.backup.create_backup(actor, note="إغلاق اليوم")
    valid, message = app.backup.verify_backup(backup.path, actor=admin)
    assert valid, message
    assert backup.sha256
