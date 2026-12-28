"""The persistence helpers resolve time only from the scoped or injected clock."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta, timezone

from pharmadesk.domain.clock import FixedClock, SystemClock, local_now
from pharmadesk.infrastructure.persistence.session import (
    clock_scope,
    current_clock,
    local_today_iso,
    utc_now_iso,
)

BUSINESS_DAY = date(2031, 3, 5)
INSTANT = datetime(2031, 3, 4, 22, 30, tzinfo=UTC)
CLOCK = FixedClock(current=BUSINESS_DAY, current_instant=INSTANT, offset_minutes=120)


def test_utc_now_iso_uses_the_explicit_clock() -> None:
    assert utc_now_iso(CLOCK) == "2031-03-04T22:30:00.000Z"
    assert local_today_iso(CLOCK) == "2031-03-05"


def test_utc_now_iso_uses_the_scoped_clock() -> None:
    with clock_scope(CLOCK):
        assert utc_now_iso() == "2031-03-04T22:30:00.000Z"
        assert local_today_iso() == "2031-03-05"


def test_clock_scope_is_released_after_the_unit_of_work() -> None:
    with clock_scope(CLOCK):
        assert current_clock() is CLOCK
    assert isinstance(current_clock(), SystemClock)


def test_naive_instant_is_treated_as_utc() -> None:
    naive = FixedClock(current=BUSINESS_DAY, current_instant=datetime(2031, 3, 4, 22, 30))
    assert utc_now_iso(naive) == "2031-03-04T22:30:00.000Z"


def test_local_now_renders_the_clock_offset() -> None:
    assert local_now(CLOCK) == datetime(2031, 3, 5, 0, 30, tzinfo=timezone(timedelta(minutes=120)))
    assert local_now(CLOCK).strftime("%Y-%m-%d %H:%M") == "2031-03-05 00:30"
