"""Physical stocktake: frozen snapshot, blind counting, review and atomic posting.

The service owns every rule that protects stock while a session is open:

* the expected quantity is frozen when the session is created;
* a blind session hides it until an authorised reviewer starts the review;
* uncounted lines are never treated as zero;
* posting is all-or-nothing and refused when any counted batch moved since the
  snapshot;
* gains are refused on expired, quarantined, recalled or written-off batches;
* variance values and gain/loss movements use the product's current WAC at
  posting; historical documents and batch costs are never rewritten.

Permissions are enforced here, not in the UI.
"""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass
from datetime import date
from typing import Any

from sqlalchemy import ColumnElement, case, func, or_, select
from sqlalchemy.orm import Session

from pharmadesk.application.audit import write_audit
from pharmadesk.application.clock_guard import ClockGuard
from pharmadesk.application.dto import (
    StocktakeAttemptRow,
    StocktakeConflictRow,
    StocktakeCountResult,
    StocktakeLineRow,
    StocktakePostResult,
    StocktakeScanMatch,
    StocktakeScanTarget,
    StocktakeSessionDetail,
    StocktakeSessionRow,
)
from pharmadesk.application.errors import ConflictError, NotFoundError, ValidationError
from pharmadesk.application.ids import new_uid
from pharmadesk.application.permissions import (
    INVENTORY_READ,
    INVENTORY_STOCKTAKE,
    INVENTORY_STOCKTAKE_CANCEL,
    INVENTORY_STOCKTAKE_POST,
    REPORTS_COST,
    REPORTS_VIEW,
    Actor,
    PermissionDeniedError,
    require,
    require_any,
)
from pharmadesk.application.sql_utils import money_from_sum, storage_int
from pharmadesk.application.stock_ops import apply_stock_delta, wac_audit_entry
from pharmadesk.domain.barcode import Barcode, BarcodeError, parse_barcode
from pharmadesk.domain.clock import Clock, SystemClock
from pharmadesk.domain.inventory import is_expired
from pharmadesk.domain.money import Money
from pharmadesk.domain.pricing import convert_to_base_quantity
from pharmadesk.domain.quantity import Quantity
from pharmadesk.domain.stocktake import (
    REASON_LABELS,
    check_counted_quantity,
    is_valid_reason,
    reason_label,
    reason_requires_note,
    variance,
    variance_value,
)
from pharmadesk.domain.wac import wac_after_addition, wac_after_decrement
from pharmadesk.infrastructure.persistence.models import (
    Barcode as BarcodeRow,
)
from pharmadesk.infrastructure.persistence.models import (
    Batch,
    Category,
    Manufacturer,
    Product,
    ProductUnit,
    StockMovement,
    StocktakeCount,
    StocktakeLine,
    StocktakeSession,
    User,
)
from pharmadesk.infrastructure.persistence.session import (
    Database,
    next_sequence,
    utc_now_iso,
)

STATUS_COUNTING = "counting"
STATUS_REVIEW = "review"
STATUS_POSTED = "posted"
STATUS_CANCELLED = "cancelled"

SCOPE_ALL = "all"
SCOPE_CATEGORY = "category"
SCOPE_MANUFACTURER = "manufacturer"

SCOPE_TYPES = (SCOPE_ALL, SCOPE_CATEGORY, SCOPE_MANUFACTURER)
OPEN_STATUSES = (STATUS_COUNTING, STATUS_REVIEW)
_UNSAFE_GAIN_STATUSES = frozenset({"expired", "writeoff", "destroyed", "quarantined", "recalled"})
MAX_SESSIONS = 500


class StocktakeConflictError(ConflictError):
    """The session cannot be posted because balances moved after the snapshot."""

    code = "stocktake_conflict"

    def __init__(self, message_ar: str, conflicts: tuple[StocktakeConflictRow, ...]) -> None:
        self.conflicts = conflicts
        super().__init__(message_ar, code="stocktake_conflict")


@dataclass(frozen=True, slots=True)
class _Scope:
    scope_type: str
    scope_value: str


def _batch_expired(batch: Batch, today: date) -> bool:
    if not batch.expiry_date:
        return False
    try:
        return is_expired(date.fromisoformat(batch.expiry_date), today)
    except ValueError:
        return False


def _qty_text(value: Quantity) -> str:
    text = f"{value.amount:.3f}"
    return text.rstrip("0").rstrip(".") or "0"


def _money_text(value: Money) -> str:
    return f"{value.amount:,.2f}"


