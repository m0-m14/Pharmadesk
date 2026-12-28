"""Local clock time of a recorded sale without a tzdata dependency.

The stored ``sold_at`` value is UTC.  Printing must show the offset that was in
force *at that instant*, not the offset of the moment the receipt is printed,
because a sale made before a daylight-saving change would otherwise show the
wrong wall-clock time.

Python's :mod:`zoneinfo` needs an IANA database, which Windows does not ship and
the project does not bundle, so the operating-system time zone is queried
through Qt instead.  Qt is imported lazily: the geometry modules stay usable
without a display.
"""

from __future__ import annotations

from datetime import UTC, datetime


def _parse_instant(sold_at: str) -> datetime | None:
    try:
        instant = datetime.fromisoformat(sold_at.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return instant if instant.tzinfo is not None else instant.replace(tzinfo=UTC)


def sale_time_offset_minutes(sold_at: str, *, zone: object | None = None) -> int | None:
    """UTC offset in minutes in effect at ``sold_at``, or ``None`` if unknown.

    ``zone`` accepts an injected ``QTimeZone`` for tests; production resolves the
    operating-system zone.  A missing or invalid zone returns ``None`` so the
    receipt omits the time row instead of printing a misleading time.
    """
    instant = _parse_instant(sold_at)
    if instant is None:
        return None
    if zone is None:
        try:
            from PySide6.QtCore import QTimeZone
        except ImportError:  # pragma: no cover - Qt is a hard dependency in practice
            return None
        zone = QTimeZone.systemTimeZone()
    try:
        valid = bool(zone.isValid())  # type: ignore[attr-defined]
        if not valid:
            return None
        return int(zone.offsetFromUtc(instant)) // 60  # type: ignore[attr-defined]
    except (AttributeError, TypeError, ValueError):
        return None


__all__ = ["sale_time_offset_minutes"]
