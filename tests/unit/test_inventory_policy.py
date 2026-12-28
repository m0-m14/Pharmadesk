"""Pure FEFO / expiry policy: expired stock is a hard sale block."""

from __future__ import annotations

from datetime import date

from pharmadesk.domain.barcode import parse_barcode
from pharmadesk.domain.inventory import (
    BatchCandidate,
    allocate_fefo,
    is_expired,
    is_near_expiry,
)
from pharmadesk.domain.quantity import Quantity

TODAY = date(2026, 11, 2)
GTIN = "06223567890127"


def _batch(
    batch_id: int,
    expiry: date | None,
    quantity: str,
    *,
    status: str = "active",
    received_at: str = "2026-01-01",
) -> BatchCandidate:
    return BatchCandidate(
        batch_id=batch_id,
        expiry_date=expiry,
        received_at=received_at,
        quantity=Quantity(quantity),
        status=status,
    )


def test_expired_helper_is_sellable_through_end_of_expiry_date() -> None:
    assert is_expired(date(2026, 11, 1), TODAY) is True
    assert is_expired(TODAY, TODAY) is False
    assert is_expired(None, TODAY) is False


def test_near_expiry_ignores_expired_and_missing_dates() -> None:
    assert is_near_expiry(date(2026, 12, 1), TODAY, days=90) is True
    assert is_near_expiry(date(2027, 6, 1), TODAY, days=90) is False
    assert is_near_expiry(date(2026, 10, 1), TODAY, days=90) is False
    assert is_near_expiry(None, TODAY, days=90) is False


def test_fefo_never_allocates_an_expired_batch() -> None:
    result = allocate_fefo(
        [
            _batch(1, date(2020, 1, 1), "5"),
            _batch(2, date(2027, 1, 1), "5"),
        ],
        Quantity("3"),
        TODAY,
    )
    assert [(allocation.batch_id, allocation.quantity) for allocation in result.allocations] == [
        (2, Quantity("3"))
    ]
    assert result.is_complete is True


def test_fefo_returns_shortfall_instead_of_falling_back_to_expired_stock() -> None:
    result = allocate_fefo(
        [
            _batch(1, date(2020, 1, 1), "5"),
            _batch(2, date(2027, 1, 1), "2"),
        ],
        Quantity("3"),
        TODAY,
    )
    assert [(allocation.batch_id, allocation.quantity) for allocation in result.allocations] == [
        (2, Quantity("2"))
    ]
    assert result.allocated == Quantity("2")
    assert result.shortfall == Quantity("1")
    assert result.is_complete is False


def test_fefo_ignores_quarantined_and_empty_batches() -> None:
    result = allocate_fefo(
        [
            _batch(1, date(2020, 1, 1), "10", status="quarantined"),
            _batch(2, None, "0"),
            _batch(3, date(2027, 1, 1), "1"),
        ],
        Quantity("5"),
        TODAY,
    )
    assert [(allocation.batch_id, allocation.quantity) for allocation in result.allocations] == [
        (3, Quantity("1"))
    ]
    assert result.shortfall == Quantity("4")
    assert result.is_complete is False


def test_month_only_gs1_expiry_means_last_day_then_hard_block() -> None:
    barcode = parse_barcode(f"(01){GTIN}(17)280200")
    assert barcode.expiry_date == date(2028, 2, 29)

    last_day = allocate_fefo(
        [_batch(1, barcode.expiry_date, "5")], Quantity("1"), date(2028, 2, 29)
    )
    assert last_day.is_complete is True

    next_day = allocate_fefo([_batch(1, barcode.expiry_date, "5")], Quantity("1"), date(2028, 3, 1))
    assert next_day.allocations == ()
    assert next_day.shortfall == Quantity("1")
