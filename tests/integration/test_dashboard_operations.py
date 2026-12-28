"""Correctness and performance guards for the daily operations dashboard.

The dashboard is a read-only composition: these tests pin the separation
between invoiced sales, collections and cash movement, the permission boundary
around cost/margin, the "registered threshold only" rule for stock alerts and
reorder suggestions, and the query budget on a realistically sized database.
"""

from __future__ import annotations

import time
from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import event, select
from tests.support import (
    add_customer,
    add_product,
    add_supplier,
    cashier,
    open_shift,
    stock_in,
)

from pharmadesk.application.dto import ReturnLineInput
from pharmadesk.application.ids import new_uid
from pharmadesk.application.permissions import (
    REPORTS_VIEW,
    Actor,
    PermissionDeniedError,
)
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.infrastructure.persistence.models import (
    Batch,
    Product,
    ProductUnit,
    Sale,
    SaleItem,
    Shift,
)
from pharmadesk.infrastructure.persistence.session import utc_now_iso


def _app(container: object) -> AppContainer:
    assert isinstance(container, AppContainer)
    return container


def _actor(value: object) -> Actor:
    assert isinstance(value, Actor)
    return value


def _stock(
    app: AppContainer,
    actor: Actor,
    product_id: int,
    *,
    qty: str = "100",
    batch_no: str = "B-001",
    expiry_date: str = "2030-12-31",
    cost: str = "10.00",
) -> None:
    """Receive stock with a unique supplier so one test can stock many products."""
    supplier = add_supplier(app, actor, name=f"مورد {batch_no}")
    stock_in(
        app,
        actor,
        product_id,
        qty=qty,
        batch_no=batch_no,
        expiry_date=expiry_date,
        cost=cost,
        supplier_id=supplier,
    )


def _sell(
    app: AppContainer,
    actor: Actor,
    barcode: str,
    qty: str,
    *,
    payment_type: str = "cash",
    customer_id: int | None = None,
    down_payment: Money | None = None,
) -> int:
    cart = app.pos.new_cart()
    app.pos.scan(actor, cart, barcode, Quantity(qty))
    result = app.sales.post_sale(
        actor,
        cart,
        payment_type=payment_type,
        customer_id=customer_id,
        down_payment=down_payment,
        tendered=Money("1000") if payment_type == "cash" else None,
    )
    return result.sale_id


def _move_sale_to_past(app: AppContainer, sale_id: int, days: int) -> str:
    old = (app.clock.today() - timedelta(days=days)).isoformat()
    with app.db.transaction() as session:
        sale = session.get(Sale, sale_id)
        assert sale is not None
        sale.business_date = old
        shift = session.get(Shift, sale.shift_id)
        assert shift is not None
        shift.business_date = old
    return old


