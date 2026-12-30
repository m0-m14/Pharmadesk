"""Batch inventory, adjustments, write-offs and integrity checks."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from pathlib import Path

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from pharmadesk.application.audit import write_audit
from pharmadesk.application.clock_guard import ClockGuard
from pharmadesk.application.dto import (
    BatchRow,
    MovementRow,
    OpeningBalanceImportRow,
    OpeningBalancePreview,
    OpeningBalanceResult,
    QuickOpeningLineInput,
)
from pharmadesk.application.errors import ConflictError, NotFoundError, ValidationError
from pharmadesk.application.ids import new_uid
from pharmadesk.application.opening_balance import OpeningEntry, validate_opening_file
from pharmadesk.application.permissions import (
    INVENTORY_ADJUST,
    INVENTORY_READ,
    INVENTORY_WRITEOFF,
    REPORTS_COST,
    Actor,
    PermissionDeniedError,
    require,
)
from pharmadesk.application.sql_utils import quantity_from_sum
from pharmadesk.application.stock_ops import apply_stock_delta, wac_audit_entry
from pharmadesk.domain.clock import Clock, SystemClock
from pharmadesk.domain.inventory import BatchCandidate, is_expired
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.domain.text import compact_text, parse_date_text
from pharmadesk.domain.wac import wac_after_addition, wac_after_decrement
from pharmadesk.infrastructure.persistence.models import (
    Batch,
    Product,
    StockMovement,
    Supplier,
    User,
)
from pharmadesk.infrastructure.persistence.session import Database, utc_now_iso


def days_to_expiry(expiry_text: str | None, today: str) -> int | None:
    if not expiry_text:
        return None
    try:
        return (date.fromisoformat(expiry_text) - date.fromisoformat(today)).days
    except ValueError:
        return None


def _row_expired(batch: Batch, today: str) -> bool:
    if not batch.expiry_date:
        return False
    try:
        return is_expired(date.fromisoformat(batch.expiry_date), date.fromisoformat(today))
    except ValueError:
        return False


def _opening_row(entry: OpeningEntry, *, status: str | None = None) -> OpeningBalanceImportRow:
    if status is None:
        if not entry.error:
            status = "valid"
        elif "مكررة" in entry.error or "بالفعل" in entry.error:
            status = "duplicate"
        else:
            status = "error"
    return OpeningBalanceImportRow(
        row_no=entry.row_no,
        status=status,
        identifier=entry.identifier,
        product_id=entry.product_id,
        product_name=entry.product_name,
        batch_no=entry.batch_no,
        expiry_date=entry.expiry_date,
        qty=entry.qty_text,
        cost=entry.cost_text,
        message=entry.error,
    )


class InventoryService:
    def __init__(
        self,
        db: Database,
        clock: Clock | None = None,
        *,
        clock_guard: ClockGuard | None = None,
    ) -> None:
        self._db = db
        self._clock = clock or SystemClock()
        self._clock_guard = clock_guard

    def _check_clock(self, session: Session, actor: Actor, operation: str) -> None:
        if self._clock_guard is not None:
            self._clock_guard.check(session, actor=actor, operation=operation)

    def list_batches(
        self,
        *,
        actor: Actor,
        product_id: int | None = None,
        text: str = "",
        status: str | None = None,
        include_empty: bool = False,
        limit: int = 1000,
    ) -> list[BatchRow]:
        require(actor, INVENTORY_READ)
        show_cost = actor.can(REPORTS_COST)
        with self._db.read() as session:
            query = (
                select(Batch, Product, Supplier)
                .join(Product, Product.id == Batch.product_id)
                .outerjoin(Supplier, Supplier.id == Batch.supplier_id)
            )
            if product_id is not None:
                query = query.where(Batch.product_id == product_id)
            if text.strip():
                like = f"%{text.strip()}%"
                query = query.where(
                    or_(
                        Product.name_ar.ilike(like),
                        Product.scientific_name.ilike(like),
                        Batch.batch_no.ilike(like),
                    )
                )
            if status:
                query = query.where(Batch.status == status)
            if not include_empty:
                query = query.where(
                    or_(Batch.qty_on_hand_base != Quantity.zero(), Batch.status == "shortage")
                )
            today = self._clock.today().isoformat()
            rows = session.execute(
                query.order_by(
                    Batch.expiry_date.is_(None), Batch.expiry_date, Batch.received_at, Batch.id
                ).limit(limit)
            ).all()
            return [
                BatchRow(
                    id=batch.id,
                    product_id=product.id,
                    product_name=product.name_ar,
                    batch_no=batch.batch_no,
                    expiry_date=batch.expiry_date,
                    received_at=batch.received_at,
                    qty_on_hand=batch.qty_on_hand_base,
                    unit_cost=batch.unit_cost_base if show_cost else Money.zero(),
                    status=batch.status,
                    supplier_name=supplier.name if supplier else "",
                    days_to_expiry=days_to_expiry(batch.expiry_date, today),
                    expired=_row_expired(batch, today),
                    sellable=(
                        batch.status == "active"
                        and batch.qty_on_hand_base > Quantity.zero()
                        and not _row_expired(batch, today)
                    ),
                )
                for batch, product, supplier in rows
            ]

    def adjust(
        self,
        actor: Actor,
        *,
        batch_id: int,
        qty_delta: Quantity,
        reason: str,
        is_opening: bool = False,
        unit_cost: Money | None = None,
    ) -> int:
        require(actor, INVENTORY_ADJUST)
        if not reason.strip():
            raise ValidationError("سبب تسوية المخزون مطلوب")
        if qty_delta.is_zero():
            raise ValidationError("كمية التسوية لا تكون صفرًا")
        if unit_cost is not None:
            if qty_delta < Quantity.zero():
                raise ValidationError("تحديد تكلفة التسوية متاح للتسوية الموجبة فقط")
            if not actor.can(REPORTS_COST):
                raise PermissionDeniedError(REPORTS_COST)
            if unit_cost < Money.zero():
                raise ValidationError("تكلفة التسوية لا تكون سالبة")
        with self._db.write_transaction() as session:
            if qty_delta > Quantity.zero():
                self._check_clock(session, actor, "inventory.increase")
            batch = session.get(Batch, batch_id)
            if batch is None:
                raise NotFoundError("التشغيلة غير موجودة")
            today = self._clock.today()
            computed_expired = bool(
                batch.expiry_date and is_expired(date.fromisoformat(batch.expiry_date), today)
            )
            if qty_delta > Quantity.zero() and (
                batch.status in {"expired", "writeoff", "quarantined", "recalled"}
                or computed_expired
            ):
                raise ValidationError(
                    "لا يمكن إضافة كمية إلى تشغيلة منتهية أو محجورة أو مستدعاة أو معدومة"
                )
            product = session.get(Product, batch.product_id)
            if product is None:
                raise NotFoundError("الصنف غير موجود")
            if batch.status == "depleted" and qty_delta > Quantity.zero():
                batch.status = "active"
            movement_unit_cost = product.cost_wac if unit_cost is None else unit_cost
            if qty_delta > Quantity.zero():
                change = wac_after_addition(
                    qty_before=product.on_hand_base,
                    wac_before=product.cost_wac,
                    added_qty=qty_delta,
                    unit_cost=movement_unit_cost,
                )
            else:
                change = wac_after_decrement(
                    qty_before=product.on_hand_base,
                    wac_before=product.cost_wac,
                    removed_qty=-qty_delta,
                )
            before = {
                "qty_on_hand": str(batch.qty_on_hand_base),
                "product_qty": str(change.qty_before),
                "cost_wac": str(change.wac_before),
            }
            movement = apply_stock_delta(
                session,
                product=product,
                batch=batch,
                delta=qty_delta,
                movement_type="import_opening" if is_opening else "adjustment",
                actor_id=actor.user_id,
                business_date=today.isoformat(),
                ref_type="stock_adjustment",
                reason=reason,
                unit_cost=movement_unit_cost,
            )
            product.cost_wac = change.wac_after
            write_audit(
                session,
                actor=actor,
                action="inventory.adjust",
                entity_type="batch",
                entity_uid=batch.uid,
                before=before,
                after={
                    "qty_on_hand": str(batch.qty_on_hand_base),
                    "product_qty": str(product.on_hand_base),
                    "cost_wac": str(product.cost_wac),
                    "movement_unit_cost": str(movement_unit_cost),
                    "wac": wac_audit_entry(change, product_id=product.id),
                },
                reason=reason,
            )
            return movement.id

    def create_opening_batch(
        self,
        actor: Actor,
        *,
        product_id: int,
        batch_no: str,
        expiry_date: str,
        quantity: Quantity,
        unit_cost: Money,
        note: str = "",
    ) -> OpeningBalanceResult:
        """Create a batch with opening stock without a purchase invoice.

        Only ``INVENTORY_ADJUST`` is required: staff onboarding an existing
        pharmacy must be able to record the physical opening stock and its
        cost.  No supplier ledger, purchase document or cash movement is
        touched; only the batch, product balance/WAC, movement and audit log.
        """
        require(actor, INVENTORY_ADJUST)
        cleaned_batch = compact_text(batch_no)
        if not cleaned_batch:
            raise ValidationError("رقم التشغيلة مطلوب")
        if len(cleaned_batch) > 80:
            raise ValidationError("رقم التشغيلة أطول من 80 حرفًا")
        if quantity <= Quantity.zero():
            raise ValidationError("الكمية يجب أن تكون أكبر من صفر")
        if unit_cost < Money.zero():
            raise ValidationError("التكلفة لا تكون سالبة")
        cleaned_note = compact_text(note)[:500]
        with self._db.write_transaction() as session:
            today = self._clock.today()
            expiry_iso = self._validated_expiry(expiry_date, today)
            self._check_clock(session, actor, "inventory.opening_balance")
            reason = "رصيد أول المدة" + (f" — {cleaned_note}" if cleaned_note else "")
            batch, product, movement = self._post_opening_batch(
                session,
                actor,
                product_id=product_id,
                batch_no=cleaned_batch,
                expiry_date=expiry_iso,
                quantity=quantity,
                unit_cost=unit_cost,
                today=today,
                reason=reason,
            )
            return OpeningBalanceResult(
                batch_id=batch.id,
                movement_id=movement.id,
                product_id=product.id,
                product_name=product.name_ar,
                batch_no=batch.batch_no,
                expiry_date=expiry_iso,
                quantity=quantity,
                unit_cost=unit_cost,
                cost_wac=product.cost_wac,
            )

    def commit_quick_opening(
        self,
        actor: Actor,
        *,
        lines: Sequence[QuickOpeningLineInput],
        note: str = "",
    ) -> tuple[OpeningBalanceResult, ...]:
        """Post scanned quick-stocktake lines atomically as opening stock.

        Each line creates an opening batch with an automatic ``OPEN-YYYYMMDD``
        (or suffixed) batch number when none is supplied.  It uses the same
        posting path as a manual opening batch: stock movement, WAC and audit
        log only -- never a purchase invoice, supplier ledger or cash movement.
        """
        require(actor, INVENTORY_ADJUST)
        if not lines:
            raise ValidationError("أضف صنفًا واحدًا على الأقل قبل الاعتماد")
        cleaned_note = compact_text(note)[:200]
        results: list[OpeningBalanceResult] = []
        with self._db.write_transaction() as session:
            today = self._clock.today()
            self._check_clock(session, actor, "inventory.opening_balance")
            seen_products: set[int] = set()
            reserved: set[tuple[int, str, str]] = set()
            for line in lines:
                if line.product_id in seen_products:
                    raise ValidationError("الصنف مكرر في قائمة الجرد السريع")
                seen_products.add(line.product_id)
                if line.quantity <= Quantity.zero():
                    raise ValidationError("الكمية يجب أن تكون أكبر من صفر")
                expiry_iso = self._validated_expiry(line.expiry_date, today)
                product = session.get(Product, line.product_id)
                if product is None:
                    raise NotFoundError("الصنف غير موجود")
                unit_cost = line.unit_cost if line.unit_cost is not None else product.cost_wac
                if unit_cost < Money.zero():
                    raise ValidationError("التكلفة لا تكون سالبة")
                explicit_batch = compact_text(line.batch_no)
                if explicit_batch:
                    if len(explicit_batch) > 80:
                        raise ValidationError("رقم التشغيلة أطول من 80 حرفًا")
                    batch_no = explicit_batch
                else:
                    batch_no = self._auto_opening_batch_no(
                        session,
                        product_id=product.id,
                        expiry_date=expiry_iso,
                        today=today,
                        reserved=reserved,
                    )
                reserved.add((product.id, batch_no, expiry_iso))
                reason = "رصيد أول المدة / تعديل جرد — جرد سريع"
                if cleaned_note:
                    reason = f"{reason} — {cleaned_note}"
                batch, product, movement = self._post_opening_batch(
                    session,
                    actor,
                    product_id=product.id,
                    batch_no=batch_no,
                    expiry_date=expiry_iso,
                    quantity=line.quantity,
                    unit_cost=unit_cost,
                    today=today,
                    reason=reason,
                )
                results.append(
                    OpeningBalanceResult(
                        batch_id=batch.id,
                        movement_id=movement.id,
                        product_id=product.id,
                        product_name=product.name_ar,
                        batch_no=batch.batch_no,
                        expiry_date=expiry_iso,
                        quantity=line.quantity,
                        unit_cost=unit_cost,
                        cost_wac=product.cost_wac,
                    )
                )
        return tuple(results)

    @staticmethod
    def _auto_opening_batch_no(
        session: Session,
        *,
        product_id: int,
        expiry_date: str,
        today: date,
        reserved: set[tuple[int, str, str]],
    ) -> str:
        base = f"OPEN-{today.strftime('%Y%m%d')}"
        candidate = base
        suffix = 2
        while True:
            key = (product_id, candidate, expiry_date)
            exists = session.scalar(
                select(Batch.id).where(
                    Batch.product_id == product_id,
                    Batch.batch_no == candidate,
                    Batch.expiry_date == expiry_date,
                )
            )
            if exists is None and key not in reserved:
                return candidate
            candidate = f"{base}-{suffix}"
            suffix += 1

    def preview_opening_balance_file(
        self, actor: Actor, *, path: Path
    ) -> OpeningBalancePreview:
        """Validate an opening-balance CSV/XLSX without posting anything."""
        require(actor, INVENTORY_ADJUST)
        target = Path(path)
        with self._db.read() as session:
            entries = validate_opening_file(session, target, today=self._clock.today())
        rows = tuple(_opening_row(entry) for entry in entries)
        valid_count = sum(1 for row in rows if row.status == "valid")
        return OpeningBalancePreview(
            rows=rows,
            valid_count=valid_count,
            error_count=len(rows) - valid_count,
            created_count=0,
        )

    def import_opening_balance_file(
        self, actor: Actor, *, path: Path
    ) -> OpeningBalancePreview:
        """Post every error-free row of an opening-balance file atomically."""
        require(actor, INVENTORY_ADJUST)
        target = Path(path)
        with self._db.write_transaction() as session:
            today = self._clock.today()
            entries = validate_opening_file(session, target, today=today)
            valid_entries = [
                entry
                for entry in entries
                if not entry.error
                and entry.product_id is not None
                and entry.quantity is not None
                and entry.unit_cost is not None
            ]
            if valid_entries:
                self._check_clock(session, actor, "inventory.opening_balance")
            rows: list[OpeningBalanceImportRow] = []
            created = 0
            for entry in entries:
                if (
                    entry.error
                    or entry.product_id is None
                    or entry.quantity is None
                    or entry.unit_cost is None
                ):
                    rows.append(_opening_row(entry))
                    continue
                reason = f"رصيد أول المدة — استيراد من {target.name}"
                if entry.note:
                    reason = f"{reason} — {entry.note}"
                self._post_opening_batch(
                    session,
                    actor,
                    product_id=entry.product_id,
                    batch_no=entry.batch_no,
                    expiry_date=entry.expiry_date,
                    quantity=entry.quantity,
                    unit_cost=entry.unit_cost,
                    today=today,
                    reason=reason,
                )
                created += 1
                rows.append(_opening_row(entry, status="created"))
            error_count = sum(1 for row in rows if row.status in {"error", "duplicate"})
            return OpeningBalancePreview(
                rows=tuple(rows),
                valid_count=created,
                error_count=error_count,
                created_count=created,
            )

    @staticmethod
    def _validated_expiry(expiry_date: str, today: date) -> str:
        try:
            parsed = parse_date_text(expiry_date)
        except ValueError as exc:
            raise ValidationError(f"تاريخ الصلاحية غير صالح: {exc}") from exc
        if parsed < today:
            raise ValidationError(f"تاريخ الصلاحية {parsed.isoformat()} منتهٍ")
        return parsed.isoformat()

    def _post_opening_batch(
        self,
        session: Session,
        actor: Actor,
        *,
        product_id: int,
        batch_no: str,
        expiry_date: str,
        quantity: Quantity,
        unit_cost: Money,
        today: date,
        reason: str,
    ) -> tuple[Batch, Product, StockMovement]:
        product = session.get(Product, product_id)
        if product is None:
            raise NotFoundError("الصنف غير موجود")
        if not product.is_active:
            raise ValidationError(f"الصنف «{product.name_ar}» غير نشط")
        duplicate_id = session.scalar(
            select(Batch.id).where(
                Batch.product_id == product.id,
                Batch.batch_no == batch_no,
                Batch.expiry_date == expiry_date,
            )
        )
        if duplicate_id is not None:
            raise ConflictError("توجد تشغيلة بنفس الرقم وتاريخ الصلاحية لهذا الصنف بالفعل")
        now = utc_now_iso()
        batch = Batch(
            uid=new_uid(),
            product_id=product.id,
            batch_no=batch_no,
            expiry_date=expiry_date,
            received_at=now,
            supplier_id=None,
            purchase_item_id=None,
            unit_cost_base=unit_cost,
            qty_received_base=Quantity.zero(),
            qty_on_hand_base=Quantity.zero(),
            status="active",
            location="",
            created_at=now,
        )
        session.add(batch)
        session.flush()
        change = wac_after_addition(
            qty_before=product.on_hand_base,
            wac_before=product.cost_wac,
            added_qty=quantity,
            unit_cost=unit_cost,
        )
        before = {
            "product_qty": str(change.qty_before),
            "cost_wac": str(change.wac_before),
        }
        movement = apply_stock_delta(
            session,
            product=product,
            batch=batch,
            delta=quantity,
            movement_type="import_opening",
            actor_id=actor.user_id,
            business_date=today.isoformat(),
            ref_type="opening_balance",
            ref_id=batch.id,
            reason=reason,
            unit_cost=unit_cost,
        )
        product.cost_wac = change.wac_after
        write_audit(
            session,
            actor=actor,
            action="inventory.opening_balance",
            entity_type="batch",
            entity_uid=batch.uid,
            before=before,
            after={
                "product_id": product.id,
                "product_name": product.name_ar,
                "batch_id": batch.id,
                "batch_no": batch.batch_no,
                "expiry_date": expiry_date,
                "qty_on_hand": str(batch.qty_on_hand_base),
                "product_qty": str(product.on_hand_base),
                "cost_wac": str(product.cost_wac),
                "unit_cost": str(unit_cost),
                "movement_id": movement.id,
                "wac": wac_audit_entry(change, product_id=product.id),
            },
            reason=reason,
        )
        return batch, product, movement

    def write_off(self, actor: Actor, *, batch_id: int, reason: str, approver: str) -> int:
        require(actor, INVENTORY_WRITEOFF)
        if not reason.strip():
            raise ValidationError("سبب الإعدام مطلوب")
        if not approver.strip():
            raise ValidationError("اسم المعتمد مطلوب")
        with self._db.write_transaction() as session:
            batch = session.get(Batch, batch_id)
            if batch is None:
                raise NotFoundError("التشغيلة غير موجودة")
            product = session.get(Product, batch.product_id)
            if product is None:
                raise NotFoundError("الصنف غير موجود")
            quantity = batch.qty_on_hand_base
            if quantity <= Quantity.zero():
                raise ValidationError("لا توجد كمية موجبة لإعدامها في هذه التشغيلة")
            change = wac_after_decrement(
                qty_before=product.on_hand_base,
                wac_before=product.cost_wac,
                removed_qty=quantity,
            )
            movement = apply_stock_delta(
                session,
                product=product,
                batch=batch,
                delta=-quantity,
                movement_type="expiry_writeoff",
                actor_id=actor.user_id,
                business_date=self._clock.today().isoformat(),
                ref_type="writeoff",
                reason=f"{reason} — اعتماد: {approver}",
                unit_cost=change.wac_after,
            )
            product.cost_wac = change.wac_after
            batch.status = "writeoff"
            write_audit(
                session,
                actor=actor,
                action="inventory.writeoff",
                entity_type="batch",
                entity_uid=batch.uid,
                before={
                    "qty_on_hand": str(quantity),
                    "product_qty": str(change.qty_before),
                    "cost_wac": str(change.wac_before),
                },
                after={
                    "qty_on_hand": "0",
                    "product_qty": str(product.on_hand_base),
                    "cost_wac": str(product.cost_wac),
                    "movement_unit_cost": str(change.wac_after),
                    "wac": wac_audit_entry(change, product_id=product.id),
                },
                reason=f"{reason} — اعتماد: {approver}",
            )
            return movement.id

    def quarantine(self, actor: Actor, *, batch_id: int, reason: str) -> None:
        require(actor, INVENTORY_WRITEOFF)
        if not reason.strip():
            raise ValidationError("سبب الحجر مطلوب")
        with self._db.write_transaction() as session:
            batch = session.get(Batch, batch_id)
            if batch is None:
                raise NotFoundError("التشغيلة غير موجودة")
            if batch.status in {"writeoff"}:
                raise ValidationError("التشغيلة معدومة بالفعل")
            if batch.status == "quarantined":
                raise ValidationError("التشغيلة محجورة بالفعل")
            batch.status = "quarantined"
            write_audit(
                session,
                actor=actor,
                action="inventory.quarantine",
                entity_type="batch",
                entity_uid=batch.uid,
                after={"status": "quarantined"},
                reason=reason,
            )

    def movements(
        self,
        *,
        actor: Actor,
        product_id: int | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        limit: int = 1000,
    ) -> list[MovementRow]:
        require(actor, INVENTORY_READ)
        show_cost = actor.can(REPORTS_COST)
        with self._db.read() as session:
            query = (
                select(StockMovement, Product, Batch, User)
                .join(Product, Product.id == StockMovement.product_id)
                .join(Batch, Batch.id == StockMovement.batch_id)
                .outerjoin(User, User.id == StockMovement.user_id)
            )
            if product_id is not None:
                query = query.where(StockMovement.product_id == product_id)
            if date_from:
                query = query.where(StockMovement.business_date >= date_from)
            if date_to:
                query = query.where(StockMovement.business_date <= date_to)
            rows = session.execute(query.order_by(StockMovement.id.desc()).limit(limit)).all()
            return [
                MovementRow(
                    id=movement.id,
                    ts=movement.ts,
                    business_date=movement.business_date,
                    product_name=product.name_ar,
                    batch_no=batch.batch_no,
                    qty_delta=movement.qty_delta_base,
                    unit_cost=movement.unit_cost_base if show_cost else Money.zero(),
                    movement_type=movement.movement_type,
                    reference=f"{movement.ref_type}#{movement.ref_id or ''}",
                    reason=movement.reason,
                    user_name=user.full_name if user else "",
                )
                for movement, product, batch, user in rows
            ]

    def batch_candidates(
        self, session: Session, product_id: int, *, include_quarantined: bool = False
    ) -> list[BatchCandidate]:
        statuses = ["active"]
        if include_quarantined:
            statuses.append("quarantined")
        batches = session.scalars(
            select(Batch).where(Batch.product_id == product_id, Batch.status.in_(statuses))
        ).all()
        return [
            BatchCandidate(
                batch_id=batch.id,
                expiry_date=date.fromisoformat(batch.expiry_date) if batch.expiry_date else None,
                received_at=batch.received_at,
                quantity=batch.qty_on_hand_base,
                status=batch.status,
                batch_no=batch.batch_no,
            )
            for batch in batches
        ]

    def integrity_check(self, *, actor: Actor) -> tuple[bool, str]:
        require(actor, INVENTORY_READ)
        with self._db.read() as session:
            issues: list[str] = []
            products = session.scalars(select(Product)).all()
            for product in products:
                batch_total = session.scalar(
                    select(func.coalesce(func.sum(Batch.qty_on_hand_base), 0)).where(
                        Batch.product_id == product.id
                    )
                )
                movement_total = session.scalar(
                    select(func.coalesce(func.sum(StockMovement.qty_delta_base), 0)).where(
                        StockMovement.product_id == product.id
                    )
                )
                # SUM over the integer storage column may or may not run the
                # TypeDecorator result processor depending on SQLAlchemy's
                # expression typing; the helper accepts either form.
                batch_qty = quantity_from_sum(batch_total)
                movement_qty = quantity_from_sum(movement_total)
                if batch_qty != product.on_hand_base:
                    issues.append(
                        f"{product.name_ar}: رصيد الصنف {product.on_hand_base} "
                        f"≠ مجموع التشغيلات {batch_qty}"
                    )
                if movement_qty != product.on_hand_base:
                    issues.append(
                        f"{product.name_ar}: رصيد الصنف {product.on_hand_base} "
                        f"≠ مجموع الحركات {movement_qty}"
                    )
            negative = session.scalars(
                select(Batch).where(
                    Batch.qty_on_hand_base < Quantity.zero(), Batch.status != "shortage"
                )
            ).all()
            for batch in negative:
                issues.append(f"تشغيلة سالبة غير مسموحة: {batch.id}")
            if issues:
                return False, "فشل فحص الاتساق:\n" + "\n".join(issues[:50])
            return True, "المخزون متسق: الأرصدة تطابق التشغيلات والحركات."

    def total_stock_value(self, actor: Actor) -> Money:
        require(actor, REPORTS_COST)
        with self._db.read() as session:
            total = Decimal(0)
            for product in session.scalars(select(Product)).all():
                total += product.on_hand_base.amount * product.cost_wac.amount
            return Money.rounded(total, places=4)
