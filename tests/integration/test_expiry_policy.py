"""Expiry safety: expired medicine is a hard sale block on every sale path."""

from __future__ import annotations

from datetime import date, timedelta

import pytest
from tests.support import (
    add_customer,
    add_product,
    add_supplier,
    open_shift,
    stock_in,
)

from pharmadesk.application.dto import ReturnLineInput
from pharmadesk.application.errors import StockFailure
from pharmadesk.application.permissions import Actor
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.infrastructure.persistence.models import Batch, SaleReturnItem
from pharmadesk.infrastructure.persistence.session import local_today_iso

TODAY = date.fromisoformat(local_today_iso())
YESTERDAY = (TODAY - timedelta(days=1)).isoformat()
TOMORROW = (TODAY + timedelta(days=1)).isoformat()
FUTURE = (TODAY + timedelta(days=800)).isoformat()
GS = "\x1d"
GTIN = "06223567890127"


def _app(container: object) -> AppContainer:
    assert isinstance(container, AppContainer)
    return container


def _actor(admin: object) -> Actor:
    assert isinstance(admin, Actor)
    return admin


def _batch(app: AppContainer, product_id: int, batch_no: str):
    rows = app.inventory.list_batches(
        product_id=product_id, include_empty=True, actor=app.require_actor()
    )
    return next(row for row in rows if row.batch_no == batch_no)


def _set_expiry(app: AppContainer, batch_id: int, expiry: str) -> None:
    with app.db.transaction() as session:
        batch = session.get(Batch, batch_id)
        assert batch is not None
        batch.expiry_date = expiry


def test_sale_before_expiry_is_allowed(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="556001", price="20.00")
    stock_in(app, actor, product_id, qty="5", batch_no="OK", expiry_date=TOMORROW)
    open_shift(app, actor)

    cart = app.pos.new_cart()
    app.pos.scan(actor, cart, "556001", Quantity("1"))
    result = app.sales.post_sale(actor, cart, payment_type="cash", tendered=Money("100"))

    assert result.total == Money("20")
    assert _batch(app, product_id, "OK").qty_on_hand == Quantity("4")


def test_sale_on_expiry_day_is_allowed(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="556002", price="20.00")
    stock_in(app, actor, product_id, qty="5", batch_no="TODAY", expiry_date=TODAY.isoformat())
    open_shift(app, actor)

    cart = app.pos.new_cart()
    app.pos.scan(actor, cart, "556002", Quantity("1"))
    result = app.sales.post_sale(actor, cart, payment_type="cash", tendered=Money("100"))

    assert result.total == Money("20")
    assert _batch(app, product_id, "TODAY").qty_on_hand == Quantity("4")


def test_sale_next_day_is_hard_blocked_with_batch_and_expiry(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="556003", price="20.00")
    stock_in(app, actor, product_id, qty="5", batch_no="EXPIRED", expiry_date=YESTERDAY)
    open_shift(app, actor)

    cart = app.pos.new_cart()
    outcome = app.pos.scan(actor, cart, "556003", Quantity("1"))
    assert "منتهية الصلاحية" in outcome.expiry_warning
    alerts = app.pos.expiry_alerts(actor, cart)
    assert [(row.batch_no, row.expired) for row in alerts] == [("EXPIRED", True)]

    with pytest.raises(StockFailure) as caught:
        app.sales.post_sale(actor, cart, payment_type="cash", tendered=Money("100"))

    message = str(caught.value)
    assert "EXPIRED" in message
    assert YESTERDAY in message
    assert "لا يمكن بيع" in message
    assert _batch(app, product_id, "EXPIRED").qty_on_hand == Quantity("5")
    assert app.sales.list_sales(actor=admin) == []