def test_daily_summary_separates_sales_collections_and_cash(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product = add_product(app, actor, barcode="800001", price="25.00", min_stock="5")
    stock_in(app, actor, product, qty="20", cost="10.00", batch_no="D-1")
    customer = add_customer(app, actor)
    open_shift(app, actor, opening_float="500")

    cash_sale = _sell(app, actor, "800001", "2")
    _sell(
        app,
        actor,
        "800001",
        "1",
        payment_type="credit",
        customer_id=customer,
        down_payment=Money("5"),
    )
    app.customers.collect_payment(actor, customer_id=customer, amount=Money("10"))
    app.cash.add_expense(actor, category="كهرباء", amount=Money("15"), note="فاتورة")
    detail = app.sales.get_sale(cash_sale, actor=actor)
    app.sales.return_sale(
        actor,
        sale_id=cash_sale,
        lines=[ReturnLineInput(sale_item_id=detail.lines[0].id, qty_units=Quantity("1"))],
        refund_mode="cash",
        reason="مرتجع اختبار",
    )

    today = app.clock.today().isoformat()
    data = app.dashboard.operations(actor, date_from=today, date_to=today)
    daily = data.daily

    assert daily.business_date == today
    assert daily.sales_total == Money("75.00")
    assert daily.sales_count == 2
    assert daily.average_invoice == Money("37.50")
    assert daily.cash_sales_total == Money("50.00")
    assert daily.cash_sales_count == 1
    assert daily.credit_sales_total == Money("25.00")
    assert daily.credit_sales_count == 1
    # The collected 10 was allocated to the credit invoice, so only 10 remains due.
    assert daily.credit_due_total == Money("10.00")

    # Collections are receipts, never a subtraction from invoiced sales.
    assert daily.collected_total == Money("65.00")
    receipt_pairs = {(row.source, row.method): row.amount for row in daily.receipts}
    assert receipt_pairs[("sale", "cash")] == Money("50.00")
    assert receipt_pairs[("credit_down_payment", "cash")] == Money("5.00")
    assert receipt_pairs[("collection", "cash")] == Money("10.00")

    assert daily.expenses_total == Money("15.00")
    assert daily.returns_total == Money("25.00")
    assert daily.cash_in_total == Money("65.00")
    assert daily.cash_out_total == Money("40.00")
    assert daily.net_cash_total == Money("25.00")

    movement = {(row.direction, row.category): row.amount for row in daily.cash_categories}
    assert movement[("in", "sale")] == Money("50.00")
    assert movement[("in", "sale_down_payment")] == Money("5.00")
    assert movement[("in", "customer_collection")] == Money("10.00")
    assert movement[("out", "expense")] == Money("15.00")
    assert movement[("out", "sale_return")] == Money("25.00")

    assert daily.shift_id is not None
    assert daily.shift_expected_cash == Money("525.00")


def test_dashboard_hides_cost_and_margin_from_cashier(container: object, admin: object) -> None:
    app = _app(container)
    admin_actor = _actor(admin)
    product = add_product(app, admin_actor, barcode="800010", price="30.00")
    stock_in(app, admin_actor, product, qty="10", cost="12.00", batch_no="P-1")
    open_shift(app, admin_actor)
    _sell(app, admin_actor, "800010", "1")

    cashier_actor = cashier(app, admin_actor)
    today = app.clock.today().isoformat()
    data = app.dashboard.operations(cashier_actor, date_from=today, date_to=today)

    assert data.margin.cost_available is False
    assert data.margin.cogs_net is None
    assert data.margin.gross_profit is None
    assert data.margin.margin_percent is None
    assert data.margin.net_profit is None
    assert data.margin.net_sales_after_returns == Money("30.00")
    assert all(row.profit is None for row in data.top_by_value)
    # Cashier has CUSTOMERS_READ but not PURCHASES_READ.
    assert data.accounts.customer_debt_total is not None
    assert data.accounts.supplier_debt_total is None
    assert data.accounts.draft_purchase_count is None

    # Admin sees the same sale with cost and margin filled in.
    admin_view = app.dashboard.operations(admin_actor, date_from=today, date_to=today)
    assert admin_view.margin.cost_available is True
    assert admin_view.margin.cogs_net == Money("12.00")
    assert admin_view.margin.gross_profit == Money("18.00")
    assert admin_view.margin.margin_percent == Decimal("60.00")
    assert admin_view.margin.net_profit == Money("18.00")
    assert admin_view.top_by_value[0].profit == Money("18.00")

    outsider = Actor(
        user_id=999,
        username="outsider",
        full_name="بلا صلاحية",
        role_code="NONE",
        permissions=frozenset(),
    )
    with pytest.raises(PermissionDeniedError) as excinfo:
        app.dashboard.operations(outsider, date_from=today, date_to=today)
    assert excinfo.value.permission == REPORTS_VIEW


def test_stock_alerts_use_sellable_stock_and_registered_thresholds(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    today = app.clock.today()

    low = add_product(app, actor, name="صنف منخفض", barcode="800020", min_stock="5")
    _stock(app, actor, low, qty="3", batch_no="L-1")
    no_threshold = add_product(app, actor, name="بلا حد مسجل", barcode="800021", min_stock="0")
    _stock(app, actor, no_threshold, qty="2", batch_no="N-1")
    out = add_product(app, actor, name="صنف نافد", barcode="800022", min_stock="5")
    _stock(app, actor, out, qty="2", batch_no="O-1")
    expiring = add_product(app, actor, name="قارب الانتهاء", barcode="800023", min_stock="0")
    _stock(
        app,
        actor,
        expiring,
        qty="2",
        batch_no="E-1",
        expiry_date=(today + timedelta(days=20)).isoformat(),
    )
    expired = add_product(app, actor, name="منتهي", barcode="800024", min_stock="0")
    _stock(
        app,
        actor,
        expired,
        qty="4",
        batch_no="X-1",
        expiry_date=(today - timedelta(days=3)).isoformat(),
    )
    quarantine = add_product(app, actor, name="محجور", barcode="800025", min_stock="5")
    _stock(app, actor, quarantine, qty="10", batch_no="Q-1")
    with app.db.transaction() as session:
        batch = session.scalars(select(Batch).where(Batch.product_id == quarantine)).one()
        batch.status = "quarantined"
        # Sell the "out" product completely so the physical balance is zero.
        out_batch = session.scalars(select(Batch).where(Batch.product_id == out)).one()
        out_batch.qty_on_hand_base = Quantity.zero()
        stock_row = session.get(Product, out)
        assert stock_row is not None
        stock_row.on_hand_base = Quantity.zero()

    data = app.dashboard.operations(actor, date_from=today.isoformat(), date_to=today.isoformat())
    stock = data.stock

    low_ids = {row.product_id for row in stock.low_stock}
    out_ids = {row.product_id for row in stock.out_of_stock}
    assert low in low_ids
    assert no_threshold not in low_ids
    assert no_threshold not in out_ids
    assert out in out_ids
    # A quarantined batch is physical stock but not sellable stock: the product
    # is both "zero sellable" and "below its registered threshold".
    assert quarantine in out_ids
    assert quarantine in low_ids
    assert expired in out_ids
    assert expired not in low_ids
    assert expiring not in low_ids
    assert expiring not in out_ids

    assert stock.low_stock_count == 3
    assert stock.out_of_stock_count == 3
    assert stock.expiring_count >= 1
    assert stock.expired_count >= 1
    assert {row.product_id for row in stock.expiring} >= {expiring}
    assert {row.product_id for row in stock.expired} >= {expired}
    expiry_row = next(row for row in stock.expiring if row.product_id == expiring)
    assert expiry_row.days_left == 20


def test_reorder_suggestions_never_invent_a_threshold(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    open_shift(app, actor)
    today = app.clock.today().isoformat()

    reorder = add_product(app, actor, name="يحتاج طلب", barcode="800030", min_stock="10")
    _stock(app, actor, reorder, qty="100", batch_no="R-1")
    at_threshold = add_product(app, actor, name="عند الحد", barcode="800031", min_stock="5")
    _stock(app, actor, at_threshold, qty="5", batch_no="R-2")
    no_threshold = add_product(app, actor, name="حد صفر", barcode="800032", min_stock="0")
    _stock(app, actor, no_threshold, qty="1", batch_no="R-3")

    sale_id = _sell(app, actor, "800030", "30")
    detail = app.sales.get_sale(sale_id, actor=actor)
    app.sales.return_sale(
        actor,
        sale_id=sale_id,
        lines=[ReturnLineInput(sale_item_id=detail.lines[0].id, qty_units=Quantity("10"))],
        refund_mode="cash",
        reason="مرتجع اختبار",
    )
    # Force a shortage after the sale/return so the suggestion is exercised on a
    # registered threshold rather than on invented demand.
    with app.db.transaction() as session:
        batches = session.scalars(select(Batch).where(Batch.product_id == reorder)).all()
        for index, batch in enumerate(batches):
            batch.status = "active"
            batch.qty_on_hand_base = Quantity("4") if index == 0 else Quantity.zero()
        product_row = session.get(Product, reorder)
        assert product_row is not None
        product_row.on_hand_base = Quantity("4")

    data = app.dashboard.operations(actor, date_from=today, date_to=today)
    suggestions = {row.product_id: row for row in data.reorder}
    assert reorder in suggestions
    suggestion = suggestions[reorder]
    assert suggestion.sellable == Quantity("4")
    assert suggestion.min_stock == Quantity("10")
    # (30 sold - 10 returned) / 30 lookback days = 0.667 per day.
    assert suggestion.avg_daily_sales == Quantity("0.667")
    assert suggestion.suggested_qty == Quantity("6")
    assert suggestion.days_cover is not None
    assert suggestion.days_cover == pytest.approx(6.0, abs=0.01)
    assert at_threshold not in suggestions
    assert no_threshold not in suggestions


def test_top_products_and_margin_follow_selected_period(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    product = add_product(app, actor, barcode="800040", price="30.00", min_stock="0")
    stock_in(app, actor, product, qty="50", cost="10.00", batch_no="T-1")
    open_shift(app, actor)

    old_sale = _sell(app, actor, "800040", "1")
    _sell(app, actor, "800040", "2")
    old_date = _move_sale_to_past(app, old_sale, 10)

    today = app.clock.today()
    week_from = (today - timedelta(days=6)).isoformat()
    today_iso = today.isoformat()

    week = app.dashboard.operations(actor, date_from=week_from, date_to=today_iso)
    assert week.top_by_qty[0].product_id == product
    assert week.top_by_qty[0].qty_base == Quantity("2")
    assert week.top_by_value[0].revenue == Money("60.00")
    assert week.margin.net_sales_after_returns == Money("60.00")
    assert week.margin.cogs_net == Money("20.00")
    assert week.margin.gross_profit == Money("40.00")

    month_from = (today - timedelta(days=29)).isoformat()
    month = app.dashboard.operations(actor, date_from=month_from, date_to=today_iso)
    assert month.top_by_qty[0].qty_base == Quantity("3")
    assert month.top_by_value[0].revenue == Money("90.00")
    assert month.margin.net_sales_after_returns == Money("90.00")
    assert month.margin.cogs_net == Money("30.00")

    detail = app.sales.get_sale(old_sale, actor=actor)
    assert detail.business_date == old_date
    # Daily figures stay on today even when the ranking window is one month.
    assert month.daily.business_date == today_iso
    assert month.daily.sales_total == Money("60.00")


def test_accounts_watch_flags_overdue_credit(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    product = add_product(app, actor, barcode="800050", price="60.00", min_stock="0")
    stock_in(app, actor, product, qty="10", cost="20.00", batch_no="A-1")
    customer = add_customer(app, actor, name="عميل متأخر")
    open_shift(app, actor)

    sale_id = _sell(
        app,
        actor,
        "800050",
        "1",
        payment_type="credit",
        customer_id=customer,
        down_payment=Money("20"),
    )
    _move_sale_to_past(app, sale_id, 45)

    today = app.clock.today().isoformat()
    data = app.dashboard.operations(actor, date_from=today, date_to=today)
    accounts = data.accounts

    assert accounts.customer_debt_total == Money("40.00")
    assert accounts.customer_debt_count == 1
    assert accounts.overdue_total == Money("40.00")
    assert accounts.overdue_count == 1
    assert accounts.open_credit_total == Money("40.00")
    assert accounts.open_credit_count == 1
    assert len(accounts.overdue_customers) == 1
    overdue = accounts.overdue_customers[0]
    assert overdue.customer_id == customer
    assert overdue.due_total == Money("40.00")
    assert overdue.days_overdue == 45


def test_dormant_requires_enough_history_and_excludes_recent_sales(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    app.settings.update(actor, {"dashboard.dormant_days": 60})
    static = add_product(app, actor, name="راكد دائمًا", barcode="800060", min_stock="0")
    _stock(app, actor, static, qty="10", batch_no="S-1")
    recent = add_product(app, actor, name="يباع اليوم", barcode="800061", min_stock="0")
    _stock(app, actor, recent, qty="10", batch_no="S-2")
    old = add_product(app, actor, name="بيع قديم", barcode="800062", min_stock="0")
    _stock(app, actor, old, qty="10", batch_no="S-3")
    open_shift(app, actor)

    _sell(app, actor, "800061", "1")
    old_sale = _sell(app, actor, "800062", "1")

    today = app.clock.today().isoformat()
    before = app.dashboard.operations(actor, date_from=today, date_to=today)
    assert before.stock.dormant_available is False
    assert before.stock.dormant_count == 0
    assert before.stock.dormant == ()
    assert "لا يكفي سجل المبيعات" in before.stock.dormant_note

    _move_sale_to_past(app, old_sale, 100)
    after = app.dashboard.operations(actor, date_from=today, date_to=today)
    assert after.stock.dormant_available is True
    dormant_ids = {row.product_id for row in after.stock.dormant}
    assert static in dormant_ids
    assert old in dormant_ids
    assert recent not in dormant_ids
    assert after.stock.dormant_count == 2


def test_operations_query_budget_on_realistic_volume(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    open_shift(app, actor)
    shift = app.cash.current_shift(actor=actor)
    assert shift is not None
    shift_id = shift.shift_id
    today = app.clock.today()

    product_rows = 400
    unit_ids: list[int] = []
    product_ids: list[int] = []
    with app.db.transaction() as session:
        for index in range(product_rows):
            product = Product(
                uid=new_uid(),
                name_ar=f"صنف قياسي {index:04d}",
                name_en=f"Scale Item {index:04d}",
                scientific_name="Paracetamol",
                base_unit_name="علبة",
                min_stock_base=Quantity("5") if index % 4 == 0 else Quantity.zero(),
                is_active=True,
                cost_wac=Money("10.00"),
                retail_price=Money("20.00"),
                on_hand_base=Quantity("12"),
                created_at=utc_now_iso(),
                updated_at=utc_now_iso(),
            )
            session.add(product)
            session.flush()
            product_ids.append(product.id)
            unit = ProductUnit(
                product_id=product.id,
                name_ar="علبة",
                factor_to_base=Quantity("1"),
                retail_price=Money("20.00"),
                is_default_sale=True,
                is_default_purchase=True,
            )
            session.add(unit)
            session.flush()
            unit_ids.append(unit.id)
            session.add(
                Batch(
                    uid=new_uid(),
                    product_id=product.id,
                    batch_no=f"SB-{index:04d}",
                    expiry_date="2030-12-31",
                    received_at=utc_now_iso(),
                    unit_cost_base=Money("10.00"),
                    qty_received_base=Quantity("12"),
                    # Every fourth product is below its registered threshold.
                    qty_on_hand_base=Quantity("12" if index % 4 else "2"),
                    status="active",
                    created_at=utc_now_iso(),
                )
            )

        sale_no = 0
        for day_offset in range(1, 31):
            business_date = (today - timedelta(days=day_offset)).isoformat()
            for _ in range(20):
                sale_no += 1
                sale = Sale(
                    uid=new_uid(),
                    doc_no=f"SCALE-{sale_no:06d}",
                    business_date=business_date,
                    cashier_id=actor.user_id,
                    shift_id=shift_id,
                    type="cash",
                    subtotal=Money("40.00"),
                    taxable_total=Money("40.00"),
                    total=Money("40.00"),
                    paid_total=Money("40.00"),
                    payment_status="paid",
                    status="posted",
                    created_at=utc_now_iso(),
                )
                session.add(sale)
                session.flush()
                for line_no in range(2):
                    index = (sale_no * 2 + line_no) % product_rows
                    session.add(
                        SaleItem(
                            sale_id=sale.id,
                            product_id=product_ids[index],
                            unit_id=unit_ids[index],
                            factor=Quantity("1"),
                            qty_units=Quantity("1"),
                            qty_base=Quantity("1"),
                            unit_price=Money("20.00"),
                            unit_cost_wac=Money("10.00"),
                            line_total=Money("20.00"),
                            cost_total=Money("10.00"),
                        )
                    )

    statements = {"count": 0}

    def _count(*_args: object, **_kwargs: object) -> None:
        statements["count"] += 1

    event.listen(app.db.engine, "before_cursor_execute", _count)
    started = time.perf_counter()
    try:
        today_iso = today.isoformat()
        data = app.dashboard.operations(
            actor,
            date_from=(today - timedelta(days=29)).isoformat(),
            date_to=today_iso,
        )
    finally:
        event.remove(app.db.engine, "before_cursor_execute", _count)
    elapsed = time.perf_counter() - started
    print(f"dashboard-queries={statements['count']} elapsed={elapsed:.3f}s")

    assert data.stock.low_stock_count == product_rows // 4
    assert data.reorder
    assert data.top_by_qty
    assert data.margin.net_sales_after_returns == Money("23200.00")
    # The dashboard composes aggregates; it must not issue one query per product.
    assert statements["count"] <= 80
    assert elapsed < 5.0


def test_collection_methods_do_not_enter_cash_movement(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    product = add_product(app, actor, barcode="800070", price="40.00", min_stock="0")
    stock_in(app, actor, product, qty="10", cost="10.00", batch_no="C-1")
    customer = add_customer(app, actor)
    open_shift(app, actor)

    _sell(
        app,
        actor,
        "800070",
        "1",
        payment_type="credit",
        customer_id=customer,
        down_payment=Money("0"),
    )
    app.customers.collect_payment(actor, customer_id=customer, amount=Money("40"), method="card")

    today = app.clock.today().isoformat()
    daily = app.dashboard.operations(actor, date_from=today, date_to=today).daily
    assert daily.collected_total == Money("40.00")
    card = next(row for row in daily.receipts if row.method == "card")
    assert card.source == "collection"
    assert card.amount == Money("40.00")
    # Card collection is a receipt but not a cashbox movement.
    assert all(row.category != "customer_collection" for row in daily.cash_categories)
    assert daily.cash_in_total == Money("0.00")
    assert daily.net_cash_total == Money("0.00")


def test_contains_no_guessed_values_for_missing_data(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    today = app.clock.today().isoformat()
    data = app.dashboard.operations(actor, date_from=today, date_to=today)

    assert data.daily.sales_total == Money.zero()
    assert data.daily.sales_count == 0
    assert data.daily.shift_id is None
    assert data.stock.dormant_available is False
    assert data.reorder == ()
    assert data.top_by_qty == ()
    assert data.top_by_value == ()
    assert data.margin.cost_available is True
    assert data.margin.net_sales_after_returns == Money.zero()
    assert data.margin.net_profit == Money.zero()
    assert data.notes
