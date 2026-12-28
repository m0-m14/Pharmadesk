"""Pure weighted-average-cost (WAC) calculations for stock value movements.

The helpers here use exact fixed-point quantities and money.  A WAC is stored at
four decimal places, so any division is rounded once at that boundary with
``ROUND_HALF_UP``.  The module performs no persistence and never rewrites
historical documents.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Context, Decimal, localcontext

from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity

_CONTEXT = Context(prec=50, rounding=ROUND_HALF_UP)
_ZERO = Decimal(0)


@dataclass(frozen=True, slots=True)
class WacChange:
    """Result of applying one stock-value movement to a product's WAC.

    ``movement_value`` is the positive value attributed to the movement.
    ``value_target`` is the remaining book value before the WAC is rounded,
    while ``value_after`` is the value implied by ``qty_after * wac_after``.
    """

    qty_before: Quantity
    qty_after: Quantity
    wac_before: Money
    wac_after: Money
    value_before: Money
    movement_value: Money
    value_target: Money
    value_after: Money
    rounding_residual: Money
    shortfall: Money
    wac_floor_applied: bool
    zero_qty_residual: Money


def _rounded(value: Decimal) -> Money:
    return Money.rounded(value, places=4)


def wac_after_return(
    *,
    qty_before: Quantity,
    wac_before: Money,
    returned_qty: Quantity,
    returned_value: Decimal,
) -> WacChange:
    """Return the WAC after a purchase return at its actual returned cost.

    ``returned_value`` is the exact sum of ``quantity * purchase unit cost`` for
    all returned lines of the product in the document.  Keeping it as a
    ``Decimal`` avoids discarding sub-fourth-decimal value before dividing.
    When the remaining value is negative, WAC floors at zero and the deficit is
    reported as ``shortfall``.  When no positive quantity remains, the previous
    WAC is kept and the unrecovered value is reported as ``zero_qty_residual``.
    """
    if returned_qty <= Quantity.zero():
        raise ValueError("returned_qty must be positive")
    if returned_value < _ZERO:
        raise ValueError("returned_value must not be negative")
    qty_after = qty_before - returned_qty
    q0 = qty_before.amount
    q1 = qty_after.amount
    w0 = wac_before.amount
    with localcontext(_CONTEXT):
        value_before_raw = q0 * w0
        value_target_raw = value_before_raw - returned_value
    value_before = _rounded(value_before_raw)
    movement_value = _rounded(returned_value)
    value_target = _rounded(value_target_raw)

    wac_after = wac_before
    rounding_residual = Money.zero()
    shortfall = Money.zero()
    floor_applied = False
    zero_qty_residual = Money.zero()

    if q1 > 0:
        with localcontext(_CONTEXT):
            if value_target_raw < 0:
                floor_applied = True
                wac_after = Money.zero()
                shortfall = _rounded(-value_target_raw)
            else:
                wac_after = _rounded(value_target_raw / q1)
        with localcontext(_CONTEXT):
            implied_raw = q1 * wac_after.amount
        value_after = _rounded(implied_raw)
        if not floor_applied:
            with localcontext(_CONTEXT):
                rounding_residual = _rounded(value_target_raw - implied_raw)
    else:
        value_after = _rounded(q1 * w0)
        if q1 == 0:
            zero_qty_residual = value_target

    return WacChange(
        qty_before=qty_before,
        qty_after=qty_after,
        wac_before=wac_before,
        wac_after=wac_after,
        value_before=value_before,
        movement_value=movement_value,
        value_target=value_target,
        value_after=value_after,
        rounding_residual=rounding_residual,
        shortfall=shortfall,
        wac_floor_applied=floor_applied,
        zero_qty_residual=zero_qty_residual,
    )


def wac_after_addition(
    *,
    qty_before: Quantity,
    wac_before: Money,
    added_qty: Quantity,
    unit_cost: Money,
) -> WacChange:
    """Return the WAC after adding ``added_qty`` at ``unit_cost``.

    Only the quantity that ends above zero is valued at the new cost, matching
    purchase posting when a negative shortage balance precedes a receipt.  With
    ``unit_cost == wac_before`` the WAC is unchanged even across a shortage.
    """
    if added_qty <= Quantity.zero():
        raise ValueError("added_qty must be positive")
    if unit_cost < Money.zero():
        raise ValueError("unit_cost must not be negative")
    qty_after = qty_before + added_qty
    q0 = qty_before.amount
    q1 = qty_after.amount
    old_positive = max(q0, _ZERO)
    new_positive = max(q1, _ZERO)
    valued_added = new_positive - old_positive
    with localcontext(_CONTEXT):
        value_before_raw = old_positive * wac_before.amount
        added_value_raw = valued_added * unit_cost.amount
        value_target_raw = value_before_raw + added_value_raw

    wac_after = wac_before
    rounding_residual = Money.zero()
    zero_qty_residual = Money.zero()
    if q1 > 0:
        with localcontext(_CONTEXT):
            wac_after = _rounded(value_target_raw / q1)
        with localcontext(_CONTEXT):
            implied_raw = q1 * wac_after.amount
        value_after = _rounded(implied_raw)
        with localcontext(_CONTEXT):
            rounding_residual = _rounded(value_target_raw - implied_raw)
    else:
        value_after = Money.zero()
        if q1 == 0:
            zero_qty_residual = _rounded(value_target_raw)

    return WacChange(
        qty_before=qty_before,
        qty_after=qty_after,
        wac_before=wac_before,
        wac_after=wac_after,
        value_before=_rounded(value_before_raw),
        movement_value=_rounded(added_value_raw),
        value_target=_rounded(value_target_raw),
        value_after=value_after,
        rounding_residual=rounding_residual,
        shortfall=Money.zero(),
        wac_floor_applied=False,
        zero_qty_residual=zero_qty_residual,
    )


def wac_after_decrement(
    *,
    qty_before: Quantity,
    wac_before: Money,
    removed_qty: Quantity,
) -> WacChange:
    """Keep WAC unchanged while removing stock valued at the current WAC."""
    if removed_qty <= Quantity.zero():
        raise ValueError("removed_qty must be positive")
    qty_after = qty_before - removed_qty
    with localcontext(_CONTEXT):
        value_before_raw = qty_before.amount * wac_before.amount
        removed_value_raw = removed_qty.amount * wac_before.amount
        value_after_raw = qty_after.amount * wac_before.amount
    return WacChange(
        qty_before=qty_before,
        qty_after=qty_after,
        wac_before=wac_before,
        wac_after=wac_before,
        value_before=_rounded(value_before_raw),
        movement_value=_rounded(removed_value_raw),
        value_target=_rounded(value_after_raw),
        value_after=_rounded(value_after_raw),
        rounding_residual=Money.zero(),
        shortfall=Money.zero(),
        wac_floor_applied=False,
        zero_qty_residual=Money.zero(),
    )


__all__ = [
    "WacChange",
    "wac_after_addition",
    "wac_after_decrement",
    "wac_after_return",
]
