"""Correctness guards for the optimised report queries.

The reports select individual columns instead of ORM entities for speed; these
tests pin the numbers so the optimisation cannot silently change totals.
"""

from __future__ import annotations

from datetime import date

from tests.support import add_product, add_supplier, cashier, open_shift, stock_in

from pharmadesk.application.permissions import Actor
from pharmadesk.application.report_service import (
    ExpiryReportRow,
    ProductSalesRow,
    StockReportRow,
)
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity


def _app(container: object) -> AppContainer:
    assert isinstance(container, AppContainer)
    return container


def _actor(admin: object) -> Actor:
    assert isinstance(admin, Actor)
    return admin


def _sale(app: AppContainer, actor: Actor, barcode: str, quantity: str) -> None:
    cart = app.pos.new_cart()
    app.pos.scan(actor, cart, barcode, Quantity(quantity))
    app.sales.post_sale(actor, cart, payment_type="cash", tendered=Money("1000"))


def test_stock_and_product_sales_reports_keep_money_and_quantities(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="900001", price="25.00", min_stock="2")
    stock_in(app, actor, product_id, qty="10", cost="10.00", batch_no="R-1")
    open_shift(app, actor)

    stock = app.reports.stock_report(actor)
    assert len(stock) == 1
    row = stock[0]
    assert isinstance(row, StockReportRow)
    assert row.on_hand == Quantity("10")
    assert row.min_stock == Quantity("2")
    assert row.cost_wac == Money("10")
    assert row.retail_price == Money("25")
    assert row.stock_value == Money("100")
    assert row.retail_value == Money("250")

    _sale(app, actor, "900001", "4")

    stock = app.reports.stock_report(actor)
    assert stock[0].on_hand == Quantity("6")
    assert stock[0].stock_value == Money("60")
    assert stock[0].retail_value == Money("150")

    today = date.today().isoformat()
    product_rows = app.reports.product_sales_report(actor, date_from=today, date_to=today)
    assert len(product_rows) == 1
    sales_row = product_rows[0]
    assert isinstance(sales_row, ProductSalesRow)
    assert sales_row.qty_base == Quantity("4")
    assert sales_row.revenue == Money("100")
    assert sales_row.cost == Money("40")
    assert sales_row.profit == Money("60")


def test_low_stock_report_uses_reorder_threshold(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="900002", price="10.00", min_stock="5")
    stock_in(app, actor, product_id, qty="4", cost="5.00", batch_no="R-2")
    open_shift(app, actor)

    low = app.reports.low_stock_report(actor)
    assert len(low) == 1
    assert low[0].product_id == product_id
    assert low[0].on_hand == Quantity("4")
    assert low[0].min_stock == Quantity("5")
    assert low[0].stock_value == Money("20")
    assert low[0].retail_value == Money("40")

    stock_in(
        app,
        actor,
        product_id,
        qty="10",
        cost="5.00",
        batch_no="R-3",
        supplier_id=add_supplier(app, actor, name="شركة ثانية"),
    )
    assert app.reports.low_stock_report(actor) == []


def test_expiry_report_keeps_batch_identity_and_days_left(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="900003", price="12.00")
    stock_in(
        app, actor, product_id, qty="7", cost="6.00", batch_no="EXP-9", expiry_date="2035-06-30"
    )

    near = app.reports.expiry_report(actor, days=90, include_expired=True)
    assert near == []

    far = app.reports.expiry_report(actor, days=365 * 12, include_expired=True)
    assert len(far) == 1
    row = far[0]
    assert isinstance(row, ExpiryReportRow)
    assert row.product_name
    assert row.batch_no == "EXP-9"
    assert row.expiry_date == "2035-06-30"
    assert row.qty == Quantity("7")
    assert row.unit_cost == Money("6")
    expected_days = (date(2035, 6, 30) - date.today()).days
    assert row.days_left == expected_days


def test_reports_hide_cost_without_cost_permission(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="900004", price="30.00")
    stock_in(app, actor, product_id, qty="5", cost="20.00", batch_no="R-4")
    open_shift(app, actor)
    limited = cashier(app, actor)

    stock = app.reports.stock_report(limited)
    assert stock[0].cost_wac == Money.zero()
    assert stock[0].stock_value == Money.zero()
    # Retail value is not cost data and must stay visible.
    assert stock[0].retail_value == Money("150")