def test_gs1_barcode_with_expired_package_is_blocked_at_scan(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="6223567890127", price="30.00")
    stock_in(app, actor, product_id, qty="5", batch_no="VALID", expiry_date=FUTURE)
    open_shift(app, actor)

    raw = f"01{GTIN}1720010110EXP-BATCH{GS}21SER-001"
    cart = app.pos.new_cart()
    with pytest.raises(StockFailure) as caught:
        app.pos.scan(actor, cart, raw, Quantity("1"))

    message = str(caught.value)
    assert "EXP-BATCH" in message
    assert "2020-01-01" in message
    assert "لا يمكن بيع" in message
    assert cart.is_empty()


def test_fefo_skips_expired_batch_and_sells_only_valid_stock(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="556004", price="20.00")
    supplier_id = add_supplier(app, actor, name="مورد الصلاحية")
    stock_in(
        app,
        actor,
        product_id,
        qty="5",
        batch_no="OLD",
        expiry_date=YESTERDAY,
        supplier_id=supplier_id,
    )
    stock_in(
        app,
        actor,
        product_id,
        qty="5",
        batch_no="VALID",
        expiry_date=FUTURE,
        supplier_id=supplier_id,
    )
    open_shift(app, actor)

    cart = app.pos.new_cart()
    outcome = app.pos.scan(actor, cart, "556004", Quantity("3"))
    assert outcome.expiry_warning == ""
    app.sales.post_sale(actor, cart, payment_type="cash", tendered=Money("100"))

    assert _batch(app, product_id, "OLD").qty_on_hand == Quantity("5")
    assert _batch(app, product_id, "VALID").qty_on_hand == Quantity("2")


def test_negative_stock_override_cannot_bypass_expiry(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="556005", price="20.00")
    supplier_id = add_supplier(app, actor, name="مورد التجاوز")
    stock_in(
        app,
        actor,
        product_id,
        qty="1",
        batch_no="VALID",
        expiry_date=FUTURE,
        supplier_id=supplier_id,
    )
    stock_in(
        app,
        actor,
        product_id,
        qty="5",
        batch_no="EXPIRED",
        expiry_date=YESTERDAY,
        supplier_id=supplier_id,
    )
    open_shift(app, actor)

    cart = app.pos.new_cart()
    app.pos.scan(actor, cart, "556005", Quantity("3"))
    with pytest.raises(StockFailure) as caught:
        app.sales.post_sale(
            actor,
            cart,
            payment_type="cash",
            tendered=Money("100"),
            override_reason="نقص استلام موثق",
        )

    assert "منتهية الصلاحية" in str(caught.value)
    assert "لا يمكن تجاوز" in str(caught.value)
    assert _batch(app, product_id, "VALID").qty_on_hand == Quantity("1")
    assert _batch(app, product_id, "EXPIRED").qty_on_hand == Quantity("5")
    assert app.catalog.get_product(product_id, actor=admin).on_hand == Quantity("6")
    assert all(
        row.status != "shortage"
        for row in app.inventory.list_batches(
            product_id=product_id, include_empty=True, actor=admin
        )
    )


def test_admin_permissions_cannot_override_expiry(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="556006", price="20.00")
    stock_in(app, actor, product_id, qty="5", batch_no="EXPIRED", expiry_date=YESTERDAY)
    open_shift(app, actor)

    cart = app.pos.new_cart()
    app.pos.scan(actor, cart, "556006", Quantity("1"))
    with pytest.raises(StockFailure):
        app.sales.post_sale(
            actor,
            cart,
            payment_type="cash",
            tendered=Money("100"),
            override_reason="تجاوز بصلاحية المدير",
        )

    assert app.sales.list_sales(actor=admin) == []


def test_credit_sale_of_expired_batch_is_blocked(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="556007", price="20.00")
    stock_in(app, actor, product_id, qty="5", batch_no="EXPIRED", expiry_date=YESTERDAY)
    customer_id = add_customer(app, actor, name="عميل الصلاحية")
    open_shift(app, actor)

    cart = app.pos.new_cart()
    app.pos.scan(actor, cart, "556007", Quantity("1"))
    with pytest.raises(StockFailure):
        app.sales.post_sale(actor, cart, payment_type="credit", customer_id=customer_id)


