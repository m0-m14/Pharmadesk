"""SEC-01: purchase cost must never reach an actor without ``REPORTS_COST``.

The checks go straight to the application services, not through the UI, so a
new screen that forgets to hide a column still cannot leak acquisition cost.
"""

from __future__ import annotations

import pytest
from tests.support import add_product, cashier, open_shift, stock_in

from pharmadesk.application.permissions import (
    CATALOGUE_READ,
    CUSTOMERS_READ,
    INVENTORY_READ,
    REPORTS_VIEW,
    SALES_READ,
    Actor,
    PermissionDeniedError,
)
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.infrastructure.persistence.session import local_today_iso


def _app(container: object) -> AppContainer:
    assert isinstance(container, AppContainer)
    return container


def _actor(admin: object) -> Actor:
    assert isinstance(admin, Actor)
    return admin


def _pharmacist(app: AppContainer, admin: Actor) -> Actor:
    app.auth.create_user(
        admin,
        username="pharmacist1",
        full_name="صيدلي أول",
        password="StrongPass1",
        role_code="PHARMACIST",
    )
    temporary = app.auth.authenticate("pharmacist1", "StrongPass1")
    return app.auth.change_own_password(temporary, "StrongPass1", "StrongPass2")


def _sale(app: AppContainer, admin: Actor, barcode: str) -> int:
    cart = app.pos.new_cart()
    app.pos.scan(admin, cart, barcode, Quantity("1"))
    return app.sales.post_sale(admin, cart, payment_type="cash", tendered=Money("100")).sale_id


def _fixture_data(app: AppContainer, admin: Actor) -> tuple[int, int, int]:
    """Return ``(product_id, purchase_id, sale_id)`` with real cost data."""
    product_id = add_product(app, admin, barcode="770001", price="30.00", min_stock="5")
    purchase_id = stock_in(
        app,
        admin,
        product_id,
        qty="10",
        cost="18.00",
        batch_no="SEC-1",
        expiry_date="2035-01-31",
    )
    open_shift(app, admin)
    sale_id = _sale(app, admin, "770001")
    return product_id, purchase_id, sale_id


def test_cashier_never_sees_cost_in_any_service(container: object, admin: object) -> None:
    app = _app(container)
    owner = _actor(admin)
    product_id, purchase_id, sale_id = _fixture_data(app, owner)
    reader = cashier(app, owner)
    today = local_today_iso()

    detail = app.catalog.get_product(product_id, actor=reader)
    assert detail.cost_wac == Money.zero()
    assert detail.retail_price == Money("30")

    batches = app.inventory.list_batches(product_id=product_id, actor=reader)
    assert batches and all(row.unit_cost == Money.zero() for row in batches)

    movements = app.inventory.movements(product_id=product_id, actor=reader)
    assert movements and all(row.unit_cost == Money.zero() for row in movements)

    sale = app.sales.get_sale(sale_id, actor=reader)
    assert sale.lines
    assert all(line.unit_cost_wac == Money.zero() for line in sale.lines)
    assert all(line.cost_total == Money.zero() for line in sale.lines)
    # Sale prices are not cost data and must remain visible.
    assert sale.lines[0].unit_price == Money("30")

    stock = app.reports.stock_report(reader)
    assert stock
    assert all(row.cost_wac == Money.zero() for row in stock)
    assert all(row.stock_value == Money.zero() for row in stock)
    assert all(row.sellable_value == Money.zero() for row in stock)
    assert stock[0].retail_value != Money.zero()

    expiry = app.reports.expiry_report(reader, days=365 * 12, include_expired=True)
    assert expiry
    assert all(row.unit_cost == Money.zero() for row in expiry)

    sales = app.reports.sales_report(reader, date_from=today, date_to=today)
    assert sales
    assert all(row.cost == Money.zero() and row.profit == Money.zero() for row in sales)

    products = app.reports.product_sales_report(reader, date_from=today, date_to=today)
    assert products
    assert all(row.cost == Money.zero() and row.profit == Money.zero() for row in products)

    with pytest.raises(PermissionDeniedError):
        app.inventory.total_stock_value(reader)
    with pytest.raises(PermissionDeniedError):
        app.reports.total_stock_value(reader)

    # Purchase documents and supplier balances expose acquisition cost too.
    with pytest.raises(PermissionDeniedError):
        app.purchasing.list_suppliers(actor=reader)
    with pytest.raises(PermissionDeniedError):
        app.purchasing.list_invoices(actor=reader)
    with pytest.raises(PermissionDeniedError):
        app.purchasing.get_invoice(purchase_id, actor=reader)
    supplier_id = app.purchasing.list_suppliers(actor=owner)[0].id
    with pytest.raises(PermissionDeniedError):
        app.purchasing.supplier_statement(supplier_id, actor=reader)


def test_pharmacist_and_manager_see_cost(container: object, admin: object) -> None:
    app = _app(container)
    owner = _actor(admin)
    product_id, purchase_id, sale_id = _fixture_data(app, owner)
    pharmacist = _pharmacist(app, owner)
    today = local_today_iso()

    for reader in (owner, pharmacist):
        assert app.catalog.get_product(product_id, actor=reader).cost_wac == Money("18")
        batches = app.inventory.list_batches(product_id=product_id, actor=reader)
        assert batches[0].unit_cost == Money("18")
        assert app.inventory.total_stock_value(reader) == Money("162")
        assert app.reports.total_stock_value(reader) == Money("162")
        sale = app.sales.get_sale(sale_id, actor=reader)
        assert sale.lines[0].cost_total == Money("18")
        stock = app.reports.stock_report(reader)
        assert stock[0].cost_wac == Money("18")
        expiry = app.reports.expiry_report(reader, days=365 * 12, include_expired=True)
        assert expiry[0].unit_cost == Money("18")
        sales = app.reports.sales_report(reader, date_from=today, date_to=today)
        assert sales[0].cost == Money("18")
        assert app.purchasing.get_invoice(purchase_id, actor=reader).lines


def test_user_without_cost_permission_and_anonymous_are_fail_closed(
    container: object, admin: object
) -> None:
    app = _app(container)
    owner = _actor(admin)
    product_id, purchase_id, sale_id = _fixture_data(app, owner)
    limited = Actor(
        user_id=999,
        username="reports-only",
        full_name="مستخدم تقارير",
        role_code="CUSTOMER_SERVICE",
        permissions=frozenset(
            {REPORTS_VIEW, CATALOGUE_READ, INVENTORY_READ, SALES_READ, CUSTOMERS_READ}
        ),
    )

    assert app.catalog.get_product(product_id, actor=limited).cost_wac == Money.zero()
    assert app.inventory.list_batches(product_id=product_id, actor=limited)[0].unit_cost == (
        Money.zero()
    )
    assert app.sales.get_sale(sale_id, actor=limited).lines[0].cost_total == Money.zero()
    assert app.reports.stock_report(limited)[0].cost_wac == Money.zero()
    with pytest.raises(PermissionDeniedError):
        app.inventory.total_stock_value(limited)
    with pytest.raises(PermissionDeniedError):
        app.purchasing.get_invoice(purchase_id, actor=limited)

    # An anonymous caller cannot reach a read use case at all: the actor is a
    # required argument, so a new screen cannot silently omit it.
    for call in (
        lambda: app.catalog.get_product(product_id),
        lambda: app.inventory.list_batches(product_id=product_id),
        lambda: app.sales.get_sale(sale_id),
    ):
        with pytest.raises(TypeError):
            call()
    with pytest.raises(PermissionDeniedError):
        app.purchasing.get_invoice(purchase_id)
