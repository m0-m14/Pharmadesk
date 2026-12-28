"""Exact EGP monetary values stored at four decimal places.

Storage units are signed 64-bit integers because the architecture stores money
as ``INTEGER`` in SQLite.
"""

from __future__ import annotations

from typing import ClassVar

from pharmadesk.domain.scaled import ScaledDecimal

MONEY_SCALE = 4
MONEY_MINOR_PER_UNIT = 10**MONEY_SCALE
MONEY_DISPLAY_SCALE = 2
MONEY_MIN_STORAGE = -(2**63)
MONEY_MAX_STORAGE = 2**63 - 1


class Money(ScaledDecimal):
    """Immutable EGP amount with exactly four decimal places."""

    __slots__ = ()

    _places: ClassVar[int] = MONEY_SCALE
    _min_storage: ClassVar[int] = MONEY_MIN_STORAGE
    _max_storage: ClassVar[int] = MONEY_MAX_STORAGE
    _max_adjusted: ClassVar[int] = len(str(MONEY_MAX_STORAGE // MONEY_MINOR_PER_UNIT)) - 1
