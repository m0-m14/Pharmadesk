"""Exact supplier-credit rules shared by the service and its tests.

Credit origins are derived from fixed-decimal differences, never from floats:
an overpayment is the part of a supplier payment that was not allocated to an
invoice, and a return excess is the part of a purchase return that exceeded the
invoice's remaining due before that return.  Consumption is always oldest-first
(FIFO), leaving any unfulfilled remainder explicit so callers reject it rather
than silently overdrawing the credit pool.
"""

from __future__ import annotations

from collections.abc import Sequence

from pharmadesk.domain.money import Money


def overpayment_credit(payment_amount: Money, allocated_total: Money) -> Money:
    """Return the unallocated part of a supplier payment."""
    excess = payment_amount - allocated_total
    return excess if excess > Money.zero() else Money.zero()


def return_excess_credit(return_total: Money, due_before_return: Money) -> Money:
    """Return the part of a return that exceeded the invoice due before it."""
    excess = return_total - due_before_return
    return excess if excess > Money.zero() else Money.zero()


def consume_credit_fifo(
    available: Sequence[Money], amount: Money
) -> tuple[tuple[Money, ...], Money]:
    """Consume ``amount`` from ``available`` balances oldest-first.

    Returns one taken value per input balance (aligned by position) and the
    unfulfilled remainder.  A non-zero remainder means the caller must reject
    the operation before persisting anything.
    """
    if amount < Money.zero():
        raise ValueError("credit consumption amount cannot be negative")
    remaining = amount
    taken: list[Money] = []
    for balance in available:
        if remaining <= Money.zero():
            taken.append(Money.zero())
            continue
        usable = balance if balance > Money.zero() else Money.zero()
        part = usable if usable <= remaining else remaining
        taken.append(part)
        remaining = remaining - part
    return tuple(taken), remaining
