"""Shared stock movement posting used by purchases, sales, returns and adjustments."""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from pharmadesk.application.errors import StockFailure
from pharmadesk.application.ids import new_uid
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.domain.wac import WacChange
from pharmadesk.infrastructure.persistence.models import (
    Batch,
    Product,
    StockMovement,
)
from pharmadesk.infrastructure.persistence.session import utc_now_iso


def apply_stock_delta(
    session: Session,
    *,
    product: Product,
    batch: Batch,
    delta: Quantity,
    movement_type: str,
    actor_id: int | None,
    business_date: str,
    ref_type: str = "",
    ref_id: int | None = None,
    reason: str = "",
    shift_id: int | None = None,
    unit_cost: Money | None = None,
) -> StockMovement:
    """Apply one signed delta and append the immutable movement row.

    ``unit_cost`` is the valuation snapshot chosen by the calling use case;
    this shared primitive does not recalculate WAC on its own.
    """
    new_batch_qty = batch.qty_on_hand_base + delta
    if new_batch_qty < Quantity.zero() and batch.status != "shortage":
        raise StockFailure(
            f"الكمية المتاحة في التشغيلة {batch.batch_no} غير كافية. "
            f"المتاح: {batch.qty_on_hand_base} والمطلوب: {abs(delta)}"
        )
    new_product_qty = product.on_hand_base + delta
    if new_product_qty < Quantity.zero() and batch.status != "shortage":
        raise StockFailure(
            f"الكمية المتاحة من الصنف {product.name_ar} غير كافية. "
            f"المتاح: {product.on_hand_base} والمطلوب: {abs(delta)}"
        )
    if new_batch_qty > Quantity.zero() and batch.status == "depleted":
        batch.status = "active"
    batch.qty_on_hand_base = new_batch_qty
    if new_batch_qty.is_zero() and batch.status not in {"shortage", "quarantined"}:
        batch.status = "depleted"
    product.on_hand_base = new_product_qty
    movement = StockMovement(
        uid=new_uid(),
        ts=utc_now_iso(),
        business_date=business_date,
        product_id=product.id,
        batch_id=batch.id,
        qty_delta_base=delta,
        unit_cost_base=unit_cost if unit_cost is not None else batch.unit_cost_base,
        movement_type=movement_type,
        ref_type=ref_type,
        ref_id=ref_id,
        reason=reason,
        user_id=actor_id,
        shift_id=shift_id,
    )
    session.add(movement)
    session.flush()
    return movement


def wac_audit_entry(change: WacChange, *, product_id: int) -> dict[str, Any]:
    """Serialise one WAC change for the append-only audit payload."""
    return {
        "product_id": product_id,
        "qty_before": str(change.qty_before),
        "qty_after": str(change.qty_after),
        "wac_before": str(change.wac_before),
        "wac_after": str(change.wac_after),
        "value_before": str(change.value_before),
        "movement_value": str(change.movement_value),
        "value_target": str(change.value_target),
        "value_after": str(change.value_after),
        "rounding_residual": str(change.rounding_residual),
        "shortfall": str(change.shortfall),
        "wac_floor_applied": change.wac_floor_applied,
        "zero_qty_residual": str(change.zero_qty_residual),
    }


def shortage_batch(session: Session, product_id: int) -> Batch | None:
    return session.scalar(
        select(Batch).where(Batch.product_id == product_id, Batch.status == "shortage")
    )


def get_or_create_shortage_batch(
    session: Session, product: Product, *, actor_id: int, business_date: str
) -> Batch:
    existing = shortage_batch(session, product.id)
    if existing is not None:
        return existing
    batch = Batch(
        uid=new_uid(),
        product_id=product.id,
        batch_no="SHORTAGE",
        expiry_date=None,
        received_at=utc_now_iso(),
        supplier_id=None,
        unit_cost_base=product.cost_wac,
        qty_received_base=Quantity.zero(),
        qty_on_hand_base=Quantity.zero(),
        status="shortage",
        location="",
        created_at=utc_now_iso(),
    )
    session.add(batch)
    session.flush()
    return batch
