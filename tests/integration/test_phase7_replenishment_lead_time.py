"""Phase 7D: supplier lead time is explicit and only then raises suggestions."""

from __future__ import annotations

from typing import cast

import pytest
from tests.support import add_product, open_shift, stock_in

from pharmadesk.application.errors import ValidationError
from pharmadesk.application.permissions import Actor
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity


def _prepare(container: AppContainer, actor: Actor, *, lead_time_days: int) -> tuple[int, int]:
    supplier_id = container.purchasing.create_supplier(
        actor, name=f"مورد المدة {lead_time_days}", lead_time_days=lead_time_days
    )
    product_id = add_product(
        container, actor, name="سيفبودوكسيم 200", barcode="730001", min_stock="10"
    )
    stock_in(container, actor, product_id, qty="90", supplier_id=supplier_id)
    open_shift(container, actor)
    cart = container.pos.new_cart()
    container.pos.scan(actor, cart, "730001", Quantity("85"))
    container.sales.post_sale(actor, cart, payment_type="cash", tendered=Money("10000"))
    return supplier_id, product_id


def test_lead_time_raises_the_suggestion_and_explains_why(
    container: AppContainer, admin: object
) -> None:
    actor = cast(Actor, admin)
    _supplier_id, product_id = _prepare(container, actor, lead_time_days=10)

    plan = container.replenishment.plan(actor)
    row = next(item for item in plan.rows if item.product_id == product_id)

    assert row.sellable_base == Quantity("5")
    assert row.shortfall_base == Quantity("5")
    assert row.lead_time_days == 10
    assert row.reorder_target_base == Quantity("28.330")
    assert row.suggested_qty_base == Quantity("23.330")
    assert "مدة التوريد المسجلة 10" in row.reason


def test_unknown_lead_time_keeps_the_registered_minimum(
    container: AppContainer, admin: object
) -> None:
    actor = cast(Actor, admin)
    _supplier_id, product_id = _prepare(container, actor, lead_time_days=0)

    plan = container.replenishment.plan(actor)
    row = next(item for item in plan.rows if item.product_id == product_id)

    assert row.lead_time_days == 0
    assert row.reorder_target_base is None
    assert row.suggested_qty_base == Quantity("5")
    assert "مدة التوريد المسجلة" not in row.reason


def test_supplier_lead_time_round_trips_and_rejects_invalid_values(
    container: AppContainer, admin: object
) -> None:
    actor = cast(Actor, admin)
    supplier_id = container.purchasing.create_supplier(actor, name="مورد التوريد", lead_time_days=7)

    listed = {row.id: row for row in container.purchasing.list_suppliers(actor=actor)}
    assert listed[supplier_id].lead_time_days == 7

    with pytest.raises(ValidationError):
        container.purchasing.create_supplier(actor, name="مورد خطأ", lead_time_days=-1)
    with pytest.raises(ValidationError):
        container.purchasing.create_supplier(actor, name="مورد خطأ 2", lead_time_days=400)
