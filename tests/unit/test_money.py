from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from pharmadesk.domain import (
    MONEY_DISPLAY_SCALE,
    MONEY_MAX_STORAGE,
    MONEY_MIN_STORAGE,
    MONEY_MINOR_PER_UNIT,
    MONEY_SCALE,
    InvalidNumberError,
    InvalidValueTypeError,
    Money,
    NonFiniteValueError,
    PrecisionError,
    Quantity,
    ValueOutOfRangeError,
)

STORAGE_VALUES = st.integers(min_value=MONEY_MIN_STORAGE, max_value=MONEY_MAX_STORAGE)
SMALL_STORAGE = st.integers(min_value=-(10**15), max_value=10**15)


def test_scale_constants_match_the_architecture() -> None:
    assert MONEY_SCALE == 4
    assert MONEY_MINOR_PER_UNIT == 10_000
    assert MONEY_DISPLAY_SCALE == 2


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (Decimal("1.2300"), Decimal("1.2300")),
        (1, Decimal("1.0000")),
        ("1.23", Decimal("1.2300")),
        ("1.23000", Decimal("1.2300")),
        ("0.00010", Decimal("0.0001")),
        ("-0.0000", Decimal("0.0000")),
    ],
)
def test_constructor_normalizes_to_four_places(value: object, expected: Decimal) -> None:
    assert Money(value).amount == expected  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "value",
    [0.1, 1.0, float("nan"), float("inf"), float("-inf"), True, False],
)
def test_float_and_bool_are_rejected(value: object) -> None:
    with pytest.raises(InvalidValueTypeError):
        Money(value)  # type: ignore[arg-type]


@pytest.mark.parametrize("value", [None, object(), [1], {}])
def test_other_types_are_rejected(value: object) -> None:
    with pytest.raises(InvalidValueTypeError):
        Money(value)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "value",
    [
        Decimal("NaN"),
        Decimal("sNaN"),
        Decimal("Infinity"),
        Decimal("-Infinity"),
        "NaN",
        "sNaN",
        "Infinity",
        "-Infinity",
    ],
)
def test_non_finite_values_are_rejected(value: object) -> None:
    with pytest.raises(NonFiniteValueError):
        Money(value)  # type: ignore[arg-type]


@pytest.mark.parametrize("value", ["", "abc", "1,000", "1.2.3", "--1"])
def test_invalid_strings_are_rejected(value: str) -> None:
    with pytest.raises(InvalidNumberError):
        Money(value)


@pytest.mark.parametrize(
    "value",
    ["1.23456", "0.00001", "1.00001", Decimal("1.23456"), Decimal("0.00001")],
)
def test_values_with_more_than_four_places_are_rejected(value: object) -> None:
    with pytest.raises(PrecisionError):
        Money(value)  # type: ignore[arg-type]


def test_zero_is_normalized_to_positive_zero() -> None:
    assert not Money("-0.0000").amount.is_signed()
    assert Money("-0.0000").is_zero()


def test_large_adjusted_values_are_rejected_before_quantization() -> None:
    with pytest.raises(ValueOutOfRangeError):
        Money("1E+1000000")
    with pytest.raises(PrecisionError):
        Money("1E-1000000")


def test_storage_conversion_is_exact() -> None:
    assert Money("1.2345").to_storage() == 12_345
    assert Money("-0.0001").to_storage() == -1
    assert Money.from_storage(12_345) == Money("1.2345")
    assert Money.from_storage(-1) == Money("-0.0001")
    assert Money.zero().to_storage() == 0


def test_storage_boundaries_are_inclusive() -> None:
    maximum = Money.from_storage(MONEY_MAX_STORAGE)
    minimum = Money.from_storage(MONEY_MIN_STORAGE)
    assert maximum.to_storage() == MONEY_MAX_STORAGE
    assert minimum.to_storage() == MONEY_MIN_STORAGE
    assert maximum == Money("922337203685477.5807")
    assert minimum == Money("-922337203685477.5808")


@pytest.mark.parametrize("units", [MONEY_MAX_STORAGE + 1, MONEY_MIN_STORAGE - 1])
def test_storage_out_of_range_is_rejected(units: int) -> None:
    with pytest.raises(ValueOutOfRangeError):
        Money.from_storage(units)


