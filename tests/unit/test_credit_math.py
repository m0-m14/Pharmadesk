"""Unit tests for exact supplier-credit rules."""

from __future__ import annotations

import pytest

from pharmadesk.domain.credit import (
    consume_credit_fifo,
    overpayment_credit,
    return_excess_credit,
)
from pharmadesk.domain.money import Money


def test_overpayment_credit_is_derived_with_exact_money() -> None:
    assert overpayment_credit(Money("150.00"), Money("100.00")) == Money("50.00")
    assert overpayment_credit(Money("100.00"), Money("100.00")) == Money.zero()
    assert overpayment_credit(Money("90.00"), Money("100.00")) == Money.zero()
    assert overpayment_credit(Money("1.1111"), Money("0.0001")) == Money("1.1110")
    assert isinstance(overpayment_credit(Money("150.00"), Money("100.00")), Money)


def test_return_excess_credit_only_counts_amount_beyond_due() -> None:
    assert return_excess_credit(Money("100.00"), Money("40.00")) == Money("60.00")
    assert return_excess_credit(Money("40.00"), Money("40.00")) == Money.zero()
    assert return_excess_credit(Money("30.00"), Money("40.00")) == Money.zero()
    assert return_excess_credit(Money("40.0001"), Money("40.00")) == Money("0.0001")


def test_consume_credit_fifo_spans_entries_and_reports_remainder() -> None:
    takes, remainder = consume_credit_fifo(
        [Money("10.00"), Money("20.00"), Money("5.00")], Money("27.00")
    )
    assert takes == (Money("10.00"), Money("17.00"), Money.zero())
    assert remainder == Money.zero()

    takes, remainder = consume_credit_fifo(
        [Money("10.00"), Money("20.00"), Money("5.00")], Money("40.00")
    )
    assert takes == (Money("10.00"), Money("20.00"), Money("5.00"))
    assert remainder == Money("5.00")

    with pytest.raises(ValueError, match="negative"):
        consume_credit_fifo([Money("10.00")], Money("-1.00"))
