"""Unit checks for the CLK-01 clock-integrity guard thresholds."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest

from pharmadesk.application.auth_service import AuthService
from pharmadesk.application.clock_guard import (
    HWM_DAY_KEY,
    HWM_UTC_KEY,
    STATE_SUSPECT,
    ClockGuard,
)
from pharmadesk.application.errors import ClockIntegrityError
from pharmadesk.application.permissions import Actor
from pharmadesk.domain.clock import FixedClock
from pharmadesk.infrastructure.persistence.models import AppMeta
from pharmadesk.infrastructure.persistence.session import Database

DAY = date(2026, 5, 20)
NOON = datetime(2026, 5, 20, 12, 0, tzinfo=UTC)


def _admin(db: Database) -> Actor:
    return AuthService(db).create_initial_admin(
        full_name="مدير", username="admin", password="StrongPass1"
    )


def _guard(db: Database, clock: FixedClock, *, monotonic_value: float = 100.0) -> ClockGuard:
    return ClockGuard(
        db,
        clock,
        monotonic=lambda: monotonic_value,
        enforce_monotonic=True,
    )


def _meta(db: Database, key: str) -> str | None:
    with db.read() as session:
        row = session.get(AppMeta, key)
        return None if row is None else row.value


def test_in_session_backward_jump_is_suspect() -> None:
    db = Database.in_memory()
    db.create_schema()
    actor = _admin(db)
    clock = FixedClock(DAY, NOON)
    ticks = [100.0]
    guard = ClockGuard(db, clock, monotonic=lambda: ticks[0])
    guard.initialize()

    # Ten minutes of wall-clock rollback while only one second of monotonic
    # time elapsed: a clear in-session tamper signal.
    clock.current_instant = NOON - timedelta(minutes=10)
    ticks[0] = 101.0

    with pytest.raises(ClockIntegrityError, match="clock_suspect"), db.transaction() as session:
        guard.check(session, actor=actor, operation="sale.post")
    assert guard.status().state == STATE_SUSPECT
    db.close()


def test_dst_sized_offset_change_is_tolerated_but_large_change_is_not() -> None:
    db = Database.in_memory()
    db.create_schema()
    clock = FixedClock(DAY, NOON, offset_minutes=120)
    guard = _guard(db, clock)
    guard.initialize()

    clock.offset_minutes = 60  # DST fall-back, same business day
    assert guard.status().state == "ok"

    clock.offset_minutes = 240  # three hours of unexplained change
    assert guard.status().state == STATE_SUSPECT
    db.close()


def test_hwm_advance_rolls_back_with_the_failed_transaction() -> None:
    db = Database.in_memory()
    db.create_schema()
    actor = _admin(db)
    clock = FixedClock(DAY, NOON)
    guard = _guard(db, clock)
    guard.initialize()
    before_utc = _meta(db, HWM_UTC_KEY)
    before_day = _meta(db, HWM_DAY_KEY)
    assert before_utc and before_day

    later = NOON + timedelta(hours=2)
    clock.current_instant = later
    with pytest.raises(RuntimeError), db.transaction() as session:
        guard.check(session, actor=actor, operation="sale.post")
        raise RuntimeError("business failure after the clock check")

    assert _meta(db, HWM_UTC_KEY) == before_utc
    assert _meta(db, HWM_DAY_KEY) == before_day
    db.close()
