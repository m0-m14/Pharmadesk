"""Commercial workflow audit: money and stock outcomes, not just exceptions."""

from __future__ import annotations

import pytest
from tests.support import (
    add_customer,
    add_product,
    add_supplier,
    cashier,
    open_shift,
    stock_in,
)

from pharmadesk.application.dto import (
    ProductInput,
    PurchaseLineInput,
    ReturnLineInput,
    UnitInput,
)
from pharmadesk.application.errors import StockFailure, ValidationError
from pharmadesk.application.permissions import Actor, PermissionDeniedError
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


def _product(app: AppContainer, actor: Actor, barcode: str, price: str = "20.00") -> int:
    return add_product(app, actor, barcode=barcode, price=price)


def _cash_sale(app: AppContainer, actor: Actor, barcode: str, qty: str, paid: str) -> int:
    cart = app.pos.new_cart()
    app.pos.scan(actor, cart, barcode, Quantity(qty))
    return app.sales.post_sale(actor, cart, payment_type="cash", tendered=Money(paid)).sale_id


def test_purchase_from_two_suppliers_updates_wac(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = _product(app, actor, "600001")
    supplier_a = add_supplier(app, actor, name="مورد أ")
    supplier_b = add_supplier(app, actor, name="مورد ب")
    detail = app.catalog.get_product(product_id, actor=actor)
    unit_id = detail.units[0].id
    today = local_today_iso()

    app.purchasing.create_purchase(
        actor,
        supplier_id=supplier_a,
        invoice_date=today,
        items=[
            PurchaseLineInput(
                product_id=product_id,
                unit_id=unit_id,
                qty_units=Quantity("10"),
                unit_cost=Money("10.00"),
                batch_no="A-1",
            )
        ],
    )
    assert app.catalog.get_product(product_id, actor=actor).cost_wac == Money("10")

    app.purchasing.create_purchase(
        actor,
        supplier_id=supplier_b,
        invoice_date=today,
        items=[
            PurchaseLineInput(
                product_id=product_id,
                unit_id=unit_id,
                qty_units=Quantity("10"),
                unit_cost=Money("20.00"),
                batch_no="B-1",
            )
        ],
    )
    product = app.catalog.get_product(product_id, actor=actor)
    assert product.on_hand == Quantity("20")
    assert product.cost_wac == Money("15")


def test_mixed_units_and_multi_line_invoice(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    units = (
        UnitInput(
            name_ar="قرص",
            factor_to_base=Quantity("1"),
            retail_price=Money("2.00"),
            barcode="610001",
            is_default_sale=True,
            is_default_purchase=True,
        ),
        UnitInput(
            name_ar="شريط",
            factor_to_base=Quantity("10"),
            retail_price=Money("18.00"),
            barcode="610002",
        ),
        UnitInput(
            name_ar="علبة",
            factor_to_base=Quantity("100"),
            retail_price=Money("170.00"),
            barcode="610003",
        ),
    )
    product_id = app.catalog.create_product(
        actor,
        ProductInput(
            name_ar="دواء متعدد الوحدات",
            base_unit_name="قرص",
            retail_price=Money("2.00"),
            units=units,
        ),
    )
    second_id = _product(app, actor, "610004", price="50.00")
    supplier_id = add_supplier(app, actor, name="مورد الوحدات")
    detail = app.catalog.get_product(product_id, actor=admin)
    box = next(unit for unit in detail.units if unit.name_ar == "علبة")
    second_unit = app.catalog.get_product(second_id, actor=admin).units[0]
    today = local_today_iso()
    app.purchasing.create_purchase(
        actor,
        supplier_id=supplier_id,
        invoice_date=today,
        items=[
            PurchaseLineInput(
                product_id=product_id,
                unit_id=box.id,
                qty_units=Quantity("2"),
                unit_cost=Money("100.00"),
                batch_no="MIX-1",
                expiry_date="2030-12-31",
            ),
            PurchaseLineInput(
                product_id=second_id,
                unit_id=second_unit.id,
                qty_units=Quantity("5"),
                unit_cost=Money("30.00"),
                batch_no="SEC-1",
                expiry_date="2030-12-31",
            ),
        ],
    )
    open_shift(app, actor)

    cart = app.pos.new_cart()
    app.pos.scan(actor, cart, "610002", Quantity("1"))
    app.pos.scan(actor, cart, "610003", Quantity("1"))
    app.pos.scan(actor, cart, "610004", Quantity("2"))
    assert [line.qty_base for line in cart.items] == [
        Quantity("10"),
        Quantity("100"),
        Quantity("2"),
    ]
    result = app.sales.post_sale(actor, cart, payment_type="cash", tendered=Money("500"))
    assert result.total == Money("18.00") + Money("170.00") + Money("100.00")
    detail_sale = app.sales.get_sale(result.sale_id, actor=admin)
    assert len(detail_sale.lines) == 3
    assert app.catalog.get_product(product_id, actor=admin).on_hand == Quantity("90")
    assert app.catalog.get_product(second_id, actor=admin).on_hand == Quantity("3")


def test_multi_batch_sale_consumes_batches_in_fefo_order(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = _product(app, actor, "620001")
    supplier_id = add_supplier(app, actor, name="مورد التشغيلات")
    stock_in(
        app,
        actor,
        product_id,
        qty="3",
        batch_no="LATE",
        expiry_date="2030-12-31",
        supplier_id=supplier_id,
    )
    stock_in(
        app,
        actor,
        product_id,
        qty="3",
        batch_no="EARLY",
        expiry_date="2028-12-31",
        supplier_id=supplier_id,
    )
    open_shift(app, actor)
    _cash_sale(app, actor, "620001", "5", "200")

    batches = {
        row.batch_no: row.qty_on_hand
        for row in app.inventory.list_batches(
            product_id=product_id, include_empty=True, actor=admin
        )
    }
    assert batches == {"EARLY": Quantity.zero(), "LATE": Quantity("1")}


def test_partial_then_full_return_restores_stock_and_cash(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = _product(app, actor, "630001")
    stock_in(app, actor, product_id, qty="10")
    shift_id = open_shift(app, actor, opening_float="500")
    sale_id = _cash_sale(app, actor, "630001", "4", "100")
    assert app.catalog.get_product(product_id, actor=admin).on_hand == Quantity("6")
    line = app.sales.get_sale(sale_id, actor=admin).lines[0]

    app.sales.return_sale(
        actor,
        sale_id=sale_id,
        lines=[ReturnLineInput(sale_item_id=line.id, qty_units=Quantity("1"))],
        refund_mode="cash",
        reason="مرتجع جزئي",
    )
    assert app.catalog.get_product(product_id, actor=admin).on_hand == Quantity("7")
    assert app.sales.get_sale(sale_id, actor=admin).lines[0].returned_base == Quantity("1")
    assert app.sales.expected_cash_for_shift(shift_id, actor=admin) == Money("560")

    app.sales.return_sale(
        actor,
        sale_id=sale_id,
        lines=[ReturnLineInput(sale_item_id=line.id, qty_units=Quantity("3"))],
        refund_mode="cash",
        reason="مرتجع كامل للمتبقي",
    )
    assert app.catalog.get_product(product_id, actor=admin).on_hand == Quantity("10")
    assert app.sales.get_sale(sale_id, actor=admin).lines[0].returned_base == Quantity("4")
    assert app.sales.expected_cash_for_shift(shift_id, actor=admin) == Money("500")

    with pytest.raises(ValidationError):
        app.sales.return_sale(
            actor,
            sale_id=sale_id,
            lines=[ReturnLineInput(sale_item_id=line.id, qty_units=Quantity("1"))],
            refund_mode="cash",
            reason="زيادة عن المتاح",
        )


def test_void_restores_stock_and_cash_and_hides_sale_from_totals(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = _product(app, actor, "640001")
    stock_in(app, actor, product_id, qty="10")
    shift_id = open_shift(app, actor, opening_float="500")
    sale_id = _cash_sale(app, actor, "640001", "2", "100")
    assert app.sales.expected_cash_for_shift(shift_id, actor=admin) == Money("540")

    app.sales.void_sale(actor, sale_id, reason="إلغاء فاتورة")
    assert app.catalog.get_product(product_id, actor=admin).on_hand == Quantity("10")
    assert app.sales.expected_cash_for_shift(shift_id, actor=admin) == Money("500")
    assert app.sales.get_sale(sale_id, actor=admin).status == "voided"
    assert app.reports.dashboard(actor=admin).sales_total == Money.zero()

    with pytest.raises(ValidationError):
        app.sales.void_sale(actor, sale_id, reason="إلغاء مكرر")


def test_credit_sale_partial_and_repeated_collections(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = _product(app, actor, "650001", price="40.00")
    stock_in(app, actor, product_id, qty="10")
    open_shift(app, actor)
    customer_id = add_customer(app, actor, name="عميل التقسيط", credit_limit="1000")
    cart = app.pos.new_cart()
    app.pos.scan(actor, cart, "650001", Quantity("5"))
    sale = app.sales.post_sale(
        actor,
        cart,
        payment_type="credit",
        customer_id=customer_id,
        down_payment=Money("50"),
    )
    assert sale.total == Money("200")
    assert sale.due_total == Money("150")

    app.customers.collect_payment(actor, customer_id=customer_id, amount=Money("60"))
    app.customers.collect_payment(actor, customer_id=customer_id, amount=Money("90"))
    detail = app.sales.get_sale(sale.sale_id, actor=admin)
    assert detail.due_total == Money.zero()
    assert detail.payment_status == "paid"
    customer = next(
        row for row in app.customers.list_customers(actor=admin) if row.id == customer_id
    )
    assert customer.balance == Money.zero()

    ledger = app.customers.statement(customer_id, actor=admin)
    assert sum(1 for row in ledger if row.entry_type == "payment") == 2
    assert ledger[-1].balance == Money.zero()


def test_expense_and_close_match_real_cash(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = _product(app, actor, "660001", price="30.00")
    stock_in(app, actor, product_id, qty="10")
    shift_id = open_shift(app, actor, opening_float="300")
    _cash_sale(app, actor, "660001", "2", "100")
    app.cash.add_expense(actor, category="نقل", amount=Money("40"), note="توصيل")

    expected = app.sales.expected_cash_for_shift(shift_id, actor=admin)
    assert expected == Money("320")
    closed = app.cash.close_shift(actor, counted_cash=Money("320"), reason="إغلاق")
    assert closed.variance == Money.zero()
    assert closed.expected_cash == Money("320")


def test_unauthorized_void_and_inventory_adjust_are_rejected(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = _product(app, actor, "670001")
    stock_in(app, actor, product_id, qty="10")
    open_shift(app, actor)
    sale_id = _cash_sale(app, actor, "670001", "1", "100")
    cashier_actor = cashier(app, actor)
    batch_id = app.inventory.list_batches(product_id=product_id, actor=admin)[0].id

    with pytest.raises(PermissionDeniedError):
        app.sales.void_sale(cashier_actor, sale_id, reason="محاولة غير مصرح بها")
    with pytest.raises(PermissionDeniedError):
        app.inventory.adjust(
            cashier_actor,
            batch_id=batch_id,
            qty_delta=Quantity("-1"),
            reason="محاولة غير مصرح بها",
        )


def test_negative_stock_requires_permission_and_reason(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = _product(app, actor, "680001")
    # A cost history is required before a shortage can be valued.
    stock_in(app, actor, product_id, qty="1", cost="10.00", batch_no="SEED")
    open_shift(app, actor)
    cashier_actor = cashier(app, actor)

    unauthorised = app.pos.new_cart()
    app.pos.scan(cashier_actor, unauthorised, "680001", Quantity("2"))
    with pytest.raises(StockFailure):
        app.sales.post_sale(
            cashier_actor,
            unauthorised,
            payment_type="cash",
            tendered=Money("100"),
            override_reason="نقص استلام",
        )

    no_reason = app.pos.new_cart()
    app.pos.scan(actor, no_reason, "680001", Quantity("2"))
    with pytest.raises(StockFailure):
        app.sales.post_sale(actor, no_reason, payment_type="cash", tendered=Money("100"))

    authorised = app.pos.new_cart()
    app.pos.scan(actor, authorised, "680001", Quantity("2"))
    result = app.sales.post_sale(
        actor,
        authorised,
        payment_type="cash",
        tendered=Money("100"),
        override_reason="نقص استلام موثق",
    )
    assert result.sale_id > 0
    assert app.catalog.get_product(product_id, actor=admin).on_hand == Quantity("-1")
    batches = {
        row.batch_no: row.qty_on_hand
        for row in app.inventory.list_batches(
            product_id=product_id, include_empty=True, actor=admin
        )
    }
    assert batches["SHORTAGE"] == Quantity("-1")


def test_failed_multi_line_sale_rolls_back_all_stock_changes(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    first = _product(app, actor, "690001")
    second = _product(app, actor, "690002")
    stock_in(app, actor, first, qty="5", batch_no="ONE")
    seller = add_supplier(app, actor, name="مورد لقطة")
    detail = app.catalog.get_product(second, actor=admin)
    app.purchasing.create_purchase(
        actor,
        supplier_id=seller,
        invoice_date=local_today_iso(),
        items=[
            PurchaseLineInput(
                product_id=second,
                unit_id=detail.units[0].id,
                qty_units=Quantity("1"),
                unit_cost=Money("10"),
                batch_no="TWO",
            )
        ],
    )
    open_shift(app, actor)
    cart = app.pos.new_cart()
    app.pos.scan(actor, cart, "690001", Quantity("2"))
    app.pos.scan(actor, cart, "690002", Quantity("5"))
    before = len(app.sales.list_sales(actor=admin))

    with pytest.raises(StockFailure):
        app.sales.post_sale(actor, cart, payment_type="cash", tendered=Money("200"))

    assert app.catalog.get_product(first, actor=admin).on_hand == Quantity("5")
    assert app.catalog.get_product(second, actor=admin).on_hand == Quantity("1")
    assert len(app.sales.list_sales(actor=admin)) == before


def test_retry_same_cart_is_idempotent(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = _product(app, actor, "700001", price="10.00")
    stock_in(app, actor, product_id, qty="10")
    shift_id = open_shift(app, actor, opening_float="100")
    cart = app.pos.new_cart()
    app.pos.scan(actor, cart, "700001", Quantity("2"))

    first = app.sales.post_sale(actor, cart, payment_type="cash", tendered=Money("50"))
    second = app.sales.post_sale(actor, cart, payment_type="cash", tendered=Money("50"))

    assert second.sale_id == first.sale_id
    assert len(app.sales.list_sales(actor=admin)) == 1
    assert app.catalog.get_product(product_id, actor=admin).on_hand == Quantity("8")
    assert app.sales.expected_cash_for_shift(shift_id, actor=admin) == Money("120")


def test_historical_reports_survive_collection_and_return(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = _product(app, actor, "710001", price="50.00")
    stock_in(app, actor, product_id, qty="10")
    open_shift(app, actor)
    customer_id = add_customer(app, actor, name="عميل التاريخ", credit_limit="1000")
    cart = app.pos.new_cart()
    app.pos.scan(actor, cart, "710001", Quantity("4"))
    sale = app.sales.post_sale(actor, cart, payment_type="credit", customer_id=customer_id)
    today = local_today_iso()
    before = app.reports.sales_report(actor, date_from=today, date_to=today)
    credit_before = app.reports.dashboard(actor=admin).credit_total
    assert before[0].total == Money("200")
    assert credit_before == Money("200")

    app.customers.collect_payment(actor, customer_id=customer_id, amount=Money("50"))
    line = app.sales.get_sale(sale.sale_id, actor=admin).lines[0]
    app.sales.return_sale(
        actor,
        sale_id=sale.sale_id,
        lines=[ReturnLineInput(sale_item_id=line.id, qty_units=Quantity("1"))],
        refund_mode="credit_note",
        reason="مرتجع على الحساب",
    )

    after = app.reports.sales_report(actor, date_from=today, date_to=today)
    assert after[0].total == before[0].total
    assert app.reports.dashboard(actor=admin).credit_total == credit_before
    assert app.catalog.get_product(product_id, actor=admin).on_hand == Quantity("7")
