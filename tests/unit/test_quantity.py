from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from pharmadesk.domain import (
    QTY_MAX_STORAGE,
    QTY_MIN_STORAGE,
    QTY_MINOR_PER_UNIT,
    QTY_SCALE,
    InvalidNumberError,
    InvalidValueTypeError,
    Money,
    NonFiniteValueError,
    PrecisionError,
    Quantity,
    ValueOutOfRangeError,
)

STORAGE_VALUES = st.integers(min_value=QTY_MIN_STORAGE, max_value=QTY_MAX_STORAGE)
SMALL_STORAGE = st.integers(min_value=-(10**15), max_value=10**15)


def test_scale_constants_match_the_architecture() -> None:
    assert QTY_SCALE == 3
    assert QTY_MINOR_PER_UNIT == 1_000


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (Decimal("1.230"), Decimal("1.230")),
        (1, Decimal("1.000")),
        ("1.23", Decimal("1.230")),
        ("1.23000", Decimal("1.230")),
        ("0.0010", Decimal("0.001")),
        ("-0.000", Decimal("0.000")),
    ],
)
def test_constructor_normalizes_to_three_places(value: object, expected: Decimal) -> None:
    assert Quantity(value).amount == expected  # type: ignore[arg-type]


@pytest.mark.parametrize("value", [0.1, 1.0, float("nan"), float("inf"), True, False])
def test_float_and_bool_are_rejected(value: object) -> None:
    with pytest.raises(InvalidValueTypeError):
        Quantity(value)  # type: ignore[arg-type]


@pytest.mark.parametrize("value", [None, object(), [1], {}])
def test_other_types_are_rejected(value: object) -> None:
    with pytest.raises(InvalidValueTypeError):
        Quantity(value)  # type: ignore[arg-type]


@pytest.mark.parametrize("value", [Decimal("NaN"), Decimal("Infinity"), "NaN", "-Infinity"])
def test_non_finite_values_are_rejected(value: object) -> None:
    with pytest.raises(NonFiniteValueError):
        Quantity(value)  # type: ignore[arg-type]


@pytest.mark.parametrize("value", ["1.2345", "0.0001", Decimal("1.2345")])
def test_values_with_more_than_three_places_are_rejected(value: object) -> None:
    with pytest.raises(PrecisionError):
        Quantity(value)  # type: ignore[arg-type]


@pytest.mark.parametrize("value", ["", "abc", "1,000", "1.2.3"])
def test_invalid_strings_are_rejected(value: str) -> None:
    with pytest.raises(InvalidNumberError):
        Quantity(value)


def test_large_adjusted_values_are_rejected_before_quantization() -> None:
    with pytest.raises(ValueOutOfRangeError):
        Quantity("1E+1000000")
    with pytest.raises(PrecisionError):
        Quantity("1E-1000000")


def test_zero_is_normalized_to_positive_zero() -> None:
    assert not Quantity("-0.000").amount.is_signed()
    assert Quantity("-0.000").is_zero()


def test_storage_conversion_is_exact() -> None:
    assert Quantity("1.234").to_storage() == 1_234
    assert Quantity("-0.001").to_storage() == -1
    assert Quantity.from_storage(1_234) == Quantity("1.234")
    assert Quantity.from_storage(-1) == Quantity("-0.001")
    assert Quantity.zero().to_storage() == 0


def test_storage_boundaries_are_inclusive() -> None:
    maximum = Quantity.from_storage(QTY_MAX_STORAGE)
    minimum = Quantity.from_storage(QTY_MIN_STORAGE)
    assert maximum.to_storage() == QTY_MAX_STORAGE
    assert minimum.to_storage() == QTY_MIN_STORAGE
    assert maximum == Quantity("9223372036854775.807")
    assert minimum == Quantity("-9223372036854775.808")


@pytest.mark.parametrize("units", [QTY_MAX_STORAGE + 1, QTY_MIN_STORAGE - 1])
def test_storage_out_of_range_is_rejected(units: int) -> None:
    with pytest.raises(ValueOutOfRangeError):
        Quantity.from_storage(units)


