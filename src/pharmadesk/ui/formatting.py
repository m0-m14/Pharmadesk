"""Display formatting and parsing helpers shared by every screen.

The display formatters themselves live in :mod:`pharmadesk.domain.formatting`
so non-UI layers can share them without importing the UI.  This module keeps
the input-parsing helpers and re-exports the formatters for compatibility.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation

from pharmadesk.application.errors import ValidationError
from pharmadesk.domain.formatting import (
    cash_category_text,
    cost_source_text,
    direction_text,
    discount_bp_text,
    ledger_entry_text,
    money_text,
    movement_type_text,
    offer_source_text,
    payment_text,
    percent_text,
    priority_text,
    qty_text,
    receipt_method_text,
    receipt_source_text,
    refund_mode_text,
    status_text,
    supplier_offer_text,
    unit_money_text,
)
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.domain.text import normalize_digits


def _clean_number(text: str) -> str:
    return normalize_digits(text).replace(",", "").replace(" ", "").strip()


def parse_money(text: str) -> Money:
    cleaned = _clean_number(text)
    if not cleaned:
        return Money.zero()
    try:
        return Money(Decimal(cleaned))
    except (InvalidOperation, ValueError) as exc:
        raise ValidationError(f"مبلغ غير صالح: {text}") from exc


def parse_quantity(text: str) -> Quantity:
    cleaned = _clean_number(text)
    if not cleaned:
        return Quantity.zero()
    try:
        return Quantity(Decimal(cleaned))
    except (InvalidOperation, ValueError) as exc:
        raise ValidationError(f"كمية غير صالحة: {text}") from exc


__all__ = [
    "cash_category_text",
    "cost_source_text",
    "direction_text",
    "discount_bp_text",
    "ledger_entry_text",
    "money_text",
    "movement_type_text",
    "offer_source_text",
    "parse_money",
    "parse_quantity",
    "payment_text",
    "percent_text",
    "priority_text",
    "qty_text",
    "receipt_method_text",
    "receipt_source_text",
    "refund_mode_text",
    "status_text",
    "supplier_offer_text",
    "unit_money_text",
]