def test_near_expiry_still_sells_with_warning(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="556008", price="20.00")
    soon = (TODAY + timedelta(days=30)).isoformat()
    stock_in(app, actor, product_id, qty="5", batch_no="SOON", expiry_date=soon)
    open_shift(app, actor)

    cart = app.pos.new_cart()
    outcome = app.pos.scan(actor, cart, "556008", Quantity("1"))
    assert "قريبة الانتهاء" in outcome.expiry_warning
    alerts = app.pos.expiry_alerts(actor, cart, warning_days=90)
    assert len(alerts) == 1
    assert alerts[0].expired is False
    result = app.sales.post_sale(actor, cart, payment_type="cash", tendered=Money("100"))
    assert result.total == Money("20")


def test_manual_quarantine_still_blocks_sale(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="556009", price="20.00")
    stock_in(app, actor, product_id, qty="5", batch_no="HELD", expiry_date=FUTURE)
    batch = _batch(app, product_id, "HELD")
    app.inventory.quarantine(actor, batch_id=batch.id, reason="اشتباه تلوث")
    open_shift(app, actor)

    cart = app.pos.new_cart()
    app.pos.scan(actor, cart, "556009", Quantity("1"))
    with pytest.raises(StockFailure):
        app.sales.post_sale(actor, cart, payment_type="cash", tendered=Money("100"))


def test_expired_return_is_quarantined_even_when_restock_requested(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="556010", price="20.00")
    stock_in(app, actor, product_id, qty="5", batch_no="RET", expiry_date=FUTURE)
    open_shift(app, actor)
    batch = _batch(app, product_id, "RET")

    cart = app.pos.new_cart()
    app.pos.scan(actor, cart, "556010", Quantity("1"))
    sale = app.sales.post_sale(actor, cart, payment_type="cash", tendered=Money("100"))
    _set_expiry(app, batch.id, YESTERDAY)

    line = app.sales.get_sale(sale.sale_id, actor=admin).lines[0]
    app.sales.return_sale(
        actor,
        sale_id=sale.sale_id,
        lines=[
            ReturnLineInput(
                sale_item_id=line.id,
                qty_units=Quantity("1"),
                disposition="restock",
            )
        ],
        refund_mode="cash",
        reason="مرتجع دواء انتهت صلاحيته",
    )

    returned = _batch(app, product_id, "RET")
    assert returned.status == "quarantined"
    assert returned.qty_on_hand == Quantity("5")
    with app.db.read() as session:
        row = session.query(SaleReturnItem).order_by(SaleReturnItem.id.desc()).first()
        assert row is not None
        assert row.disposition == "quarantine"

    blocked = app.pos.new_cart()
    app.pos.scan(actor, blocked, "556010", Quantity("1"))
    with pytest.raises(StockFailure):
        app.sales.post_sale(actor, blocked, payment_type="cash", tendered=Money("100"))


