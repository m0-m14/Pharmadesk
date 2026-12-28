"""Pure physical-stocktake rules: variance, valuation and reason codes.

The module has no persistence, clock or Qt dependency.  It answers only two
questions: what is the difference between the counted and the expected
quantity, and what is that difference worth at a supplied unit cost (the
product's posting-time WAC).  It never re-values stock and never touches COGS.
"""

from __future__ import annotations

from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity

REASON_COUNT_ERROR = "count_error"
REASON_DAMAGE = "damage"
REASON_EXPIRY = "expiry"
REASON_LOSS_THEFT = "loss_theft"
REASON_RECEIPT_ERROR = "receipt_error"
REASON_PRIOR_ENTRY_ERROR = "prior_entry_error"
REASON_OTHER = "other"

REASON_LABELS: dict[str, str] = {
    REASON_COUNT_ERROR: "خطأ عد",
    REASON_DAMAGE: "تلف",
    REASON_EXPIRY: "انتهاء صلاحية",
    REASON_LOSS_THEFT: "فقد أو سرقة مشتبه بها",
    REASON_RECEIPT_ERROR: "خطأ استلام",
    REASON_PRIOR_ENTRY_ERROR: "خطأ تسجيل سابق",
    REASON_OTHER: "أخرى",
}

#: Reasons that require a written note before the variance may be posted.
NOTE_REQUIRED_REASONS: frozenset[str] = frozenset({REASON_OTHER})


def variance(counted: Quantity, expected: Quantity) -> Quantity:
    """Return ``counted - expected`` (positive is a gain, negative is a loss)."""
    return counted - expected


def variance_value(variance_quantity: Quantity, unit_cost: Money) -> Money:
    """Value one variance at the supplied unit cost.

    Stocktake posting supplies the product's WAC at posting time (the counting
    service only uses it as a provisional display value).  This helper is not
    COGS and never rewrites historical documents.
    """
    return Money.rounded(variance_quantity.amount * unit_cost.amount, places=4)


def reason_label(code: str) -> str:
    return REASON_LABELS.get(code, code)


def is_valid_reason(code: str) -> bool:
    return code in REASON_LABELS


def reason_requires_note(code: str) -> bool:
    return code in NOTE_REQUIRED_REASONS


def check_counted_quantity(counted: Quantity) -> None:
    """Reject a negative physical count.

    ``ValueError`` keeps the rule usable from the domain layer; the application
    service translates it into an Arabic :class:`ValidationError`.
    """
    if counted < Quantity.zero():
        raise ValueError("counted quantity must not be negative")


__all__ = [
    "NOTE_REQUIRED_REASONS",
    "REASON_COUNT_ERROR",
    "REASON_DAMAGE",
    "REASON_EXPIRY",
    "REASON_LABELS",
    "REASON_LOSS_THEFT",
    "REASON_OTHER",
    "REASON_PRIOR_ENTRY_ERROR",
    "REASON_RECEIPT_ERROR",
    "check_counted_quantity",
    "is_valid_reason",
    "reason_label",
    "reason_requires_note",
    "variance",
    "variance_value",
]
