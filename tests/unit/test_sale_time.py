"""Sale-time offset: the receipt must use the offset of the sale instant."""

from __future__ import annotations

import pytest

from pharmadesk.printing.sale_time import sale_time_offset_minutes


@pytest.fixture(scope="module")
def cairo() -> object:
    from PySide6.QtCore import QTimeZone

    zone = QTimeZone(b"Africa/Cairo")
    assert zone.isValid()
    return zone


def test_offset_comes_from_the_sale_instant_and_tracks_daylight_saving(
    cairo: object,
) -> None:
    assert sale_time_offset_minutes("2026-01-15T10:00:00Z", zone=cairo) == 120
    assert sale_time_offset_minutes("2026-07-15T10:00:00Z", zone=cairo) == 180


def test_offset_handles_an_explicit_offset_and_naive_timestamps(cairo: object) -> None:
    assert sale_time_offset_minutes("2026-01-15T12:00:00+02:00", zone=cairo) == 120
    assert sale_time_offset_minutes("2026-01-15T08:00:00", zone=cairo) == 120


@pytest.mark.parametrize("value", ["", "not-a-date", "2026-13-40T99:99:99Z"])
def test_unreadable_sale_time_is_omitted_instead_of_guessed(value: str, cairo: object) -> None:
    assert sale_time_offset_minutes(value, zone=cairo) is None


def test_invalid_zone_returns_none(cairo: object) -> None:
    from PySide6.QtCore import QTimeZone

    assert sale_time_offset_minutes("2026-01-15T10:00:00Z", zone=QTimeZone()) is None
