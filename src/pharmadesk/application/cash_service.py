"""Cashbox shifts, cash movements, expenses and Z-report reconciliation."""

from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from pharmadesk.application.audit import write_audit
from pharmadesk.application.clock_guard import ClockGuard
from pharmadesk.application.dto import CashMovementRow, ExpenseRow, ShiftRow, ShiftSummary
from pharmadesk.application.errors import ConflictError, NotFoundError, ValidationError
from pharmadesk.application.ids import new_uid
from pharmadesk.application.permissions import (
    CASH_EXPENSE,
    CASH_MOVEMENT,
    CASH_READ,
    SHIFT_CLOSE,
    SHIFT_OPEN,
    Actor,
    require,
)
from pharmadesk.application.sql_utils import money_from_sum, storage_int
from pharmadesk.domain.clock import Clock, SystemClock
from pharmadesk.domain.money import Money
from pharmadesk.infrastructure.persistence.models import (
    Cashbox,
    CashMovement,
    CustomerLedger,
    CustomerPayment,
    Expense,
    Payment,
    Sale,
    Shift,
    User,
)
from pharmadesk.infrastructure.persistence.session import Database, utc_now_iso


def open_shift(session: Session) -> Shift | None:
    return session.scalar(select(Shift).where(Shift.status == "open").order_by(Shift.id.desc()))


def record_cash_movement(
    session: Session,
    *,
    actor: Actor,
    shift_id: int,
    direction: str,
    amount: Money,
    category: str,
    ref_type: str = "",
    ref_id: int | None = None,
    notes: str = "",
) -> CashMovement:
    if direction not in {"in", "out"}:
        raise ValidationError("اتجاه الحركة النقدية غير صالح")
    if amount <= Money.zero():
        raise ValidationError("المبلغ يجب أن يكون أكبر من صفر")
    movement = CashMovement(
        uid=new_uid(),
        shift_id=shift_id,
        direction=direction,
        amount=amount,
        category=category,
        ref_type=ref_type,
        ref_id=ref_id,
        user_id=actor.user_id,
        ts=utc_now_iso(),
        notes=notes,
    )
    session.add(movement)
    session.flush()
    return movement


def expected_cash(session: Session, shift: Shift) -> Money:
    cash_in = session.scalar(
        select(func.coalesce(func.sum(CashMovement.amount), 0)).where(
            CashMovement.shift_id == shift.id,
            CashMovement.direction == "in",
        )
    )
    cash_out = session.scalar(
        select(func.coalesce(func.sum(CashMovement.amount), 0)).where(
            CashMovement.shift_id == shift.id,
            CashMovement.direction == "out",
        )
    )
    return Money.from_storage(
        shift.opening_float.to_storage() + storage_int(cash_in) - storage_int(cash_out)
    )


