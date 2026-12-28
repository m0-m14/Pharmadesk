"""Tests for OD-40 stale open shift guard during checkout."""

from __future__ import annotations

from datetime import date

import pytest
from tests.support import add_product, make_ean13, open_shift, stock_in

from pharmadesk.application.errors import ShiftRequiredError
from pharmadesk.application.permissions import SALES_CREATE, Actor
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.bootstrap.paths import WorkspacePaths
from pharmadesk.domain.clock import FixedClock
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity


def test_checkout_blocks_stale_open_shift_unless_manager_overrides(
    workspace: WorkspacePaths,
) -> None:
    clock = FixedClock(date(2026, 12, 10))
    app = AppContainer.create(workspace, clock=clock)
    try:
        admin = app.create_initial_admin(
            full_name="مدير النظام", username="admin", password="StrongPass1"
        )
        barcode = make_ean13("622100000009")
        product_id = add_product(app, admin, barcode=barcode, price="10.00")
        stock_in(app, admin, product_id, qty="10", batch_no="STALE-1")
        open_shift(app, admin, opening_float="100")

        # Advance clock to next day while shift stays open.
        clock.advance(1)

        cart = app.pos.new_cart()
        app.pos.scan(admin, cart, barcode, Quantity("1"))
        with pytest.raises(ShiftRequiredError, match="بتاريخ قديم"):
            app.sales.post_sale(admin, cart, payment_type="cash", tendered=Money("20"))

        cashier = Actor(
            user_id=admin.user_id,
            username=admin.username,
            full_name="كاشير",
            role_code="cashier",
            permissions=frozenset({SALES_CREATE}),
        )
        with pytest.raises(ShiftRequiredError, match="بتاريخ قديم"):
            app.sales.post_sale(
                cashier,
                cart,
                payment_type="cash",
                tendered=Money("20"),
                allow_stale_shift=True,
            )

        res = app.sales.post_sale(
            admin,
            cart,
            payment_type="cash",
            tendered=Money("20"),
            allow_stale_shift=True,
        )
        assert res.sale_id > 0
        logs = [
            entry
            for entry in app.audit.entries(admin, limit=1000)
            if entry.action == "shift.stale_override"
        ]
        assert len(logs) == 1
    finally:
        app.close()