def test_partial_returns_keep_the_expired_batch_quarantined(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="556013", price="20.00")
    supplier_id = add_supplier(app, actor, name="مورد المرتجع المتعدد")
    stock_in(
        app,
        actor,
        product_id,
        qty="2",
        batch_no="FIRST",
        expiry_date=TOMORROW,
        supplier_id=supplier_id,
    )
    stock_in(
        app,
        actor,
        product_id,
        qty="2",
        batch_no="SECOND",
        expiry_date=FUTURE,
        supplier_id=supplier_id,
    )
    open_shift(app, actor)
    second_batch = _batch(app, product_id, "SECOND")

    cart = app.pos.new_cart()
    app.pos.scan(actor, cart, "556013", Quantity("3"))
    sale = app.sales.post_sale(actor, cart, payment_type="cash", tendered=Money("100"))
    assert _batch(app, product_id, "FIRST").qty_on_hand == Quantity.zero()
    assert _batch(app, product_id, "SECOND").qty_on_hand == Quantity("1")
    _set_expiry(app, second_batch.id, YESTERDAY)

    line = app.sales.get_sale(sale.sale_id, actor=admin).lines[0]
    app.sales.return_sale(
        actor,
        sale_id=sale.sale_id,
        lines=[
            ReturnLineInput(
                sale_item_id=line.id,
                qty_units=Quantity("2"),
                disposition="restock",
                inspection_reference="INSP-001",
            )
        ],
        refund_mode="cash",
        reason="مرتجع أول",
    )
    assert _batch(app, product_id, "FIRST").qty_on_hand == Quantity("2")
    assert _batch(app, product_id, "SECOND").qty_on_hand == Quantity("1")

    app.sales.return_sale(
        actor,
        sale_id=sale.sale_id,
        lines=[
            ReturnLineInput(
                sale_item_id=line.id,
                qty_units=Quantity("1"),
                disposition="restock",
                inspection_reference="INSP-002",
            )
        ],
        refund_mode="cash",
        reason="مرتجع ثانٍ من التشغيلة الثانية",
    )

    assert _batch(app, product_id, "FIRST").qty_on_hand == Quantity("2")
    expired_return = _batch(app, product_id, "SECOND")
    assert expired_return.qty_on_hand == Quantity("2")
    assert expired_return.status == "quarantined"

    blocked = app.pos.new_cart()
    app.pos.scan(actor, blocked, "556013", Quantity("3"))
    with pytest.raises(StockFailure):
        app.sales.post_sale(actor, blocked, payment_type="cash", tendered=Money("100"))


def test_default_return_does_not_reenter_sellable_stock(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="556011", price="20.00")
    stock_in(app, actor, product_id, qty="5", batch_no="RET2", expiry_date=FUTURE)
    open_shift(app, actor)

    cart = app.pos.new_cart()
    app.pos.scan(actor, cart, "556011", Quantity("1"))
    sale = app.sales.post_sale(actor, cart, payment_type="cash", tendered=Money("100"))
    line = app.sales.get_sale(sale.sale_id, actor=admin).lines[0]
    app.sales.return_sale(
        actor,
        sale_id=sale.sale_id,
        lines=[ReturnLineInput(sale_item_id=line.id, qty_units=Quantity("1"))],
        refund_mode="cash",
        reason="مرتجع افتراضي",
    )

    returned = _batch(app, product_id, "RET2")
    assert returned.status == "quarantined"
    assert returned.qty_on_hand == Quantity("5")

    blocked = app.pos.new_cart()
    app.pos.scan(actor, blocked, "556011", Quantity("1"))
    with pytest.raises(StockFailure):
        app.sales.post_sale(actor, blocked, payment_type="cash", tendered=Money("100"))


def test_void_of_expired_batch_keeps_it_quarantined(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="556012", price="20.00")
    stock_in(app, actor, product_id, qty="5", batch_no="VOID", expiry_date=FUTURE)
    open_shift(app, actor)
    batch = _batch(app, product_id, "VOID")

    cart = app.pos.new_cart()
    app.pos.scan(actor, cart, "556012", Quantity("1"))
    sale = app.sales.post_sale(actor, cart, payment_type="cash", tendered=Money("100"))
    _set_expiry(app, batch.id, YESTERDAY)
    app.sales.void_sale(actor, sale.sale_id, reason="إلغاء بعد انتهاء الصلاحية")

    restored = _batch(app, product_id, "VOID")
    assert restored.status == "quarantined"
    assert restored.qty_on_hand == Quantity("5")

    blocked = app.pos.new_cart()
    app.pos.scan(actor, blocked, "556012", Quantity("1"))
    with pytest.raises(StockFailure):
        app.sales.post_sale(actor, blocked, payment_type="cash", tendered=Money("100"))
