"""Injectable time source for expiry and business-date decisions.

Production code runs on :class:`SystemClock`.  Tests use :class:`FixedClock` so
that "today" can be moved forward without touching the operating-system clock,
waiting for midnight, or restarting the process.  Expiry must always be derived
from this clock; no scheduled job is allowed to flip a stored status.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, timezone
from typing import Protocol


class Clock(Protocol):
    """The minimal time surface the application needs."""

    def today(self) -> date:
        """Return the current local calendar day used for business decisions."""
        ...

    def now(self) -> datetime:
        """Return the current UTC instant used for audit timestamps."""
        ...

    def utc_offset_minutes(self) -> int:
        """Return the current local UTC offset in minutes (DST aware)."""
        ...


@dataclass(frozen=True, slots=True)
class SystemClock:
    """Production clock backed by the operating system."""

    def today(self) -> date:
        return datetime.now().astimezone().date()

    def now(self) -> datetime:
        return datetime.now(UTC)

    def utc_offset_minutes(self) -> int:
        offset = datetime.now().astimezone().utcoffset()
        return 0 if offset is None else int(offset.total_seconds() // 60)


@dataclass(slots=True)
class FixedClock:
    """Deterministic clock for tests and simulations.

    ``advance`` mutates the in-memory day only; it never touches persisted data.
    """

    current: date
    current_instant: datetime | None = None
    offset_minutes: int = 0

    def today(self) -> date:
        return self.current

    def now(self) -> datetime:
        if self.current_instant is not None:
            return self.current_instant
        return datetime.combine(self.current, datetime.min.time(), tzinfo=UTC)

    def utc_offset_minutes(self) -> int:
        return self.offset_minutes

    def advance(self, days: int) -> None:
        self.current = self.current + timedelta(days=days)
        if self.current_instant is not None:
            self.current_instant = self.current_instant + timedelta(days=days)


def local_now(clock: Clock) -> datetime:
    """Return the clock instant rendered in the clock's own local offset.

    Display code (receipts, dashboard headers, backup file names) must show the
    same wall-clock time that the application uses for business decisions.
    """
    instant = clock.now()
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=UTC)
    return instant.astimezone(timezone(timedelta(minutes=clock.utc_offset_minutes())))


__all__ = ["Clock", "FixedClock", "SystemClock", "local_now"]
