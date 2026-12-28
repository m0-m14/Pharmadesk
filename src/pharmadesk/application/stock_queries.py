"""Shared SQL predicates for physical versus sellable stock.

``Product.on_hand_base`` and ``Batch.qty_on_hand_base`` are physical balances:
they include expired, quarantined and recalled units.  Sellable stock is a
**derived** view that additionally requires an active status, a positive
quantity and an expiry date that has not passed for the current clock day.
No stored batch status is rewritten when a date passes.
"""

from __future__ import annotations

from sqlalchemy import ColumnElement, and_, func, or_, select
from sqlalchemy.orm import Session

from pharmadesk.application.sql_utils import quantity_from_sum
from pharmadesk.domain.quantity import Quantity
from pharmadesk.infrastructure.persistence.models import Batch


def sellable_condition(today_iso: str) -> ColumnElement[bool]:
    """SQL predicate that matches commercially sellable batch rows."""
    return and_(
        Batch.status == "active",
        Batch.qty_on_hand_base > Quantity.zero(),
        or_(Batch.expiry_date.is_(None), Batch.expiry_date >= today_iso),
    )


def sellable_by_product(session: Session, today_iso: str) -> dict[int, Quantity]:
    """Return sellable base quantity per product for the current clock day."""
    rows = session.execute(
        select(Batch.product_id, func.sum(Batch.qty_on_hand_base))
        .where(sellable_condition(today_iso))
        .group_by(Batch.product_id)
    ).all()
    return {int(product_id): quantity_from_sum(total) for product_id, total in rows}


def sellable_by_products(
    session: Session, product_ids: list[int], today_iso: str
) -> dict[int, Quantity]:
    """Sellable quantity for a small set of products, without scanning the catalogue.

    The POS live search calls this with the handful of products it is about to
    display, so keystroke latency does not grow with catalogue size.
    """
    if not product_ids:
        return {}
    rows = session.execute(
        select(Batch.product_id, func.sum(Batch.qty_on_hand_base))
        .where(
            Batch.product_id.in_(product_ids),
            sellable_condition(today_iso),
        )
        .group_by(Batch.product_id)
    ).all()
    return {int(product_id): quantity_from_sum(total) for product_id, total in rows}


def sellable_total(session: Session, product_id: int, today_iso: str) -> Quantity:
    total = session.scalar(
        select(func.coalesce(func.sum(Batch.qty_on_hand_base), 0)).where(
            Batch.product_id == product_id,
            sellable_condition(today_iso),
        )
    )
    return quantity_from_sum(total)


__all__ = [
    "sellable_by_product",
    "sellable_by_products",
    "sellable_condition",
    "sellable_total",
]