def test_storage_type_is_checked() -> None:
    with pytest.raises(InvalidValueTypeError):
        Quantity.from_storage(1.0)  # type: ignore[arg-type]
    with pytest.raises(InvalidValueTypeError):
        Quantity.from_storage(True)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "value",
    ["9223372036854775.808", "-9223372036854775.809", "1E+16"],
)
def test_value_beyond_storage_is_rejected(value: str) -> None:
    with pytest.raises(ValueOutOfRangeError):
        Quantity(value)


def test_addition_and_subtraction_are_exact() -> None:
    assert Quantity("0.1") + Quantity("0.2") == Quantity("0.3")
    assert Quantity("1.000") - Quantity("0.999") == Quantity("0.001")
    assert Quantity("0.001") - Quantity("0.001") == Quantity.zero()


def test_arithmetic_overflow_is_rejected() -> None:
    with pytest.raises(ValueOutOfRangeError):
        Quantity.from_storage(QTY_MAX_STORAGE) + Quantity("0.001")
    with pytest.raises(ValueOutOfRangeError):
        Quantity.from_storage(QTY_MIN_STORAGE) - Quantity("0.001")


def test_negation_and_absolute_value() -> None:
    assert -Quantity("1.230") == Quantity("-1.230")
    assert abs(Quantity("-1.230")) == Quantity("1.230")
    with pytest.raises(ValueOutOfRangeError):
        -Quantity.from_storage(QTY_MIN_STORAGE)


def test_sum_collects_quantity_values() -> None:
    assert Quantity.sum([]) == Quantity.zero()
    assert Quantity.sum([Quantity("0.1"), Quantity("0.2")]) == Quantity("0.3")


def test_sum_rejects_mixed_value_objects() -> None:
    with pytest.raises(InvalidValueTypeError):
        Quantity.sum([Quantity("1"), Money("1")])  # type: ignore[list-item]


def test_arithmetic_rejects_non_quantity_operands() -> None:
    with pytest.raises(InvalidValueTypeError):
        Quantity("1") + 1  # type: ignore[operator]
    with pytest.raises(InvalidValueTypeError):
        Quantity("1") + Money("1")  # type: ignore[operator]


def test_comparison_rejects_non_quantity_operands() -> None:
    with pytest.raises(InvalidValueTypeError):
        _ = Quantity("1") < Money("1")  # type: ignore[operator]


def test_equality_is_type_strict() -> None:
    assert Quantity("1.0") == Quantity("1.000")
    assert Quantity("1.0") != Quantity("1.001")
    assert Quantity("1.0") != Money("1.0")
    assert len({Quantity("1.0"), Quantity("1.000")}) == 1


def test_ordering() -> None:
    assert Quantity("1") < Quantity("2")
    assert Quantity("1") <= Quantity("1")
    assert Quantity("2") > Quantity("1")
    assert Quantity("2") >= Quantity("2")


def test_string_representations_show_the_scale() -> None:
    assert str(Quantity("1.2")) == "1.200"
    assert repr(Quantity("1.2")) == "Quantity('1.200')"


def test_value_object_is_immutable() -> None:
    quantity = Quantity("1")
    with pytest.raises(AttributeError):
        quantity.amount = Decimal("2")  # type: ignore[misc]
    with pytest.raises(AttributeError):
        quantity._amount = Decimal("2")  # type: ignore[attr-defined]


def test_rounding_uses_half_up() -> None:
    assert Quantity.rounded("1.2345", places=3) == Quantity("1.235")
    assert Quantity.rounded("1.2344", places=3) == Quantity("1.234")
    assert Quantity.rounded("-1.2345", places=3) == Quantity("-1.235")
    assert Quantity.rounded("0.0005", places=3) == Quantity("0.001")
    assert Quantity.rounded("-0.0005", places=3) == Quantity("-0.001")
    assert Quantity.rounded("0.0004", places=3) == Quantity.zero()


def test_rounding_to_coarser_places() -> None:
    assert Quantity.rounded("1.005", places=2) == Quantity("1.010")
    assert Quantity.rounded("2.675", places=2) == Quantity("2.680")
    assert Quantity.rounded("-2.675", places=2) == Quantity("-2.680")
    assert Quantity.rounded("1.5", places=0) == Quantity("2.000")
    assert Quantity.rounded("-1.5", places=0) == Quantity("-2.000")


@pytest.mark.parametrize("places", [-1, 4])
def test_rounding_rejects_out_of_scale_places(places: int) -> None:
    with pytest.raises(ValueError):
        Quantity.rounded("1", places=places)


