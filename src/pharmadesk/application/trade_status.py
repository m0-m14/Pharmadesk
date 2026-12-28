"""Trade-status guard shared by sales and purchasing services.

A catalogue drug can be marked ``suspended`` or ``withdrawn`` by a signed
master-catalogue package.  Such products stay visible in the catalogue and in
stock views, and existing returns/stock movements remain allowed, but new sales
and new purchases are refused at the service layer (never at the UI only).
"""

from __future__ import annotations

from pharmadesk.application.errors import ValidationError

TRADE_STATUS_ACTIVE = "active"
TRADE_STATUS_VALUES = (TRADE_STATUS_ACTIVE, "suspended", "withdrawn")

TRADE_STATUS_LABELS: dict[str, str] = {
    "active": "متاح للتداول",
    "suspended": "موقوف مؤقتًا",
    "withdrawn": "مسحوب من التداول",
}


def trade_status_label(status: str) -> str:
    return TRADE_STATUS_LABELS.get(status, status)


def ensure_tradeable_for_sale(product_name: str, trade_status: str) -> None:
    """Refuse a new sale when the product is not actively tradeable."""
    if trade_status == TRADE_STATUS_ACTIVE:
        return
    raise ValidationError(
        f"لا يمكن بيع الصنف «{product_name}» لأن حالته «{trade_status_label(trade_status)}». "
        "الأصناف الموقوفة أو المسحوبة من التداول لا تُضاف إلى فواتير بيع جديدة."
    )


def ensure_tradeable_for_purchase(product_name: str, trade_status: str) -> None:
    """Refuse a new purchase when the product is not actively tradeable."""
    if trade_status == TRADE_STATUS_ACTIVE:
        return
    raise ValidationError(
        f"لا يمكن شراء الصنف «{product_name}» لأن حالته «{trade_status_label(trade_status)}». "
        "الأصناف الموقوفة أو المسحوبة من التداول لا تُضاف إلى فواتير شراء جديدة."
    )


__all__ = [
    "TRADE_STATUS_ACTIVE",
    "TRADE_STATUS_LABELS",
    "TRADE_STATUS_VALUES",
    "ensure_tradeable_for_purchase",
    "ensure_tradeable_for_sale",
    "trade_status_label",
]
