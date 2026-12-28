"""Helpers for aggregate SQL over fixed-point integer columns."""

from __future__ import annotations

from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity


def storage_int(value: object) -> int:
    """Return storage units from a SUM result, whichever adapter SQLAlchemy used."""
    if isinstance(value, Money):
        return value.to_storage()
    if isinstance(value, Quantity):
        return value.to_storage()
    if value is None:
        return 0
    if isinstance(value, (int, float, str, bytes, bytearray)):
        return int(value)
    return int(str(value))


def money_from_sum(value: object) -> Money:
    return Money.from_storage(storage_int(value))


def quantity_from_sum(value: object) -> Quantity:
    return Quantity.from_storage(storage_int(value))
