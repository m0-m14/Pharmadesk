"""Shared immutable fixed-point decimal value object.

``Money`` and ``Quantity`` use the same exactness rules with different scales.
This module has no knowledge of SQLAlchemy, SQLite, or the UI.
"""

from __future__ import annotations

from collections.abc import Iterable
from decimal import ROUND_HALF_UP, Context, Decimal, InvalidOperation, localcontext
from typing import ClassVar, Self

from pharmadesk.domain.errors import (
    InvalidNumberError,
    InvalidValueTypeError,
    NonFiniteValueError,
    PrecisionError,
    ValueOutOfRangeError,
)

_CONTEXT_PRECISION = 50


def _context() -> Context:
    return Context(prec=_CONTEXT_PRECISION, rounding=ROUND_HALF_UP)


def _coerce_decimal(value: object, *, label: str) -> Decimal:
    if isinstance(value, bool):
        raise InvalidValueTypeError(f"{label} does not accept bool values")
    if isinstance(value, float):
        raise InvalidValueTypeError(f"{label} does not accept float; use Decimal, int or str")
    if isinstance(value, Decimal):
        number = value
    elif isinstance(value, int):
        number = Decimal(value)
    elif isinstance(value, str):
        try:
            number = Decimal(value)
        except (InvalidOperation, ValueError) as exc:
            raise InvalidNumberError(f"{label} is not a valid decimal: {value!r}") from exc
    else:
        raise InvalidValueTypeError(
            f"{label} requires Decimal, int or str; got {type(value).__name__}"
        )
    if not number.is_finite():
        raise NonFiniteValueError(f"{label} must be finite")
    return number


class ScaledDecimal:
    """Base for exact decimal values with a fixed number of fractional places."""

    __slots__ = ("_amount",)

    _places: ClassVar[int]
    _min_storage: ClassVar[int]
    _max_storage: ClassVar[int]
    _max_adjusted: ClassVar[int]

    _amount: Decimal

    def __init__(self, value: Decimal | int | str) -> None:
        number = _coerce_decimal(value, label=type(self).__name__)
        object.__setattr__(self, "_amount", type(self)._quantize_exact(number))

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError(f"{type(self).__name__} is immutable")

    def __delattr__(self, name: str) -> None:
        raise AttributeError(f"{type(self).__name__} is immutable")

    @classmethod
    def _quantum(cls) -> Decimal:
        return Decimal(1).scaleb(-cls._places)

    @classmethod
    def _quantize_exact(cls, number: Decimal) -> Decimal:
        if number.is_zero():
            return Decimal(0).quantize(cls._quantum(), context=_context())
        if number.adjusted() > cls._max_adjusted:
            raise ValueOutOfRangeError(
                f"{cls.__name__} value is outside the supported storage range"
            )
        if number.adjusted() < -cls._places:
            raise PrecisionError(f"{cls.__name__} allows at most {cls._places} decimal places")
        try:
            quantized = number.quantize(cls._quantum(), context=_context())
        except InvalidOperation as exc:
            raise ValueOutOfRangeError(
                f"{cls.__name__} value is outside the supported storage range"
            ) from exc
        if quantized != number:
            raise PrecisionError(f"{cls.__name__} allows at most {cls._places} decimal places")
        cls._check_storage(quantized)
        return quantized

    @classmethod
    def _check_storage(cls, quantized: Decimal) -> None:
        with localcontext(_context()):
            units = int(quantized.scaleb(cls._places))
        if not cls._min_storage <= units <= cls._max_storage:
            raise ValueOutOfRangeError(
                f"{cls.__name__} value is outside the supported storage range"
            )

    @property
    def amount(self) -> Decimal:
        """Exact decimal value, always carrying the configured scale."""
        return self._amount

    @classmethod
    def zero(cls) -> Self:
        return cls(Decimal(0))

    @classmethod
    def from_storage(cls, units: int) -> Self:
        if type(units) is not int:
            raise InvalidValueTypeError(
                f"{cls.__name__}.from_storage requires an int; got {type(units).__name__}"
            )
        if not cls._min_storage <= units <= cls._max_storage:
            raise ValueOutOfRangeError(
                f"{cls.__name__} storage value is outside the supported range"
            )
        with localcontext(_context()):
            amount = Decimal(units).scaleb(-cls._places)
        return cls(amount)

    def to_storage(self) -> int:
        with localcontext(_context()):
            return int(self._amount.scaleb(self._places))

    @classmethod
    def rounded(cls, value: Decimal | int | str, *, places: int) -> Self:
        """Round explicitly at a caller-selected boundary using ROUND_HALF_UP."""
        if type(places) is not int:
            raise InvalidValueTypeError(f"places must be an int; got {type(places).__name__}")
        if not 0 <= places <= cls._places:
            raise PrecisionError(f"places must be between 0 and {cls._places}")
        number = _coerce_decimal(value, label=cls.__name__)
        if number.is_zero():
            return cls.zero()
        if number.adjusted() > cls._max_adjusted:
            raise ValueOutOfRangeError(
                f"{cls.__name__} value is outside the supported storage range"
            )
        quantum = Decimal(1).scaleb(-places)
        try:
            rounded_number = number.quantize(quantum, context=_context())
        except InvalidOperation as exc:
            raise ValueOutOfRangeError(
                f"{cls.__name__} value is outside the supported storage range"
            ) from exc
        return cls(rounded_number)

    @classmethod
    def sum(cls, values: Iterable[Self]) -> Self:
        """Sum an iterable of same-type values using exact integer arithmetic.

        Storage units are accumulated as Python ``int`` (unbounded) so that an
        intermediate overflow does not reject a final result that fits in the
        storage range.  ``sum([])`` returns ``cls.zero()``.
        """
        total_units: int = 0
        for value in values:
            if type(value) is not cls:
                raise InvalidValueTypeError(
                    f"{cls.__name__}.sum accepts only {cls.__name__} values"
                )
            total_units += value.to_storage()
        return cls.from_storage(total_units)

    def is_zero(self) -> bool:
        return self._amount.is_zero()

    def _same_type(self, other: object) -> ScaledDecimal:
        if not isinstance(other, ScaledDecimal) or type(other) is not type(self):
            raise InvalidValueTypeError(
                f"cannot combine {type(self).__name__} with {type(other).__name__}"
            )
        return other

    def __add__(self, other: object) -> Self:
        operand = self._same_type(other)
        with localcontext(_context()):
            result = self._amount + operand._amount
        return type(self)(result)

    def __sub__(self, other: object) -> Self:
        operand = self._same_type(other)
        with localcontext(_context()):
            result = self._amount - operand._amount
        return type(self)(result)

    def __neg__(self) -> Self:
        return type(self)(-self._amount)

    def __abs__(self) -> Self:
        return type(self)(abs(self._amount))

    def _compare(self, other: object) -> int:
        operand = self._same_type(other)
        return (self._amount > operand._amount) - (self._amount < operand._amount)

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, ScaledDecimal) or type(other) is not type(self):
            return False
        return self._amount == other._amount

    def __lt__(self, other: object) -> bool:
        return self._compare(other) < 0

    def __le__(self, other: object) -> bool:
        return self._compare(other) <= 0

    def __gt__(self, other: object) -> bool:
        return self._compare(other) > 0

    def __ge__(self, other: object) -> bool:
        return self._compare(other) >= 0

    def __hash__(self) -> int:
        return hash((type(self), self._amount))

    def __str__(self) -> str:
        return f"{self._amount:f}"

    def __repr__(self) -> str:
        return f"{type(self).__name__}('{self._amount:f}')"
