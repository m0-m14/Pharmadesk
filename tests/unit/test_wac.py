"""Pure WAC calculations: return, inbound addition and WAC-valued decrement."""

from __future__ import annotations

from decimal import Decimal

import pytest

from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.domain.wac import (
    wac_after_addition,
    wac_after_decrement,
    wac_after_return,
)


def test_return_deducts_actual_cost_from_remaining_value() -> None:
    change = wac_after_return(
        qty_before=Quantity("20"),
        wac_before=Money("15"),
        returned_qty=Quantity("10"),
        returned_value=Decimal("200"),
    )

    assert change.wac_after == Money("10")
    assert change.qty_after == Quantity("10")
    assert change.value_before == Money("300")
    assert change.movement_value == Money("200")
    assert change.value_target == Money("100")
    assert change.value_after == Money("100")
    assert change.rounding_residual == Money.zero()
    assert change.shortfall == Money.zero()
    assert change.wac_floor_applied is False


def test_return_rounds_wac_to_four_places_and_records_residual() -> None:
    change = wac_after_return(
        qty_before=Quantity("4"),
        wac_before=Money("30"),
        returned_qty=Quantity("1"),
        returned_value=Decimal("20"),
    )

    assert change.wac_after == Money("33.3333")
    assert change.value_target == Money("100")
    assert change.value_after == Money("99.9999")
    assert change.rounding_residual == Money("0.0001")


def test_full_return_keeps_last_wac_without_dividing_by_zero() -> None:
    change = wac_after_return(
        qty_before=Quantity("10"),
        wac_before=Money("15"),
        returned_qty=Quantity("10"),
        returned_value=Decimal("140"),
    )

    assert change.qty_after == Quantity.zero()
    assert change.wac_after == Money("15")
    assert change.zero_qty_residual == Money("10")
    assert change.shortfall == Money.zero()
    assert change.wac_floor_applied is False


def test_negative_remaining_value_floors_wac_and_records_shortfall() -> None:
    change = wac_after_return(
        qty_before=Quantity("10"),
        wac_before=Money("10"),
        returned_qty=Quantity("5"),
        returned_value=Decimal("120"),
    )

    assert change.qty_after == Quantity("5")
    assert change.wac_after == Money.zero()
    assert change.wac_floor_applied is True
    assert change.shortfall == Money("20")
    assert change.value_target == Money("-20")
    assert change.value_after == Money.zero()
    assert change.rounding_residual == Money.zero()


def test_addition_uses_specified_cost_and_default_wac_keeps_it_unchanged() -> None:
    specified = wac_after_addition(
        qty_before=Quantity("10"),
        wac_before=Money("10"),
        added_qty=Quantity("10"),
        unit_cost=Money("20"),
    )
    assert specified.wac_after == Money("15")
    assert specified.movement_value == Money("200")
    assert specified.rounding_residual == Money.zero()

    at_current_wac = wac_after_addition(
        qty_before=Quantity("10"),
        wac_before=Money("15"),
        added_qty=Quantity("5"),
        unit_cost=Money("15"),
    )
    assert at_current_wac.wac_after == Money("15")
    assert at_current_wac.movement_value == Money("75")


def test_addition_over_a_shortage_only_values_the_positive_remainder() -> None:
    change = wac_after_addition(
        qty_before=Quantity("-3"),
        wac_before=Money("10"),
        added_qty=Quantity("5"),
        unit_cost=Money("12"),
    )

    assert change.qty_after == Quantity("2")
    assert change.wac_after == Money("12")
    assert change.value_before == Money.zero()
    assert change.movement_value == Money("24")
    assert change.value_after == Money("24")


def test_decrement_keeps_wac_and_reduces_value_at_that_wac() -> None:
    change = wac_after_decrement(
        qty_before=Quantity("20"),
        wac_before=Money("15"),
        removed_qty=Quantity("5"),
    )

    assert change.qty_after == Quantity("15")
    assert change.wac_after == Money("15")
    assert change.movement_value == Money("75")
    assert change.value_after == Money("225")
    assert change.wac_floor_applied is False


@pytest.mark.parametrize(
    ("function", "kwargs"),
    [
        (
            wac_after_return,
            {
                "qty_before": Quantity("1"),
                "wac_before": Money("10"),
                "returned_qty": Quantity.zero(),
                "returned_value": Decimal("0"),
            },
        ),
        (
            wac_after_return,
            {
                "qty_before": Quantity("1"),
                "wac_before": Money("10"),
                "returned_qty": Quantity("1"),
                "returned_value": Decimal("-1"),
            },
        ),
        (
            wac_after_addition,
            {
                "qty_before": Quantity("1"),
                "wac_before": Money("10"),
                "added_qty": Quantity("1"),
                "unit_cost": Money("-1"),
            },
        ),
        (
            wac_after_decrement,
            {
                "qty_before": Quantity("1"),
                "wac_before": Money("10"),
                "removed_qty": Quantity.zero(),
            },
        ),
    ],
)
def test_invalid_inputs_are_rejected(function: object, kwargs: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        function(**kwargs)  # type: ignore[operator]