class StocktakeService:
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

    # ---------------------------------------------------------------- helpers
    def _check_clock(self, session: Session, actor: Actor, operation: str) -> None:
        if self._clock_guard is not None:
            self._clock_guard.check(session, actor=actor, operation=operation)

    @staticmethod
    def _require_read(actor: Actor) -> None:
        require_any(actor, (INVENTORY_READ, REPORTS_VIEW))

    @staticmethod
    def _scope(scope_type: str, scope_value: str) -> _Scope:
        if scope_type not in SCOPE_TYPES:
            raise ValidationError("نطاق الجرد غير معروف")
        value = scope_value.strip()
        if scope_type == SCOPE_ALL:
            if value:
                raise ValidationError("نطاق «الكل» لا يقبل قيمة")
            return _Scope(scope_type, "")
        try:
            int(value)
        except ValueError as exc:
            raise ValidationError("معرّف نطاق الجرد غير صالح") from exc
        return _Scope(scope_type, value)

    @staticmethod
    def _scope_clauses(scope: _Scope) -> list[ColumnElement[bool]]:
        clauses: list[ColumnElement[bool]] = [
            or_(
                Batch.qty_on_hand_base != Quantity.zero(),
                Batch.status == "shortage",
            )
        ]
        if scope.scope_type == SCOPE_CATEGORY:
            clauses.append(Product.category_id == int(scope.scope_value))
        elif scope.scope_type == SCOPE_MANUFACTURER:
            clauses.append(Product.manufacturer_id == int(scope.scope_value))
        return clauses

    @classmethod
    def _snapshot_rows(cls, session: Session, scope: _Scope) -> list[tuple[Batch, Product]]:
        query = (
            select(Batch, Product)
            .join(Product, Product.id == Batch.product_id)
            .where(*cls._scope_clauses(scope))
        )
        return list(session.execute(query.order_by(Batch.id)).all())

    def preview_scope(
        self,
        actor: Actor,
        *,
        scope_type: str = SCOPE_ALL,
        scope_value: str = "",
    ) -> int:
        """Count batches that a snapshot would include, without loading them."""
        require(actor, INVENTORY_STOCKTAKE)
        scope = self._scope(scope_type, scope_value)
        with self._db.read() as session:
            self._ensure_scope_exists(session, scope)
            total = session.scalar(
                select(func.count(Batch.id))
                .join(Product, Product.id == Batch.product_id)
                .where(*self._scope_clauses(scope))
            )
        return int(total or 0)

    @staticmethod
    def _ensure_scope_exists(session: Session, scope: _Scope) -> None:
        if scope.scope_type == SCOPE_CATEGORY:
            if session.get(Category, int(scope.scope_value)) is None:
                raise NotFoundError("التصنيف المحدد غير موجود")
        elif (
            scope.scope_type == SCOPE_MANUFACTURER
            and session.get(Manufacturer, int(scope.scope_value)) is None
        ):
            raise NotFoundError("المصنّع المحدد غير موجود")

    @staticmethod
    def _load_session(session: Session, session_id: int) -> StocktakeSession:
        row = session.get(StocktakeSession, session_id)
        if row is None:
            raise NotFoundError("جلسة الجرد غير موجودة")
        return row

    @staticmethod
    def _line_for_batch(session: Session, session_id: int, batch_id: int) -> StocktakeLine:
        line = session.scalar(
            select(StocktakeLine).where(
                StocktakeLine.session_id == session_id,
                StocktakeLine.batch_id == batch_id,
            )
        )
        if line is None:
            raise NotFoundError("التشغيلة ليست ضمن نطاق جلسة الجرد")
        return line

    @staticmethod
    def _user_names(session: Session, ids: set[int]) -> dict[int, str]:
        if not ids:
            return {}
        rows = session.execute(select(User.id, User.full_name).where(User.id.in_(ids))).all()
        return {user_id: name for user_id, name in rows}

    @staticmethod
    def _barcode_map(session: Session, product_ids: set[int]) -> dict[int, str]:
        if not product_ids:
            return {}
        rows = session.execute(
            select(BarcodeRow.product_id, BarcodeRow.barcode, BarcodeRow.is_primary)
            .where(BarcodeRow.product_id.in_(product_ids))
            .order_by(BarcodeRow.is_primary.desc(), BarcodeRow.id)
        ).all()
        result: dict[int, str] = {}
        for product_id, barcode, _primary in rows:
            result.setdefault(product_id, barcode)
        return result

    # ------------------------------------------------------------------ write
    def create_session(
        self,
        actor: Actor,
        *,
        scope_type: str = SCOPE_ALL,
        scope_value: str = "",
        is_blind: bool = True,
        notes: str = "",
    ) -> int:
        """Freeze the expected balance and open a counting session."""
        require(actor, INVENTORY_STOCKTAKE)
        scope = self._scope(scope_type, scope_value)
        with self._db.transaction() as session:
            self._ensure_scope_exists(session, scope)
            snapshot = self._snapshot_rows(session, scope)
            if not snapshot:
                raise ValidationError("لا توجد تشغيلات بها رصيد في نطاق الجرد المحدد")
            now = utc_now_iso(self._clock)
            doc_no = next_sequence(session, "STK")
            snapshot_movement_id = int(
                session.scalar(select(func.coalesce(func.max(StockMovement.id), 0))) or 0
            )
            row = StocktakeSession(
                uid=new_uid(),
                doc_no=doc_no,
                status=STATUS_COUNTING,
                scope_type=scope.scope_type,
                scope_value=scope.scope_value,
                is_blind=is_blind,
                business_date=self._clock.today().isoformat(),
                snapshot_at=now,
                snapshot_movement_id=snapshot_movement_id,
                started_by=actor.user_id,
                cancel_reason="",
                notes=notes.strip(),
                created_at=now,
            )
            session.add(row)
            session.flush()
            session.add_all(
                [
                    StocktakeLine(
                        session_id=row.id,
                        product_id=product.id,
                        batch_id=batch.id,
                        expected_qty_base=batch.qty_on_hand_base,
                        counted_qty_base=None,
                        variance_qty_base=None,
                        unit_cost_base=batch.unit_cost_base,
                        variance_value=None,
                        reason_code=None,
                        notes="",
                        counted_at=None,
                        counted_by=None,
                        created_at=now,
                    )
                    for batch, product in snapshot
                ]
            )
            write_audit(
                session,
                actor=actor,
                action="stocktake.create",
                entity_type="stocktake",
                entity_uid=row.uid,
                after={
                    "doc_no": doc_no,
                    "status": STATUS_COUNTING,
                    "scope_type": scope.scope_type,
                    "scope_value": scope.scope_value,
                    "is_blind": is_blind,
                    "line_count": len(snapshot),
                    "snapshot_at": now,
                },
                reason=notes.strip(),
            )
            return row.id

    def count(
        self,
        actor: Actor,
        session_id: int,
        *,
        batch_id: int,
        quantity: Quantity,
        notes: str = "",
        reason_code: str | None = None,
    ) -> StocktakeCountResult:
        """Record one manual count (or re-count) in base units."""
        require(actor, INVENTORY_STOCKTAKE)
        try:
            check_counted_quantity(quantity)
        except ValueError as exc:
            raise ValidationError("الكمية المعدودة لا تكون سالبة") from exc
        with self._db.transaction() as session:
            row = self._load_session(session, session_id)
            if row.status != STATUS_COUNTING:
                raise ValidationError("لا يمكن العد إلا في جلسة ما زالت قيد العد")
            line = self._line_for_batch(session, session_id, batch_id)
            return self._count_in_session(
                session,
                actor,
                row,
                line,
                quantity,
                notes=notes,
                reason_code=reason_code,
            )

    def count_by_scan(
        self,
        actor: Actor,
        session_id: int,
        *,
        raw: str,
        quantity: Quantity,
        unit_id: int | None = None,
        notes: str = "",
        reason_code: str | None = None,
    ) -> StocktakeCountResult:
        """Resolve a product or GS1 barcode to one batch, then record a count.

        GS1 is used only to identify the batch already present in the snapshot;
        it never creates a batch and never claims regulatory tracking.
        """
        require(actor, INVENTORY_STOCKTAKE)
        try:
            check_counted_quantity(quantity)
        except ValueError as exc:
            raise ValidationError("الكمية المعدودة لا تكون سالبة") from exc
        try:
            barcode = parse_barcode(raw)
        except BarcodeError as exc:
            raise ValidationError(f"باركود غير صالح: {exc}") from exc
        with self._db.transaction() as session:
            row = self._load_session(session, session_id)
            if row.status != STATUS_COUNTING:
                raise ValidationError("لا يمكن العد إلا في جلسة ما زالت قيد العد")
            line = self._resolve_scan(session, row, barcode)
            qty_base = quantity
            if unit_id is not None:
                unit = session.get(ProductUnit, unit_id)
                if unit is None or unit.product_id != line.product_id:
                    raise ValidationError("وحدة العد لا تنتمي لهذا الصنف")
                qty_base = convert_to_base_quantity(quantity, unit.factor_to_base)
            return self._count_in_session(
                session,
                actor,
                row,
                line,
                qty_base,
                notes=notes,
                reason_code=reason_code,
            )

    def set_line_reason(
        self,
        actor: Actor,
        session_id: int,
        *,
        batch_id: int,
        reason_code: str,
        note: str = "",
    ) -> None:
        """Assign the variance reason during review (never during blind counting)."""
        require(actor, INVENTORY_STOCKTAKE_POST)
        if not is_valid_reason(reason_code):
            raise ValidationError("سبب الفرق غير معروف")
        with self._db.transaction() as session:
            row = self._load_session(session, session_id)
            if row.status != STATUS_REVIEW:
                raise ValidationError("تُسند أسباب الفروق في مرحلة المراجعة فقط")
            line = self._line_for_batch(session, session_id, batch_id)
            merged_note = note.strip() or line.notes
            if reason_requires_note(reason_code) and not merged_note:
                raise ValidationError("سبب «أخرى» يتطلب ملاحظة توضيحية")
            write_audit(
                session,
                actor=actor,
                action="stocktake.reason",
                entity_type="stocktake_line",
                entity_uid=row.uid,
                before={"batch_id": batch_id, "reason_code": line.reason_code},
                after={"batch_id": batch_id, "reason_code": reason_code},
                reason=merged_note or reason_label(reason_code),
            )
            line.reason_code = reason_code
            line.notes = merged_note

    def recount_line(
        self,
        actor: Actor,
        session_id: int,
        *,
        batch_id: int,
        quantity: Quantity,
        notes: str = "",
    ) -> StocktakeCountResult:
        """Authorised reviewer re-counts one line; state and attempts are kept."""
        require(actor, INVENTORY_STOCKTAKE_POST)
        try:
            check_counted_quantity(quantity)
        except ValueError as exc:
            raise ValidationError("الكمية المعدودة لا تكون سالبة") from exc
        with self._db.transaction() as session:
            row = self._load_session(session, session_id)
            if row.status not in OPEN_STATUSES:
                raise ValidationError("لا يمكن إعادة العد في جلسة مرحّلة أو ملغاة")
            line = self._line_for_batch(session, session_id, batch_id)
            return self._count_in_session(
                session,
                actor,
                row,
                line,
                quantity,
                notes=notes,
                reason_code=None,
            )

    def start_review(self, actor: Actor, session_id: int) -> None:
        """Close counting and expose expected values to the authorised reviewer."""
        require(actor, INVENTORY_STOCKTAKE_POST)
        with self._db.transaction() as session:
            row = self._load_session(session, session_id)
            if row.status == STATUS_REVIEW:
                return
            if row.status != STATUS_COUNTING:
                raise ValidationError("لا يمكن بدء المراجعة في حالة الجلسة الحالية")
            now = utc_now_iso(self._clock)
            row.status = STATUS_REVIEW
            row.reviewed_at = now
            row.reviewed_by = actor.user_id
            write_audit(
                session,
                actor=actor,
                action="stocktake.review",
                entity_type="stocktake",
                entity_uid=row.uid,
                before={"status": STATUS_COUNTING},
                after={"status": STATUS_REVIEW, "reviewed_at": now},
                reason="بدء مراجعة فروق الجرد",
            )

    def post(self, actor: Actor, session_id: int) -> StocktakePostResult:
        """Post every variance in one transaction, or nothing at all."""
        require(actor, INVENTORY_STOCKTAKE_POST)
        with self._db.write_transaction() as session:
            row = self._load_session(session, session_id)
            if row.status == STATUS_POSTED:
                raise ConflictError("تم ترحيل جلسة الجرد بالفعل", code="already_posted")
            if row.status == STATUS_CANCELLED:
                raise ValidationError("جلسة الجرد ملغاة ولا يمكن ترحيلها")
            if row.status != STATUS_REVIEW:
                raise ValidationError("يجب بدء المراجعة قبل ترحيل الجرد")

            lines = list(
                session.scalars(
                    select(StocktakeLine)
                    .where(StocktakeLine.session_id == session_id)
                    .order_by(StocktakeLine.id)
                ).all()
            )
            counted = [line for line in lines if line.counted_qty_base is not None]
            if not counted:
                raise ValidationError("لا توجد بنود معدودة لترحيلها")

            products = {
                product.id: product
                for product in session.scalars(
                    select(Product).where(Product.id.in_({line.product_id for line in counted}))
                ).all()
            }
            batches = {
                batch.id: batch
                for batch in session.scalars(
                    select(Batch).where(Batch.id.in_({line.batch_id for line in counted}))
                ).all()
            }

            self._validate_reasons(counted, products)
            conflicts = self._find_conflicts(session, row, counted, products, batches)
            if conflicts:
                raise StocktakeConflictError(
                    f"تغيّر رصيد {len(conflicts)} تشغيلة بعد أخذ لقطة الجرد. "
                    "لم يُرحّل أي فرق؛ راجع التعارضات ثم ألغِ الجلسة وابدأ جردًا جديدًا.",
                    tuple(conflicts),
                )

            gains = [
                line
                for line in counted
                if line.variance_qty_base is not None and line.variance_qty_base > Quantity.zero()
            ]
            if gains:
                # Clock integrity is enforced exactly like a manual stock increase.
                self._check_clock(session, actor, "inventory.stocktake.increase")

            today = self._clock.today()
            movements = 0
            gain_value = Money.zero()
            loss_value = Money.zero()
            gain_lines = 0
            loss_lines = 0
            wac_changes: list[dict[str, Any]] = []
            for line in counted:
                delta = line.variance_qty_base or Quantity.zero()
                batch = batches[line.batch_id]
                product = products[line.product_id]
                if delta.is_zero():
                    line.unit_cost_base = product.cost_wac
                    line.variance_value = Money.zero()
                    continue
                if delta > Quantity.zero():
                    if batch.status in _UNSAFE_GAIN_STATUSES or _batch_expired(batch, today):
                        raise ValidationError(
                            "لا يمكن زيادة رصيد تشغيلة منتهية أو محجورة أو مستدعاة "
                            f"أو معدومة: {batch.batch_no}"
                        )
                    change = wac_after_addition(
                        qty_before=product.on_hand_base,
                        wac_before=product.cost_wac,
                        added_qty=delta,
                        unit_cost=product.cost_wac,
                    )
                else:
                    if batch.qty_on_hand_base + delta < Quantity.zero():
                        raise ValidationError(
                            f"العجز في التشغيلة {batch.batch_no} يؤدي إلى رصيد سالب"
                        )
                    change = wac_after_decrement(
                        qty_before=product.on_hand_base,
                        wac_before=product.cost_wac,
                        removed_qty=-delta,
                    )
                apply_stock_delta(
                    session,
                    product=product,
                    batch=batch,
                    delta=delta,
                    movement_type=(
                        "stocktake_gain" if delta > Quantity.zero() else "stocktake_loss"
                    ),
                    actor_id=actor.user_id,
                    business_date=today.isoformat(),
                    ref_type="stocktake",
                    ref_id=row.id,
                    reason=self._movement_reason(line),
                    unit_cost=change.wac_after,
                )
                product.cost_wac = change.wac_after
                value = variance_value(delta, change.wac_after)
                line.unit_cost_base = change.wac_after
                line.variance_value = value
                wac_changes.append(wac_audit_entry(change, product_id=product.id))
                movements += 1
                if delta > Quantity.zero():
                    gain_lines += 1
                    gain_value += value
                else:
                    loss_lines += 1
                    loss_value += value

            now = utc_now_iso(self._clock)
            row.status = STATUS_POSTED
            row.posted_at = now
            row.posted_by = actor.user_id
            write_audit(
                session,
                actor=actor,
                action="stocktake.post",
                entity_type="stocktake",
                entity_uid=row.uid,
                before={"status": STATUS_REVIEW},
                after={
                    "status": STATUS_POSTED,
                    "posted_at": now,
                    "movements": movements,
                    "gain_lines": gain_lines,
                    "loss_lines": loss_lines,
                    "gain_value": str(gain_value),
                    "loss_value": str(loss_value),
                    "wac_changes": wac_changes,
                },
                reason="ترحيل فروق الجرد في معاملة واحدة",
            )
            return StocktakePostResult(
                session_id=row.id,
                doc_no=row.doc_no,
                movements=movements,
                gain_lines=gain_lines,
                loss_lines=loss_lines,
                gain_value=gain_value,
                loss_value=loss_value,
                posted_at=now,
            )

    def cancel(self, actor: Actor, session_id: int, *, reason: str) -> None:
        """Cancel before posting; no stock quantity changes."""
        require(actor, INVENTORY_STOCKTAKE_CANCEL)
        if not reason.strip():
            raise ValidationError("سبب إلغاء الجلسة مطلوب")
        with self._db.transaction() as session:
            row = self._load_session(session, session_id)
            if row.status == STATUS_POSTED:
                raise ValidationError("لا يمكن إلغاء جلسة مرحّلة")
            if row.status == STATUS_CANCELLED:
                raise ValidationError("جلسة الجرد ملغاة بالفعل")
            now = utc_now_iso(self._clock)
            previous = row.status
            row.status = STATUS_CANCELLED
            row.cancelled_at = now
            row.cancelled_by = actor.user_id
            row.cancel_reason = reason.strip()
            write_audit(
                session,
                actor=actor,
                action="stocktake.cancel",
                entity_type="stocktake",
                entity_uid=row.uid,
                before={"status": previous},
                after={"status": STATUS_CANCELLED, "cancelled_at": now},
                reason=reason.strip(),
            )

    # ------------------------------------------------------------------- read
    def list_sessions(
        self,
        actor: Actor,
        *,
        status: str | None = None,
        text: str = "",
        date_from: str = "",
        date_to: str = "",
        started_by: int | None = None,
        limit: int = 100,
    ) -> list[StocktakeSessionRow]:
        self._require_read(actor)
        show_cost = actor.can(REPORTS_COST)
        can_review = actor.can(INVENTORY_STOCKTAKE_POST)
        with self._db.read() as session:
            query = select(StocktakeSession)
            if status is not None:
                if status not in {
                    STATUS_COUNTING,
                    STATUS_REVIEW,
                    STATUS_POSTED,
                    STATUS_CANCELLED,
                }:
                    raise ValidationError("حالة الجلسة غير معروفة")
                query = query.where(StocktakeSession.status == status)
            cleaned = text.strip()
            if cleaned:
                query = query.where(StocktakeSession.doc_no.like(f"%{cleaned}%"))
            if started_by is not None:
                query = query.where(StocktakeSession.started_by == started_by)
            for value in (date_from, date_to):
                if value:
                    try:
                        date.fromisoformat(value)
                    except ValueError as exc:
                        raise ValidationError("تاريخ مرشح الجرد غير صالح") from exc
            if date_from:
                query = query.where(func.substr(StocktakeSession.created_at, 1, 10) >= date_from)
            if date_to:
                query = query.where(func.substr(StocktakeSession.created_at, 1, 10) <= date_to)
            rows = list(
                session.scalars(
                    query.order_by(StocktakeSession.id.desc()).limit(
                        max(1, min(limit, MAX_SESSIONS))
                    )
                ).all()
            )
            if not rows:
                return []
            ids = [row.id for row in rows]
            aggregate_rows = session.execute(
                select(
                    StocktakeLine.session_id,
                    func.count(StocktakeLine.id),
                    func.count(StocktakeLine.counted_qty_base),
                    func.coalesce(
                        func.sum(
                            case(
                                (
                                    StocktakeLine.variance_qty_base != Quantity.zero(),
                                    1,
                                ),
                                else_=0,
                            )
                        ),
                        0,
                    ),
                    func.coalesce(
                        func.sum(
                            case(
                                (
                                    StocktakeLine.variance_value > Money.zero(),
                                    StocktakeLine.variance_value,
                                ),
                                else_=0,
                            )
                        ),
                        0,
                    ),
                    func.coalesce(
                        func.sum(
                            case(
                                (
                                    StocktakeLine.variance_value < Money.zero(),
                                    StocktakeLine.variance_value,
                                ),
                                else_=0,
                            )
                        ),
                        0,
                    ),
                    func.max(StocktakeLine.counted_at),
                )
                .where(StocktakeLine.session_id.in_(ids))
                .group_by(StocktakeLine.session_id)
            ).all()
            aggregates: dict[int, tuple[int, int, int, object, object, object]] = {
                storage_int(aggregate_session_id): (
                    storage_int(line_count),
                    storage_int(counted),
                    storage_int(variances),
                    gain,
                    loss,
                    last_count,
                )
                for (
                    aggregate_session_id,
                    line_count,
                    counted,
                    variances,
                    gain,
                    loss,
                    last_count,
                ) in aggregate_rows
            }
            names = self._user_names(
                session,
                {row.started_by for row in rows}
                | {row.posted_by for row in rows if row.posted_by is not None},
            )
            result: list[StocktakeSessionRow] = []
            for row in rows:
                line_count, counted, variances, gain, loss, last_count = aggregates.get(
                    row.id, (0, 0, 0, 0, 0, None)
                )
                gain_value = money_from_sum(gain) if show_cost else None
                loss_value = money_from_sum(loss) if show_cost else None
                visible = (
                    (not row.is_blind)
                    or row.status in {STATUS_POSTED, STATUS_CANCELLED}
                    or (row.status == STATUS_REVIEW and can_review)
                )
                activity: list[str] = [
                    value
                    for value in (
                        row.created_at,
                        row.reviewed_at,
                        row.posted_at,
                        row.cancelled_at,
                        last_count if isinstance(last_count, str) else None,
                    )
                    if value
                ]
                result.append(
                    StocktakeSessionRow(
                        id=row.id,
                        doc_no=row.doc_no,
                        status=row.status,
                        scope_type=row.scope_type,
                        scope_value=row.scope_value,
                        is_blind=row.is_blind,
                        business_date=row.business_date,
                        snapshot_at=row.snapshot_at,
                        started_by_name=names.get(row.started_by, ""),
                        line_count=int(line_count or 0),
                        counted_count=int(counted or 0),
                        variance_count=int(variances or 0) if visible else 0,
                        gain_value=gain_value if visible else None,
                        loss_value=loss_value if visible else None,
                        net_value=(
                            (gain_value + loss_value)
                            if visible and gain_value is not None and loss_value is not None
                            else None
                        ),
                        notes=row.notes,
                        created_at=row.created_at,
                        posted_at=row.posted_at,
                        cancelled_at=row.cancelled_at,
                        last_activity_at=max(activity) if activity else row.created_at,
                        started_by_id=row.started_by,
                    )
                )
            return result

    def get_session(self, actor: Actor, session_id: int) -> StocktakeSessionDetail:
        self._require_read(actor)
        show_cost = actor.can(REPORTS_COST)
        can_review = actor.can(INVENTORY_STOCKTAKE_POST)
        with self._db.read() as session:
            row = self._load_session(session, session_id)
            expected_visible = (
                (not row.is_blind)
                or row.status in {STATUS_POSTED, STATUS_CANCELLED}
                or (row.status == STATUS_REVIEW and can_review)
            )
            pairs = list(
                session.execute(
                    select(StocktakeLine, Product, Batch)
                    .join(Product, Product.id == StocktakeLine.product_id)
                    .join(Batch, Batch.id == StocktakeLine.batch_id)
                    .where(StocktakeLine.session_id == session_id)
                    .order_by(StocktakeLine.id)
                ).all()
            )
            attempt_counts = dict(
                session.execute(
                    select(StocktakeCount.line_id, func.count())
                    .where(StocktakeCount.session_id == session_id)
                    .group_by(StocktakeCount.line_id)
                ).all()
            )
            attempt_rows = list(
                session.execute(
                    select(StocktakeCount, StocktakeLine, Product, Batch)
                    .join(StocktakeLine, StocktakeLine.id == StocktakeCount.line_id)
                    .join(Product, Product.id == StocktakeLine.product_id)
                    .join(Batch, Batch.id == StocktakeCount.batch_id)
                    .where(StocktakeCount.session_id == session_id)
                    .order_by(StocktakeCount.line_id, StocktakeCount.attempt_no)
                ).all()
            )
            user_ids: set[int] = {row.started_by}
            for optional_id in (row.reviewed_by, row.posted_by):
                if optional_id is not None:
                    user_ids.add(optional_id)
            for line, _product, _batch in pairs:
                if line.counted_by is not None:
                    user_ids.add(line.counted_by)
            for attempt, _line, _product, _batch in attempt_rows:
                user_ids.add(attempt.counted_by)
            names = self._user_names(session, user_ids)
            barcodes = self._barcode_map(session, {product.id for _line, product, _batch in pairs})
            today = self._clock.today()
            lines = tuple(
                StocktakeLineRow(
                    id=line.id,
                    batch_id=batch.id,
                    product_id=product.id,
                    product_name=product.name_ar,
                    batch_no=batch.batch_no,
                    expiry_date=batch.expiry_date,
                    batch_status=batch.status,
                    expected_qty=line.expected_qty_base if expected_visible else None,
                    counted_qty=line.counted_qty_base,
                    variance_qty=line.variance_qty_base if expected_visible else None,
                    unit_cost=line.unit_cost_base if show_cost else None,
                    variance_value=(
                        line.variance_value if expected_visible and show_cost else None
                    ),
                    reason_code=line.reason_code,
                    notes=line.notes,
                    counted_at=line.counted_at,
                    counted_by_name=names.get(line.counted_by or 0, ""),
                    attempt_count=int(attempt_counts.get(line.id, 0)),
                    expired=_batch_expired(batch, today),
                    barcode=barcodes.get(product.id, ""),
                    base_unit_name=product.base_unit_name,
                )
                for line, product, batch in pairs
            )
            attempts = tuple(
                StocktakeAttemptRow(
                    line_id=line.id,
                    batch_id=batch.id,
                    product_name=product.name_ar,
                    batch_no=batch.batch_no,
                    attempt_no=attempt.attempt_no,
                    counted_qty=attempt.counted_qty_base,
                    previous_qty=attempt.previous_qty_base,
                    counted_by_name=names.get(attempt.counted_by, ""),
                    counted_at=attempt.counted_at,
                    notes=attempt.notes,
                )
                for attempt, line, product, batch in attempt_rows
            )
            counted_lines = [line for line in pairs if line[0].counted_qty_base is not None]
            gain_value = Money.zero()
            loss_value = Money.zero()
            for line, _product, _batch in pairs:
                if line.variance_value is None:
                    continue
                if line.variance_value > Money.zero():
                    gain_value += line.variance_value
                elif line.variance_value < Money.zero():
                    loss_value += line.variance_value
            conflicts: tuple[StocktakeConflictRow, ...] = ()
            if can_review and row.status == STATUS_REVIEW:
                products = {product.id: product for _line, product, _batch in pairs}
                batches = {batch.id: batch for _line, _product, batch in pairs}
                conflicts = tuple(
                    self._find_conflicts(
                        session, row, [line for line, _p, _b in counted_lines], products, batches
                    )
                )
            activity: list[str] = [
                value
                for value in (
                    row.created_at,
                    row.reviewed_at,
                    row.posted_at,
                    row.cancelled_at,
                    *(line.counted_at for line, _product, _batch in pairs),
                )
                if value
            ]
            return StocktakeSessionDetail(
                session=StocktakeSessionRow(
                    id=row.id,
                    doc_no=row.doc_no,
                    status=row.status,
                    scope_type=row.scope_type,
                    scope_value=row.scope_value,
                    is_blind=row.is_blind,
                    business_date=row.business_date,
                    snapshot_at=row.snapshot_at,
                    started_by_name=names.get(row.started_by, ""),
                    line_count=len(pairs),
                    counted_count=len(counted_lines),
                    variance_count=(
                        sum(
                            1
                            for line, _p, _b in pairs
                            if line.variance_qty_base is not None
                            and not line.variance_qty_base.is_zero()
                        )
                        if expected_visible
                        else 0
                    ),
                    gain_value=gain_value if expected_visible and show_cost else None,
                    loss_value=loss_value if expected_visible and show_cost else None,
                    net_value=(
                        (gain_value + loss_value) if expected_visible and show_cost else None
                    ),
                    notes=row.notes,
                    created_at=row.created_at,
                    posted_at=row.posted_at,
                    cancelled_at=row.cancelled_at,
                    last_activity_at=max(activity) if activity else row.created_at,
                    started_by_id=row.started_by,
                ),
                lines=lines,
                conflicts=conflicts,
                expected_visible=expected_visible,
                cost_visible=show_cost,
                attempts=attempts,
            )

    def conflicts(self, actor: Actor, session_id: int) -> list[StocktakeConflictRow]:
        """Return balance conflicts for the authorised reviewer."""
        require(actor, INVENTORY_STOCKTAKE_POST)
        with self._db.read() as session:
            row = self._load_session(session, session_id)
            if row.status not in OPEN_STATUSES:
                return []
            pairs = list(
                session.execute(
                    select(StocktakeLine, Product, Batch)
                    .join(Product, Product.id == StocktakeLine.product_id)
                    .join(Batch, Batch.id == StocktakeLine.batch_id)
                    .where(
                        StocktakeLine.session_id == session_id,
                        StocktakeLine.counted_qty_base.is_not(None),
                    )
                ).all()
            )
            products = {product.id: product for _line, product, _batch in pairs}
            batches = {batch.id: batch for _line, _product, batch in pairs}
            return self._find_conflicts(
                session, row, [line for line, _p, _b in pairs], products, batches
            )

    def reason_catalogue(self) -> dict[str, str]:
        """Expose the approved reason list to the UI without duplicating it."""
        return dict(REASON_LABELS)

    def export_csv(self, actor: Actor, session_id: int) -> str:
        """Render the review sheet as CSV, honouring the same visibility rules.

        Cost and variance value are only written for ``REPORTS_COST`` holders,
        and a blind count cannot be exported by a counter before the review
        starts.  The service decides, so no alternate UI path can leak.
        """
        detail = self.get_session(actor, session_id)
        if not detail.expected_visible:
            raise PermissionDeniedError("لا يمكن تصدير الجرد قبل بدء المراجعة")
        header = [
            "رقم الجلسة",
            "المنتج",
            "الباركود",
            "التشغيلة",
            "الصلاحية",
            "المتوقع",
            "المعدود",
            "الفرق",
            "السبب",
            "الملاحظات",
        ]
        if detail.cost_visible:
            header.append("قيمة الفرق")
        buffer = io.StringIO()
        writer = csv.writer(buffer, lineterminator="\r\n")
        writer.writerow(header)
        for line in detail.lines:
            row = [
                detail.session.doc_no,
                line.product_name,
                line.barcode,
                line.batch_no,
                line.expiry_date or "",
                _qty_text(line.expected_qty) if line.expected_qty is not None else "",
                _qty_text(line.counted_qty) if line.counted_qty is not None else "",
                _qty_text(line.variance_qty) if line.variance_qty is not None else "",
                reason_label(line.reason_code) if line.reason_code else "",
                line.notes,
            ]
            if detail.cost_visible:
                row.append(
                    _money_text(line.variance_value) if line.variance_value is not None else ""
                )
            writer.writerow(row)
        return buffer.getvalue()

    # --------------------------------------------------------------- internal
    def _count_in_session(
        self,
        session: Session,
        actor: Actor,
        row: StocktakeSession,
        line: StocktakeLine,
        quantity: Quantity,
        *,
        notes: str,
        reason_code: str | None,
    ) -> StocktakeCountResult:
        previous = line.counted_qty_base
        attempt_no = (
            session.scalar(
                select(func.coalesce(func.max(StocktakeCount.attempt_no), 0)).where(
                    StocktakeCount.line_id == line.id
                )
            )
            or 0
        ) + 1
        now = utc_now_iso(self._clock)
        product = session.get(Product, line.product_id)
        provisional_wac = product.cost_wac if product is not None else Money.zero()
        line.counted_qty_base = quantity
        line.variance_qty_base = variance(quantity, line.expected_qty_base)
        # Provisional display value; posting re-values at the WAC at that time.
        line.unit_cost_base = provisional_wac
        line.variance_value = variance_value(line.variance_qty_base, provisional_wac)
        line.counted_at = now
        line.counted_by = actor.user_id
        if notes.strip():
            line.notes = notes.strip()
        if reason_code is not None:
            if not is_valid_reason(reason_code):
                raise ValidationError("سبب الفرق غير معروف")
            line.reason_code = reason_code
        session.add(
            StocktakeCount(
                session_id=row.id,
                line_id=line.id,
                batch_id=line.batch_id,
                attempt_no=attempt_no,
                counted_qty_base=quantity,
                previous_qty_base=previous,
                counted_by=actor.user_id,
                counted_at=now,
                notes=notes.strip(),
            )
        )
        write_audit(
            session,
            actor=actor,
            action="stocktake.count" if previous is None else "stocktake.recount",
            entity_type="stocktake_line",
            entity_uid=row.uid,
            before={"counted_qty": str(previous) if previous is not None else None},
            after={
                "batch_id": line.batch_id,
                "counted_qty": str(quantity),
                "attempt_no": attempt_no,
            },
            reason=notes.strip() or f"عدّ {product.name_ar if product else line.product_id}",
        )
        return StocktakeCountResult(
            line_id=line.id,
            batch_id=line.batch_id,
            product_name=product.name_ar if product else "",
            batch_no=line_batch_no(session, line.batch_id),
            counted_qty=quantity,
            previous_qty=previous,
            attempt_no=attempt_no,
        )

    @staticmethod
    def _scan_candidates(
        session: Session, row: StocktakeSession, barcode: Barcode
    ) -> tuple[Product, list[tuple[StocktakeLine, Batch]]]:
        product_ids = set(
            session.scalars(
                select(BarcodeRow.product_id).where(BarcodeRow.barcode.in_(barcode.lookup_keys))
            ).all()
        )
        if not product_ids:
            raise NotFoundError("لا يوجد صنف مسجل بهذا الباركود")
        if len(product_ids) > 1:
            raise ValidationError("الباركود مرتبط بأكثر من صنف؛ استخدم باركودًا أدق")
        product = session.get(Product, next(iter(product_ids)))
        if product is None:
            raise NotFoundError("الصنف غير موجود")
        pairs = [
            (line, batch)
            for line, batch in session.execute(
                select(StocktakeLine, Batch)
                .join(Batch, Batch.id == StocktakeLine.batch_id)
                .where(
                    StocktakeLine.session_id == row.id,
                    StocktakeLine.product_id == product.id,
                )
                .order_by(Batch.id)
            ).all()
        ]
        if not pairs:
            raise NotFoundError("الصنف ليس ضمن نطاق جلسة الجرد")
        if barcode.is_gs1 and (barcode.batch_no or barcode.expiry_date):
            matched = [
                (line, batch)
                for line, batch in pairs
                if (not barcode.batch_no or batch.batch_no == barcode.batch_no)
                and (
                    not barcode.expiry_date or batch.expiry_date == barcode.expiry_date.isoformat()
                )
            ]
            if not matched:
                raise ValidationError(
                    "بيانات التشغيلة أو الصلاحية في الباركود لا تطابق أي تشغيلة في الجلسة"
                )
            return product, matched
        return product, pairs

    @staticmethod
    def _resolve_scan(session: Session, row: StocktakeSession, barcode: Barcode) -> StocktakeLine:
        _product, matches = StocktakeService._scan_candidates(session, row, barcode)
        if len(matches) > 1:
            raise ValidationError(
                "الصنف له أكثر من تشغيلة في الجلسة. امسح باركود التشغيلة أو اخترها يدويًا"
            )
        return matches[0][0]

    def resolve_scan(self, actor: Actor, session_id: int, *, raw: str) -> StocktakeScanTarget:
        """Resolve a barcode to its session line **without** recording a count."""
        require(actor, INVENTORY_STOCKTAKE)
        try:
            barcode = parse_barcode(raw)
        except BarcodeError as exc:
            raise ValidationError(f"باركود غير صالح: {exc}") from exc
        with self._db.read() as session:
            row = self._load_session(session, session_id)
            if row.status != STATUS_COUNTING:
                raise ValidationError("لا يمكن مسح الأصناف إلا في جلسة ما زالت قيد العد")
            product, matches = self._scan_candidates(session, row, barcode)
            return StocktakeScanTarget(
                product_id=product.id,
                product_name=product.name_ar,
                matches=tuple(
                    StocktakeScanMatch(
                        line_id=line.id,
                        batch_id=batch.id,
                        batch_no=batch.batch_no,
                        expiry_date=batch.expiry_date,
                    )
                    for line, batch in matches
                ),
                selected_batch_id=matches[0][1].id if len(matches) == 1 else None,
            )

    @staticmethod
    def _validate_reasons(counted: list[StocktakeLine], products: dict[int, Product]) -> None:
        for line in counted:
            delta = line.variance_qty_base
            if delta is None or delta.is_zero():
                continue
            name = products[line.product_id].name_ar
            if not line.reason_code:
                raise ValidationError(f"سبب الفرق مطلوب للصنف: {name}")
            if not is_valid_reason(line.reason_code):
                raise ValidationError(f"سبب الفرق غير معروف للصنف: {name}")
            if reason_requires_note(line.reason_code) and not line.notes.strip():
                raise ValidationError(f"سبب «أخرى» يتطلب ملاحظة للصنف: {name}")

    @staticmethod
    def _movement_reason(line: StocktakeLine) -> str:
        label = reason_label(line.reason_code or "")
        if line.notes.strip():
            return f"فرق جرد — {label} — {line.notes.strip()}"
        return f"فرق جرد — {label}"

    @staticmethod
    def _find_conflicts(
        session: Session,
        row: StocktakeSession,
        counted: list[StocktakeLine],
        products: dict[int, Product],
        batches: dict[int, Batch],
    ) -> list[StocktakeConflictRow]:
        conflicts: list[StocktakeConflictRow] = []
        for line in counted:
            batch = batches.get(line.batch_id)
            if batch is None:
                continue
            counted_qty = line.counted_qty_base
            if counted_qty is None:
                continue
            # A net-unchanged balance can still hide a sale plus a return; the
            # movement watermark below catches that case as well.
            last = session.scalar(
                select(StockMovement)
                .where(
                    StockMovement.batch_id == batch.id,
                    StockMovement.id > row.snapshot_movement_id,
                )
                .order_by(StockMovement.id.desc())
                .limit(1)
            )
            if last is None and batch.qty_on_hand_base == line.expected_qty_base:
                continue
            movement_text = (
                f"{last.movement_type} #{last.id} ({last.qty_delta_base})"
                if last is not None
                else "تغيّر رصيد بدون حركة مسجلة"
            )
            conflicts.append(
                StocktakeConflictRow(
                    line_id=line.id,
                    product_name=products[line.product_id].name_ar,
                    batch_no=batch.batch_no,
                    expected_qty=line.expected_qty_base,
                    current_qty=batch.qty_on_hand_base,
                    counted_qty=counted_qty,
                    variance_qty=line.variance_qty_base or Quantity.zero(),
                    last_movement=movement_text,
                )
            )
        return conflicts


def line_batch_no(session: Session, batch_id: int) -> str:
    batch = session.get(Batch, batch_id)
    return batch.batch_no if batch is not None else ""


__all__ = [
    "MAX_SESSIONS",
    "OPEN_STATUSES",
    "SCOPE_ALL",
    "SCOPE_CATEGORY",
    "SCOPE_MANUFACTURER",
    "STATUS_CANCELLED",
    "STATUS_COUNTING",
    "STATUS_POSTED",
    "STATUS_REVIEW",
    "StocktakeConflictError",
    "StocktakeService",
]
