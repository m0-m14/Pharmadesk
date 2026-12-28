"""Deterministic money allocation used by invoice discounts and refunds."""

from __future__ import annotations

import pytest

from pharmadesk.domain.money import Money
from pharmadesk.domain.pricing import allocate_proportionally, prorate_money
from pharmadesk.domain.quantity import Quantity


def _sum(values: list[Money]) -> Money:
    return Money.sum(values)


def test_allocation_always_sums_to_the_total_exactly() -> None:
    weights = [Money("33.33"), Money("33.33"), Money("33.34")]
    shares = allocate_proportionally(Money("10"), weights)
    assert _sum(shares) == Money("10")
    assert sum(1 for share in shares if share > Money.zero()) == 3


def test_allocation_uses_stable_largest_remainder_tie_break() -> None:
    # One cent over three equal weights at cent precision: earliest index wins.
    shares = allocate_proportionally(Money("0.01"), [Money("1"), Money("1"), Money("1")], places=2)
    assert shares == [Money("0.01"), Money.zero(), Money.zero()]
    # At the full storage scale the same tie awards the extra storage unit first.
    fine = allocate_proportionally(Money("0.01"), [Money("1"), Money("1"), Money("1")])
    assert fine == [Money("0.0034"), Money("0.0033"), Money("0.0033")]
    assert _sum(fine) == Money("0.01")


def test_allocation_handles_four_decimal_money() -> None:
    shares = allocate_proportionally(
        Money("0.0003"), [Money("1"), Money("1"), Money("1")], places=4
    )
    assert shares == [Money("0.0001"), Money("0.0001"), Money("0.0001")]
    assert _sum(shares) == Money("0.0003")


def test_allocation_at_two_decimals_returns_cent_values() -> None:
    shares = allocate_proportionally(Money("10"), [Money("1"), Money("1"), Money("1")], places=2)
    assert shares == [Money("3.34"), Money("3.33"), Money("3.33")]
    assert _sum(shares) == Money("10")


def test_zero_discount_allocates_zeros() -> None:
    assert allocate_proportionally(Money.zero(), [Money("5"), Money("7")]) == [
        Money.zero(),
        Money.zero(),
    ]


def test_cannot_allocate_money_across_zero_weights() -> None:
    with pytest.raises(ValueError):
        allocate_proportionally(Money("1"), [Money.zero(), Money.zero()])


def test_cannot_allocate_more_precision_than_requested() -> None:
    with pytest.raises(ValueError):
        allocate_proportionally(Money("1.001"), [Money("1")], places=2)


def test_prorate_uses_cumulative_quantities_without_drift() -> None:
    amount = Money("100")
    whole = Quantity("3")
    assert prorate_money(amount, Quantity("1"), whole) == Money("33.33")
    assert prorate_money(amount, Quantity("2"), whole) == Money("66.67")
    assert prorate_money(amount, Quantity("3"), whole) == Money("100")
