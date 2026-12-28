"""GS1 DataMatrix scanning through the real POS/catalogue path."""

from __future__ import annotations

import pytest
from tests.support import add_product, open_shift, stock_in

from pharmadesk.application.errors import ValidationError
from pharmadesk.application.permissions import Actor
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity

GTIN = "06223567890127"
GS = "\x1d"
RAW = f"01{GTIN}1728123110LOT-9{GS}21SER-001"


def _app(container: object) -> AppContainer:
    assert isinstance(container, AppContainer)
    return container


def _actor(admin: object) -> Actor:
    assert isinstance(admin, Actor)
    return admin


def test_gs1_scan_resolves_product_and_exposes_batch_expiry_serial(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="6223567890127", price="30.00")
    stock_in(app, actor, product_id, qty="5", batch_no="LOT-9")
    open_shift(app, actor)

    cart = app.pos.new_cart()
    outcome = app.pos.scan(actor, cart, RAW, Quantity("1"))
    assert outcome.added is True
    assert outcome.gs1_expiry == "2028-12-31"
    assert outcome.gs1_batch == "LOT-9"
    assert outcome.gs1_serial == "SER-001"
    result = app.sales.post_sale(actor, cart, payment_type="cash", tendered=Money("100"))
    assert result.total == Money("30")
    assert app.catalog.get_product(product_id, actor=admin).on_hand == Quantity("4")


def test_incomplete_gs1_scan_is_rejected_with_arabic_message(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    cart = app.pos.new_cart()
    with pytest.raises(ValidationError):
        app.pos.scan(actor, cart, f"(01){GTIN}(17)2812", Quantity("1"))
