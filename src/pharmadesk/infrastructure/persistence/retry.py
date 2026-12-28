"""Bounded retry helpers for SQLite write-lock contention.

Only a genuine ``database is locked`` / ``database is busy`` failure is treated
as retryable.  Every other error (validation, constraint, disk, ...) propagates
unchanged, so a bug is never masked by a retry loop.

The retry is deliberately limited to *acquiring* the write lock.  A sale, a
collection or a stock movement is executed only after ``BEGIN IMMEDIATE`` has
succeeded, so a retry can never replay a unit of work that already ran or
committed.  If the lock cannot be acquired within :data:`WRITE_ATTEMPTS`
attempts, :class:`~pharmadesk.application.errors.BusyDatabaseError` is raised
with an Arabic message that explicitly says nothing was saved.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator

from sqlalchemy.exc import OperationalError

#: Total number of ``BEGIN IMMEDIATE`` attempts, including the first one.
WRITE_ATTEMPTS = 3

#: Delay before the second attempt; doubled for every following attempt.
RETRY_BASE_DELAY_SECONDS = 0.05

#: Upper bound for a single backoff sleep.
RETRY_MAX_DELAY_SECONDS = 0.25

_LOCK_FRAGMENTS = (
    "database is locked",
    "database table is locked",
    "database schema is locked",
    "database is busy",
)


def _exception_chain(exc: BaseException) -> Iterator[BaseException]:
    """Yield *exc* and its causes/contexts, once each."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__ or current.__context__


def is_lock_error(exc: BaseException) -> bool:
    """Return ``True`` only for SQLite lock/busy failures.

    SQLAlchemy wraps the driver error in :class:`OperationalError`, so the whole
    cause chain is inspected instead of the top-level message only.
    """
    for candidate in _exception_chain(exc):
        if not isinstance(candidate, (sqlite3.OperationalError, OperationalError)):
            continue
        message = str(candidate).lower()
        if any(fragment in message for fragment in _LOCK_FRAGMENTS):
            return True
    return False


def retry_delay(attempt: int, *, base: float, maximum: float) -> float:
    """Exponential backoff for *attempt* (1-based), capped at *maximum*."""
    return min(maximum, base * (2.0 ** (attempt - 1)))