@pytest.mark.parametrize("places", [True, 2.0])
def test_rounding_rejects_non_integer_places(places: object) -> None:
    with pytest.raises(InvalidValueTypeError):
        Quantity.rounded("1", places=places)  # type: ignore[arg-type]


def test_rounding_rejects_float_values() -> None:
    with pytest.raises(InvalidValueTypeError):
        Quantity.rounded(1.0, places=2)  # type: ignore[arg-type]


def test_rounding_rejects_non_finite_values() -> None:
    with pytest.raises(NonFiniteValueError):
        Quantity.rounded("NaN", places=2)


@settings(max_examples=100, deadline=None)
@given(STORAGE_VALUES)
def test_storage_round_trip(units: int) -> None:
    quantity = Quantity.from_storage(units)
    assert quantity.to_storage() == units
    assert quantity.amount == Decimal(units).scaleb(-QTY_SCALE)


@settings(max_examples=100, deadline=None)
@given(SMALL_STORAGE, SMALL_STORAGE)
def test_addition_matches_integer_storage(left: int, right: int) -> None:
    assert Quantity.from_storage(left) + Quantity.from_storage(right) == Quantity.from_storage(
        left + right
    )


@settings(max_examples=100, deadline=None)
@given(st.lists(SMALL_STORAGE, max_size=20))
def test_sum_matches_integer_storage(values: list[int]) -> None:
    total = Quantity.sum(Quantity.from_storage(value) for value in values)
    assert total.to_storage() == sum(values)


@settings(max_examples=100, deadline=None)
@given(
    st.decimals(
        min_value=Decimal("-1000000"),
        max_value=Decimal("1000000"),
        places=5,
    )
)
def test_rounding_matches_decimal_half_up(value: Decimal) -> None:
    expected = value.quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
    assert Quantity.rounded(value, places=3).amount == expected


@settings(max_examples=100, deadline=None)
@given(SMALL_STORAGE)
def test_string_round_trip(units: int) -> None:
    quantity = Quantity.from_storage(units)
    assert Quantity(str(quantity)) == quantity


# ---------------------------------------------------------------------------
# P1-A: sum with intermediate overflow
# ---------------------------------------------------------------------------


def test_sum_accepts_intermediate_overflow_when_final_is_in_range() -> None:
    """[max, max, -max] overflows on the second element if checked pairwise,
    but the final result (max) is within the storage range and must be accepted."""
    max_qty = Quantity.from_storage(QTY_MAX_STORAGE)
    neg_max = Quantity.from_storage(-QTY_MAX_STORAGE)
    result = Quantity.sum([max_qty, max_qty, neg_max])
    assert result == max_qty


def test_sum_rejects_final_result_beyond_range() -> None:
    """Sum whose final total exceeds storage range must be rejected."""
    max_qty = Quantity.from_storage(QTY_MAX_STORAGE)
    with pytest.raises(ValueOutOfRangeError):
        Quantity.sum([max_qty, Quantity("0.001")])


def test_sum_empty_returns_zero() -> None:
    """sum([]) returns zero — documenting the current contract."""
    assert Quantity.sum([]) == Quantity.zero()
    assert Quantity.sum(iter([])) == Quantity.zero()


# ---------------------------------------------------------------------------
# P1-A: rounded — range check after rounding
# ---------------------------------------------------------------------------


def test_rounded_accepts_value_within_range_after_rounding() -> None:
    """9223372036854775.8049 rounded to 2 places = 9223372036854775.80
    which is 9223372036854775800 storage units — within i64 range."""
    result = Quantity.rounded("9223372036854775.8049", places=2)
    assert result == Quantity("9223372036854775.800")


def test_rounded_rejects_value_beyond_range_after_rounding() -> None:
    """9223372036854775.8050 rounded to 2 places = 9223372036854775.81
    which is 9223372036854775810 storage units — exceeds i64 max."""
    with pytest.raises(ValueOutOfRangeError):
        Quantity.rounded("9223372036854775.8050", places=2)


def test_rounded_invalid_places_raises_precision_error() -> None:
    """Invalid places values raise PrecisionError (a DomainError subclass)."""
    with pytest.raises(PrecisionError):
        Quantity.rounded("1", places=-1)
    with pytest.raises(PrecisionError):
        Quantity.rounded("1", places=4)
