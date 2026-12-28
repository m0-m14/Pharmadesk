"""Exact SQLAlchemy mappings for fixed-point domain value objects.

The domain owns validation and storage-range rules. These adapters only map
validated values to SQLite ``INTEGER`` storage units and reconstruct the same
domain type on reads.
"""

from __future__ import annotations

from sqlalchemy.engine.interfaces import Dialect
from sqlalchemy.types import Integer, TypeDecorator

from pharmadesk.domain import InvalidValueTypeError, Money, Quantity


class MoneyType(TypeDecorator[Money]):
    """Persist :class:`Money` as its exact signed 64-bit storage units."""

    impl = Integer
    cache_ok = True

    def process_bind_param(self, value: Money | None, dialect: Dialect) -> int | None:
        if value is None:
            return None
        if type(value) is not Money:
            raise InvalidValueTypeError(
                f"MoneyType accepts only Money or None; got {type(value).__name__}"
            )
        return value.to_storage()

    def process_result_value(self, value: int | None, dialect: Dialect) -> Money | None:
        if value is None:
            return None
        return Money.from_storage(value)


class QuantityType(TypeDecorator[Quantity]):
    """Persist :class:`Quantity` as its exact signed 64-bit storage units."""

    impl = Integer
    cache_ok = True

    def process_bind_param(self, value: Quantity | None, dialect: Dialect) -> int | None:
        if value is None:
            return None
        if type(value) is not Quantity:
            raise InvalidValueTypeError(
                f"QuantityType accepts only Quantity or None; got {type(value).__name__}"
            )
        return value.to_storage()

    def process_result_value(self, value: int | None, dialect: Dialect) -> Quantity | None:
        if value is None:
            return None
        return Quantity.from_storage(value)
