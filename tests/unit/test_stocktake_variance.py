"""Pure stocktake rules: variance, valuation, reasons and count guards."""

from __future__ import annotations

import pytest

from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.domain.stocktake import (
    NOTE_REQUIRED_REASONS,
    REASON_COUNT_ERROR,
    REASON_DAMAGE,
    REASON_LABELS,
    REASON_OTHER,
    check_counted_quantity,
    is_valid_reason,
    reason_label,
    reason_requires_note,
    variance,
    variance_value,
)


def test_variance_is_counted_minus_expected() -> None:
    assert variance(Quantity("90"), Quantity("100")) == Quantity("-10")
    assert variance(Quantity("105"), Quantity("100")) == Quantity("5")
    assert variance(Quantity("7"), Quantity("7")).is_zero()


def test_variance_value_uses_batch_cost_without_revaluing_stock() -> None:
    loss = variance_value(Quantity("-2.5"), Money("10.00"))
    gain = variance_value(Quantity("2.5"), Money("10.00"))
    assert loss == Money("-25")
    assert gain == Money("25")
    # Four decimal places are the storage precision; no rounding to display scale.
    assert variance_value(Quantity("0.333"), Money("1.0050")) == Money("0.3347")


def test_all_owner_reasons_are_catalogued() -> None:
    assert set(REASON_LABELS) == {
        "count_error",
        "damage",
        "expiry",
        "loss_theft",
        "receipt_error",
        "prior_entry_error",
        "other",
    }
    assert is_valid_reason(REASON_DAMAGE)
    assert not is_valid_reason("unknown_reason")


def test_note_is_required_only_for_other() -> None:
    assert {REASON_OTHER} == NOTE_REQUIRED_REASONS
    assert reason_requires_note(REASON_OTHER)
    assert not reason_requires_note(REASON_COUNT_ERROR)


def test_reason_label_falls_back_to_code() -> None:
    assert reason_label(REASON_COUNT_ERROR) == "خطأ عد"
    assert reason_label("not-listed") == "not-listed"


def test_negative_counted_quantity_is_rejected() -> None:
    check_counted_quantity(Quantity("0"))
    check_counted_quantity(Quantity("12.5"))
    with pytest.raises(ValueError):
        check_counted_quantity(Quantity("-0.001"))