def test_storage_type_is_checked() -> None:
    with pytest.raises(InvalidValueTypeError):
        Money.from_storage(1.0)  # type: ignore[arg-type]
    with pytest.raises(InvalidValueTypeError):
        Money.from_storage(True)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "value",
    ["922337203685477.5808", "-922337203685477.5809", "1E+15"],
)
def test_value_beyond_storage_is_rejected(value: str) -> None:
    with pytest.raises(ValueOutOfRangeError):
        Money(value)


def test_addition_and_subtraction_are_exact() -> None:
    assert Money("0.1") + Money("0.2") == Money("0.3")
    assert Money("1.0000") - Money("0.9999") == Money("0.0001")
    assert Money("0.0001") - Money("0.0001") == Money.zero()
    assert Money("1") + Money("2") == Money("3")


def test_arithmetic_overflow_is_rejected() -> None:
    with pytest.raises(ValueOutOfRangeError):
        Money.from_storage(MONEY_MAX_STORAGE) + Money("0.0001")
    with pytest.raises(ValueOutOfRangeError):
        Money.from_storage(MONEY_MIN_STORAGE) - Money("0.0001")


def test_negation_and_absolute_value() -> None:
    assert -Money("1.2300") == Money("-1.2300")
    assert abs(Money("-1.2300")) == Money("1.2300")
    with pytest.raises(ValueOutOfRangeError):
        -Money.from_storage(MONEY_MIN_STORAGE)


def test_sum_collects_money_values() -> None:
    assert Money.sum([]) == Money.zero()
    assert Money.sum([Money("0.1"), Money("0.2")]) == Money("0.3")
    assert Money.sum(iter([Money("1.0001"), Money("2.0002")])) == Money("3.0003")


def test_sum_rejects_mixed_value_objects() -> None:
    with pytest.raises(InvalidValueTypeError):
        Money.sum([Money("1"), Quantity("1")])  # type: ignore[list-item]


def test_arithmetic_rejects_non_money_operands() -> None:
    with pytest.raises(InvalidValueTypeError):
        Money("1") + 1  # type: ignore[operator]
    with pytest.raises(InvalidValueTypeError):
        Money("1") - 1.0  # type: ignore[operator]
    with pytest.raises(InvalidValueTypeError):
        Money("1") + Quantity("1")  # type: ignore[operator]


def test_comparison_rejects_non_money_operands() -> None:
    with pytest.raises(InvalidValueTypeError):
        _ = Money("1") < 1  # type: ignore[operator]
    with pytest.raises(InvalidValueTypeError):
        _ = Money("1") < Quantity("1")  # type: ignore[operator]


def test_equality_is_type_strict() -> None:
    assert Money("1.0") == Money("1.0000")
    assert Money("1.0") != Money("1.0001")
    assert Money("1.0") != Quantity("1.0")
    assert Money("1.0") != Decimal("1.0")
    assert Money("1.0") != 1
    assert len({Money("1.0"), Money("1.0000")}) == 1


def test_ordering() -> None:
    assert Money("1") < Money("2")
    assert Money("1") <= Money("1")
    assert Money("2") > Money("1")
    assert Money("2") >= Money("2")


def test_string_representations_show_the_scale() -> None:
    assert str(Money("1.2")) == "1.2000"
    assert repr(Money("1.2")) == "Money('1.2000')"


def test_value_object_is_immutable() -> None:
    money = Money("1")
    with pytest.raises(AttributeError):
        money.amount = Decimal("2")  # type: ignore[misc]
    with pytest.raises(AttributeError):
        money._amount = Decimal("2")  # type: ignore[attr-defined]


def test_rounding_uses_half_up() -> None:
    assert Money.rounded("1.23445", places=4) == Money("1.2345")
    assert Money.rounded("1.23444", places=4) == Money("1.2344")
    assert Money.rounded("-1.23445", places=4) == Money("-1.2345")
    assert Money.rounded("0.00005", places=4) == Money("0.0001")
    assert Money.rounded("-0.00005", places=4) == Money("-0.0001")
    assert Money.rounded("0.00004", places=4) == Money.zero()


def test_rounding_to_display_places() -> None:
    assert Money.rounded("1.005", places=2) == Money("1.0100")
    assert Money.rounded("2.675", places=2) == Money("2.6800")
    assert Money.rounded("-2.675", places=2) == Money("-2.6800")
    assert Money.rounded("1.2349", places=0) == Money("1.0000")
    assert Money.rounded("1.5000", places=0) == Money("2.0000")
    assert Money.rounded("-1.5000", places=0) == Money("-2.0000")


