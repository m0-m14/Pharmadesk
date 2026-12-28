"""Exact quantities stored at three decimal places of the base unit.

Storage units are signed 64-bit integers because the architecture stores
quantities as ``INTEGER`` in SQLite.
"""

from __future__ import annotations

from typing import ClassVar

from pharmadesk.domain.scaled import ScaledDecimal

QTY_SCALE = 3
QTY_MINOR_PER_UNIT = 10**QTY_SCALE
QTY_MIN_STORAGE = -(2**63)
QTY_MAX_STORAGE = 2**63 - 1


class Quantity(ScaledDecimal):
    """Immutable quantity with exactly three decimal places of the base unit."""

    __slots__ = ()

    _places: ClassVar[int] = QTY_SCALE
    _min_storage: ClassVar[int] = QTY_MIN_STORAGE
    _max_storage: ClassVar[int] = QTY_MAX_STORAGE
    _max_adjusted: ClassVar[int] = len(str(QTY_MAX_STORAGE // QTY_MINOR_PER_UNIT)) - 1