class CashService:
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

    def open_shift(self, actor: Actor, *, opening_float: Money) -> int:
        require(actor, SHIFT_OPEN)
        if opening_float < Money.zero():
            raise ValidationError("النقدية الافتتاحية لا تكون سالبة")
        with self._db.write_transaction() as session:
            self._check_clock(session, actor, "shift.open")
            existing = open_shift(session)
            if existing is not None:
                user = session.get(User, existing.user_id)
                raise ConflictError(
                    "توجد وردية مفتوحة بالفعل" + (f" للمستخدم {user.full_name}." if user else ".")
                )
            cashbox = session.scalar(select(Cashbox).where(Cashbox.is_default.is_(True)))
            if cashbox is None:
                cashbox = session.scalar(select(Cashbox).order_by(Cashbox.id))
            if cashbox is None:
                raise NotFoundError("لا توجد خزينة معرّفة")
            shift = Shift(
                uid=new_uid(),
                cashbox_id=cashbox.id,
                user_id=actor.user_id,
                business_date=self._clock.today().isoformat(),
                opened_at=utc_now_iso(),
                opening_float=opening_float,
                status="open",
            )
            session.add(shift)
            session.flush()
            write_audit(
                session,
                actor=actor,
                action="shift.open",
                entity_type="shift",
                entity_uid=shift.uid,
                after={"opening_float": str(opening_float)},
            )
            return shift.id

    def close_shift(self, actor: Actor, *, counted_cash: Money, reason: str = "") -> ShiftSummary:
        require(actor, SHIFT_CLOSE)
        if counted_cash < Money.zero():
            raise ValidationError("النقدية المعدودة لا تكون سالبة")
        with self._db.write_transaction() as session:
            shift = open_shift(session)
            if shift is None:
                raise NotFoundError("لا توجد وردية مفتوحة")
            expected = expected_cash(session, shift)
            shift.expected_cash = expected
            shift.counted_cash = counted_cash
            shift.variance = counted_cash - expected
            shift.closed_at = utc_now_iso()
            shift.status = "closed"
            write_audit(
                session,
                actor=actor,
                action="shift.close",
                entity_type="shift",
                entity_uid=shift.uid,
                before={"status": "open"},
                after={
                    "expected": str(expected),
                    "counted": str(counted_cash),
                    "variance": str(shift.variance),
                },
                reason=reason,
            )
            return self._summary(session, shift)

    def current_shift(self, *, actor: Actor) -> ShiftSummary | None:
        require(actor, CASH_READ)
        with self._db.read() as session:
            shift = open_shift(session)
            return self._summary(session, shift) if shift else None

    def list_shifts(self, *, actor: Actor, limit: int = 200) -> list[ShiftRow]:
        require(actor, CASH_READ)
        with self._db.read() as session:
            rows = session.execute(
                select(Shift, User)
                .join(User, User.id == Shift.user_id)
                .order_by(Shift.id.desc())
                .limit(limit)
            ).all()
            return [
                ShiftRow(
                    id=shift.id,
                    business_date=shift.business_date,
                    opened_at=shift.opened_at,
                    closed_at=shift.closed_at,
                    user_name=user.full_name,
                    opening_float=shift.opening_float,
                    expected_cash=shift.expected_cash,
                    counted_cash=shift.counted_cash,
                    variance=shift.variance,
                    status=shift.status,
                )
                for shift, user in rows
            ]

    def shift_summary(self, shift_id: int, *, actor: Actor) -> ShiftSummary:
        require(actor, CASH_READ)
        with self._db.read() as session:
            shift = session.get(Shift, shift_id)
            if shift is None:
                raise NotFoundError("الوردية غير موجودة")
            return self._summary(session, shift)

    def _summary(self, session: Session, shift: Shift) -> ShiftSummary:
        user = session.get(User, shift.user_id)
        expected = expected_cash(session, shift)
        cash_in = session.scalar(
            select(func.coalesce(func.sum(CashMovement.amount), 0)).where(
                CashMovement.shift_id == shift.id, CashMovement.direction == "in"
            )
        )
        cash_out = session.scalar(
            select(func.coalesce(func.sum(CashMovement.amount), 0)).where(
                CashMovement.shift_id == shift.id, CashMovement.direction == "out"
            )
        )
        sales_total = session.scalar(
            select(func.coalesce(func.sum(Sale.total), 0)).where(
                Sale.shift_id == shift.id, Sale.status == "posted"
            )
        )
        sales_count = int(
            session.scalar(
                select(func.count())
                .select_from(Sale)
                .where(Sale.shift_id == shift.id, Sale.status == "posted")
            )
            or 0
        )
        credit_total = session.scalar(
            select(func.coalesce(func.sum(CustomerLedger.debit - CustomerLedger.credit), 0))
            .join(Sale, Sale.id == CustomerLedger.ref_id)
            .where(Sale.shift_id == shift.id, CustomerLedger.entry_type == "sale")
        )
        expenses_total = session.scalar(
            select(func.coalesce(func.sum(Expense.amount), 0)).where(Expense.shift_id == shift.id)
        )
        tender_map: dict[str, Money] = {}
        payment_rows = session.execute(
            select(Payment.method, Payment.direction, Payment.amount).where(
                Payment.shift_id == shift.id
            )
        ).all()
        for method, direction, amount in payment_rows:
            key = str(method or "cash").strip().lower() or "cash"
            signed = amount if direction == "in" else -amount
            tender_map[key] = tender_map.get(key, Money.zero()) + signed
        collection_rows = session.execute(
            select(CustomerPayment.method, CustomerPayment.amount).where(
                CustomerPayment.shift_id == shift.id
            )
        ).all()
        for method, amount in collection_rows:
            key = str(method or "cash").strip().lower() or "cash"
            tender_map[key] = tender_map.get(key, Money.zero()) + amount
        method_order = {"cash": 0, "card": 1, "wallet": 2, "instapay": 3}
        tender_totals = tuple(
            (method, tender_map[method])
            for method in sorted(
                (m for m, value in tender_map.items() if not value.is_zero()),
                key=lambda m: (method_order.get(m, len(method_order)), m),
            )
        )
        return ShiftSummary(
            shift_id=shift.id,
            business_date=shift.business_date,
            user_name=user.full_name if user else "",
            status=shift.status,
            opening_float=shift.opening_float,
            cash_in=money_from_sum(cash_in),
            cash_out=money_from_sum(cash_out),
            expected_cash=expected,
            counted_cash=shift.counted_cash,
            variance=shift.variance,
            sales_total=money_from_sum(sales_total),
            sales_count=sales_count,
            credit_total=money_from_sum(credit_total),
            expenses_total=money_from_sum(expenses_total),
            tender_totals=tender_totals,
        )

    def add_expense(self, actor: Actor, *, category: str, amount: Money, note: str) -> int:
        require(actor, CASH_EXPENSE)
        if amount <= Money.zero():
            raise ValidationError("مبلغ المصروف يجب أن يكون أكبر من صفر")
        if not category.strip():
            raise ValidationError("بند المصروف مطلوب")
        with self._db.write_transaction() as session:
            self._check_clock(session, actor, "cash.expense")
            shift = open_shift(session)
            if shift is None:
                raise ValidationError("افتح وردية أولًا لتسجيل المصروف")
            expense = Expense(
                uid=new_uid(),
                category=category.strip(),
                amount=amount,
                note=note.strip(),
                shift_id=shift.id,
                user_id=actor.user_id,
                ts=utc_now_iso(),
            )
            session.add(expense)
            session.flush()
            record_cash_movement(
                session,
                actor=actor,
                shift_id=shift.id,
                direction="out",
                amount=amount,
                category="expense",
                ref_type="expense",
                ref_id=expense.id,
                notes=f"{category} — {note}".strip(),
            )
            write_audit(
                session,
                actor=actor,
                action="cash.expense",
                entity_type="expense",
                entity_uid=expense.uid,
                after={"category": category, "amount": str(amount)},
                reason=note,
            )
            return expense.id

    def add_cash_movement(
        self,
        actor: Actor,
        *,
        direction: str,
        amount: Money,
        category: str,
        notes: str,
    ) -> int:
        require(actor, CASH_MOVEMENT)
        if amount <= Money.zero():
            raise ValidationError("المبلغ يجب أن يكون أكبر من صفر")
        with self._db.write_transaction() as session:
            self._check_clock(session, actor, "cash.movement")
            shift = open_shift(session)
            if shift is None:
                raise ValidationError("افتح وردية أولًا لتسجيل حركة نقدية")
            movement = record_cash_movement(
                session,
                actor=actor,
                shift_id=shift.id,
                direction=direction,
                amount=amount,
                category=category.strip() or "adjustment",
                notes=notes,
            )
            write_audit(
                session,
                actor=actor,
                action="cash.movement",
                entity_type="cash_movement",
                entity_uid=movement.uid,
                after={"direction": direction, "amount": str(amount)},
                reason=notes,
            )
            return movement.id

    def list_movements(
        self, *, actor: Actor, shift_id: int | None = None, limit: int = 500
    ) -> list[CashMovementRow]:
        require(actor, CASH_READ)
        with self._db.read() as session:
            query = (
                select(CashMovement, User)
                .join(User, User.id == CashMovement.user_id)
                .order_by(CashMovement.id.desc())
            )
            if shift_id is not None:
                query = query.where(CashMovement.shift_id == shift_id)
            rows = session.execute(query.limit(limit)).all()
            return [
                CashMovementRow(
                    id=movement.id,
                    ts=movement.ts,
                    direction=movement.direction,
                    category=movement.category,
                    amount=movement.amount,
                    reference=f"{movement.ref_type}#{movement.ref_id or ''}",
                    notes=movement.notes,
                    user_name=user.full_name,
                )
                for movement, user in rows
            ]

    def list_expenses(
        self, *, actor: Actor, shift_id: int | None = None, limit: int = 500
    ) -> list[ExpenseRow]:
        require(actor, CASH_READ)
        with self._db.read() as session:
            query = (
                select(Expense, User)
                .join(User, User.id == Expense.user_id)
                .order_by(Expense.id.desc())
            )
            if shift_id is not None:
                query = query.where(Expense.shift_id == shift_id)
            rows = session.execute(query.limit(limit)).all()
            return [
                ExpenseRow(
                    id=expense.id,
                    ts=expense.ts,
                    category=expense.category,
                    amount=expense.amount,
                    note=expense.note,
                    user_name=user.full_name,
                )
                for expense, user in rows
            ]