@pytest.mark.parametrize("places", [-1, 5])
def test_rounding_rejects_out_of_scale_places(places: int) -> None:
    with pytest.raises(ValueError):
        Money.rounded("1", places=places)


@pytest.mark.parametrize("places", [True, 2.0])
def test_rounding_rejects_non_integer_places(places: object) -> None:
    with pytest.raises(InvalidValueTypeError):
        Money.rounded("1", places=places)  # type: ignore[arg-type]


def test_rounding_rejects_float_values() -> None:
    with pytest.raises(InvalidValueTypeError):
        Money.rounded(1.0, places=2)  # type: ignore[arg-type]


def test_rounding_rejects_non_finite_values() -> None:
    with pytest.raises(NonFiniteValueError):
        Money.rounded("NaN", places=2)


@settings(max_examples=100, deadline=None)
@given(STORAGE_VALUES)
def test_storage_round_trip(units: int) -> None:
    money = Money.from_storage(units)
    assert money.to_storage() == units
    assert money.amount == Decimal(units).scaleb(-MONEY_SCALE)


@settings(max_examples=100, deadline=None)
@given(SMALL_STORAGE, SMALL_STORAGE)
def test_addition_matches_integer_storage(left: int, right: int) -> None:
    assert Money.from_storage(left) + Money.from_storage(right) == Money.from_storage(left + right)


@settings(max_examples=100, deadline=None)
@given(st.lists(SMALL_STORAGE, max_size=20))
def test_sum_matches_integer_storage(values: list[int]) -> None:
    total = Money.sum(Money.from_storage(value) for value in values)
    assert total.to_storage() == sum(values)


@settings(max_examples=100, deadline=None)
@given(
    st.decimals(
        min_value=Decimal("-1000000"),
        max_value=Decimal("1000000"),
        places=6,
    )
)
def test_rounding_matches_decimal_half_up(value: Decimal) -> None:
    expected = value.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
    assert Money.rounded(value, places=4).amount == expected


@settings(max_examples=100, deadline=None)
@given(SMALL_STORAGE)
def test_string_round_trip(units: int) -> None:
    money = Money.from_storage(units)
    assert Money(str(money)) == money


# ---------------------------------------------------------------------------
# P1-A: sum with intermediate overflow
# ---------------------------------------------------------------------------


def test_sum_accepts_intermediate_overflow_when_final_is_in_range() -> None:
    """[max, max, -max] overflows on the second element if checked pairwise,
    but the final result (max) is within the storage range and must be accepted."""
    max_money = Money.from_storage(MONEY_MAX_STORAGE)
    neg_max = Money.from_storage(-MONEY_MAX_STORAGE)
    result = Money.sum([max_money, max_money, neg_max])
    assert result == max_money


def test_sum_rejects_final_result_beyond_range() -> None:
    """Sum whose final total exceeds storage range must be rejected."""
    max_money = Money.from_storage(MONEY_MAX_STORAGE)
    with pytest.raises(ValueOutOfRangeError):
        Money.sum([max_money, Money("0.0001")])


def test_sum_empty_returns_zero() -> None:
    """sum([]) returns zero — documenting the current contract."""
    assert Money.sum([]) == Money.zero()
    assert Money.sum(iter([])) == Money.zero()


# ---------------------------------------------------------------------------
# P1-A: rounded — range check after rounding
# ---------------------------------------------------------------------------


def test_rounded_accepts_value_within_range_after_rounding() -> None:
    """922337203685477.5849 rounded to 2 places = 922337203685477.58
    which is 9223372036854775800 storage units — within i64 range."""
    result = Money.rounded("922337203685477.5849", places=2)
    assert result == Money("922337203685477.5800")


def test_rounded_rejects_value_beyond_range_after_rounding() -> None:
    """922337203685477.5850 rounded to 2 places = 922337203685477.59
    which is 9223372036854775900 storage units — exceeds i64 max."""
    with pytest.raises(ValueOutOfRangeError):
        Money.rounded("922337203685477.5850", places=2)


def test_rounded_invalid_places_raises_precision_error() -> None:
    """Invalid places values raise PrecisionError (a DomainError subclass)."""
    with pytest.raises(PrecisionError):
        Money.rounded("1", places=-1)
    with pytest.raises(PrecisionError):
        Money.rounded("1", places=5)
