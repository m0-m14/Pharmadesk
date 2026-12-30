"""Exact supplier discount percentage helpers (basis points, 1% = 100 bp)."""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal

from pharmadesk.domain.text import normalize_numeric_text

DISCOUNT_BP_SCALE = 10_000
MAX_DISCOUNT_BP = 10_000


def discount_bp_from_values(gross: Decimal, net: Decimal) -> int:
    """Return the effective discount in basis points from gross/net totals.

    A non-positive gross amount has no meaningful discount and yields zero.
    The result is clamped to the valid 0..100% range.
    """
    if gross <= 0:
        return 0
    raw = (gross - net) / gross * Decimal(DISCOUNT_BP_SCALE)
    bp = int(raw.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    return max(0, min(MAX_DISCOUNT_BP, bp))


def discount_bp_from_percent(percent: Decimal | int | str) -> int:
    """Convert a user-entered percentage (e.g. ``22`` or ``22.5``) to bp."""
    value = Decimal(str(percent))
    if not value.is_finite():
        raise ValueError("discount percent must be finite")
    bp = int((value * Decimal(100)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    if bp < 0 or bp > MAX_DISCOUNT_BP:
        raise ValueError("discount percent must be between 0 and 100")
    return bp


def discount_bp_from_text(text: str) -> int:
    """Parse a user-entered percentage string (``"22"``, ``"12.5%"``, ``"٢٢"``)."""
    cleaned = (
        normalize_numeric_text(text).replace("%", "").replace("\u066a", "").strip()
    )
    if not cleaned:
        raise ValueError("discount percent is required")
    return discount_bp_from_percent(cleaned)


def discount_bp_text(bp: int) -> str:
    """Format basis points as a compact percentage (e.g. ``22%``, ``12.5%``)."""
    value = (Decimal(int(bp)) / Decimal(100)).normalize()
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return f"{text or '0'}%"


__all__ = [
    "DISCOUNT_BP_SCALE",
    "MAX_DISCOUNT_BP",
    "discount_bp_from_percent",
    "discount_bp_from_text",
    "discount_bp_from_values",
    "discount_bp_text",
]
