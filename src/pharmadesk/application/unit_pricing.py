"""Derived sub-unit (e.g. strip-per-box) creation and repricing helpers.

A pharmacy sells a box of 3 strips and wants to sell a single strip at a third
of the box price.  The strip is stored as a local ``ProductUnit`` whose factor
is the 3-decimal reciprocal of its parent (``0.333``) and whose price is an
integer division of the parent price.  Whenever the parent price changes from
the catalogue or from a manual edit, every local sub-unit that follows it is
recalculated automatically.  Explicit catalogue unit prices are never touched.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from pharmadesk.domain.money import Money
from pharmadesk.domain.pricing import (
    derived_sub_unit_count,
    divide_money,
    divide_quantity,
)
from pharmadesk.domain.quantity import Quantity
from pharmadesk.infrastructure.persistence.models import ProductUnit


@dataclass(frozen=True, slots=True)
class DerivedReprice:
    unit: ProductUnit
    sub_unit_count: int
    old_price: Money
    new_price: Money


def derive_sub_unit(
    reference_factor: Quantity, reference_price: Money, count: int
) -> tuple[Quantity, Money]:
    """Return the factor and price of one of ``count`` equal sub-units."""
    return divide_quantity(reference_factor, count), divide_money(reference_price, count)


def _direct_derived(
    units: Sequence[ProductUnit], reference: ProductUnit, new_reference_price: Money
) -> list[DerivedReprice]:
    planned: list[DerivedReprice] = []
    for candidate in units:
        if candidate.id == reference.id or candidate.catalog_source != "local":
            continue
        count = derived_sub_unit_count(reference.factor_to_base, candidate.factor_to_base)
        if count is None:
            continue
        # The nearest integer-multiple parent owns the derivation, so a larger
        # package (e.g. a carton of 12 boxes) never overrides the box price a
        # strip was derived from.
        if any(
            other.id not in (reference.id, candidate.id)
            and candidate.factor_to_base < other.factor_to_base < reference.factor_to_base
            and derived_sub_unit_count(other.factor_to_base, candidate.factor_to_base) is not None
            for other in units
        ):
            continue
        new_price = divide_money(new_reference_price, count)
        if new_price == candidate.retail_price:
            continue
        planned.append(
            DerivedReprice(
                unit=candidate,
                sub_unit_count=count,
                old_price=candidate.retail_price,
                new_price=new_price,
            )
        )
    return planned


def plan_derived_repricing(
    units: Sequence[ProductUnit], reference: ProductUnit, new_reference_price: Money
) -> list[DerivedReprice]:
    """Plan local sub-unit price updates, cascading to smaller derived units."""
    planned: list[DerivedReprice] = []
    queue: list[tuple[ProductUnit, Money]] = [(reference, new_reference_price)]
    while queue:
        current_reference, current_price = queue.pop(0)
        for item in _direct_derived(units, current_reference, current_price):
            planned.append(item)
            queue.append((item.unit, item.new_price))
    return planned
