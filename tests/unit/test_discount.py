"""Unit tests for exact supplier discount basis-point helpers."""

from __future__ import annotations

from decimal import Decimal

import pytest

from pharmadesk.domain.discount import (
    discount_bp_from_percent,
    discount_bp_from_text,
    discount_bp_from_values,
    discount_bp_text,
)


def test_discount_bp_from_values_computes_effective_percentage() -> None:
    assert discount_bp_from_values(Decimal("100"), Decimal("78")) == 2200
    assert discount_bp_from_values(Decimal("100"), Decimal("87.5")) == 1250
    assert discount_bp_from_values(Decimal("0"), Decimal("0")) == 0
    assert discount_bp_from_values(Decimal("100"), Decimal("100")) == 0
    # Clamped to the valid 0..100% range.
    assert discount_bp_from_values(Decimal("100"), Decimal("120")) == 0
    assert discount_bp_from_values(Decimal("100"), Decimal("-5")) == 10000


def test_discount_bp_from_percent_and_text() -> None:
    assert discount_bp_from_percent(22) == 2200
    assert discount_bp_from_percent("12.5") == 1250
    assert discount_bp_from_percent(100) == 10000
    assert discount_bp_from_text("22") == 2200
    assert discount_bp_from_text(" 12.5% ") == 1250
    assert discount_bp_from_text("٢٢٪") == 2200
    assert discount_bp_from_text("\u0660") == 0
    with pytest.raises(ValueError):
        discount_bp_from_text("")
    with pytest.raises(ValueError):
        discount_bp_from_text("101")
    with pytest.raises(ValueError):
        discount_bp_from_percent("-1")
    with pytest.raises(ValueError):
        discount_bp_from_percent("nan")


def test_discount_bp_text_formats_compactly() -> None:
    assert discount_bp_text(2200) == "22%"
    assert discount_bp_text(1250) == "12.5%"
    assert discount_bp_text(0) == "0%"
    assert discount_bp_text(10000) == "100%"
    assert discount_bp_text(1) == "0.01%"
