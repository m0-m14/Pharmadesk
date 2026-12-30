"""Customers, receivables ledger, collections, statements, aging and write-off."""

from __future__ import annotations

from datetime import date
from urllib.parse import quote

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from pharmadesk.application.audit import write_audit
from pharmadesk.application.cash_service import open_shift, record_cash_movement
from pharmadesk.application.clock_guard import ClockGuard
from pharmadesk.application.credit_transactions import record_credit_transaction
from pharmadesk.application.dto import (
    AgingBuckets,
    CreditTransactionRow,
    CustomerRow,
    CustomerStatement,
    LedgerRow,
    SaleRow,
)
from pharmadesk.application.errors import NotFoundError, ValidationError
from pharmadesk.application.ids import new_uid
from pharmadesk.application.permissions import (
    CREDIT_ALLOCATE_MANUAL,
    CREDIT_COLLECT,
    CREDIT_WRITEOFF,
    CUSTOMERS_EDIT,
    CUSTOMERS_READ,
    Actor,
    require,
)
from pharmadesk.application.sql_utils import money_from_sum
from pharmadesk.domain.clock import Clock, SystemClock
from pharmadesk.domain.formatting import money_text
from pharmadesk.domain.money import Money
from pharmadesk.domain.text import compact_text, normalize_digits
from pharmadesk.infrastructure.persistence.models import (
    CreditTransaction,
    Customer,
    CustomerLedger,
    CustomerPayment,
    CustomerPaymentAllocation,
    Sale,
    User,
)
from pharmadesk.infrastructure.persistence.session import (
    Database,
    get_setting,
    next_sequence,
    utc_now_iso,
)


def whatsapp_url(phone: str, message: str) -> str:
    """Build a ``wa.me`` share link for an Egyptian phone number.

    The helper is intentionally tolerant of spaces, dashes and Arabic-Indic
    digits.  Local numbers starting with ``0`` are converted to the ``20``
    country code; numbers already in international format are kept as-is.
    """
    raw = normalize_digits(phone)
    digits = "".join(character for character in raw if character.isdigit())
    if not digits:
        return ""
    if digits.startswith("00"):
        digits = digits[2:]
    elif digits.startswith("0"):
        digits = "20" + digits[1:]
    elif len(digits) == 10 and digits.startswith("1"):
        digits = "20" + digits
    return f"https://wa.me/{digits}?text={quote(message, safe='')}"


def format_statement_message(statement: CustomerStatement) -> str:
    """Return the customer-facing Arabic statement summary shared on WhatsApp."""
    pharmacy = statement.pharmacy_name.strip() or "صيدلية"
    lines = [
        f"*{pharmacy}*",
        f"كشف حساب العميل: {statement.customer_name}",
        f"إجمالي المسحوبات: {money_text(statement.total_debit)} ج.م",
        f"المدفوعات: {money_text(statement.total_payments)} ج.م",
    ]
    if not statement.adjustments.is_zero():
        lines.append(f"المرتجعات والتسويات: {money_text(statement.adjustments)} ج.م")
    lines.append(f"الرصيد المتبقي: {money_text(statement.balance)} ج.م")
    return "\n".join(lines)


class CustomerService:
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

    def list_customers(
        self, *, actor: Actor, text: str = "", include_inactive: bool = True
    ) -> list[CustomerRow]:
        require(actor, CUSTOMERS_READ)
        with self._db.read() as session:
            query = select(Customer)
            if not include_inactive:
                query = query.where(Customer.is_active.is_(True))
            if text.strip():
                like = f"%{text.strip()}%"
                query = query.where(
                    or_(
                        Customer.name_ar.ilike(like),
                        Customer.phone.ilike(like),
                        Customer.code.ilike(like),
                    )
                )
            return [
                CustomerRow(
                    id=customer.id,
                    code=customer.code,
                    name_ar=customer.name_ar,
                    phone=customer.phone,
                    address=customer.address,
                    credit_limit=customer.credit_limit,
                    balance=customer.balance,
                    is_active=customer.is_active,
                )
                for customer in session.scalars(query.order_by(Customer.name_ar)).all()
            ]

    def get_customer(self, customer_id: int, *, actor: Actor) -> CustomerRow:
        require(actor, CUSTOMERS_READ)
        with self._db.read() as session:
            customer = session.get(Customer, customer_id)
            if customer is None:
                raise NotFoundError("العميل غير موجود")
            return CustomerRow(
                id=customer.id,
                code=customer.code,
                name_ar=customer.name_ar,
                phone=customer.phone,
                address=customer.address,
                credit_limit=customer.credit_limit,
                balance=customer.balance,
                is_active=customer.is_active,
            )

    def create_customer(
        self,
        actor: Actor,
        *,
        name: str,
        phone: str = "",
        address: str = "",
        credit_limit: Money | None = None,
        opening_balance: Money | None = None,
        notes: str = "",
    ) -> int:
        require(actor, CUSTOMERS_EDIT)
        name = compact_text(name)
        if not name:
            raise ValidationError("اسم العميل مطلوب")
        opening = opening_balance or Money.zero()
        if opening < Money.zero():
            raise ValidationError("الرصيد الافتتاحي لا يكون سالبًا")
        if credit_limit is not None and credit_limit < Money.zero():
            raise ValidationError("حد الائتمان لا يكون سالبًا")
        if credit_limit is not None and credit_limit.is_zero():
            credit_limit = None
        with self._db.transaction() as session:
            customer = Customer(
                uid=new_uid(),
                code=next_sequence(session, "CUS"),
                name_ar=name,
                phone=compact_text(phone),
                address=address.strip(),
                credit_limit=credit_limit,
                opening_balance=opening,
                balance=opening,
                notes=notes.strip(),
                is_active=True,
                created_at=utc_now_iso(),
            )
            session.add(customer)
            session.flush()
            opening_ledger: CustomerLedger | None = None
            if not opening.is_zero():
                opening_ledger = CustomerLedger(
                    uid=new_uid(),
                    customer_id=customer.id,
                    ts=utc_now_iso(),
                    business_date=self._clock.today().isoformat(),
                    entry_type="opening",
                    debit=opening,
                    credit=Money.zero(),
                    ref_type="opening",
                    user_id=actor.user_id,
                    notes="رصيد افتتاحي",
                )
                session.add(opening_ledger)
            audit_entry = write_audit(
                session,
                actor=actor,
                action="customer.create",
                entity_type="customer",
                entity_uid=customer.uid,
                after={"name": name, "opening": str(opening)},
            )
            if opening_ledger is not None:
                record_credit_transaction(
                    session,
                    opening_ledger,
                    balance_after=opening,
                    audit_log_id=audit_entry.id,
                )
            return customer.id

    def update_customer(
        self,
        actor: Actor,
        customer_id: int,
        *,
        name: str,
        phone: str,
        address: str,
        credit_limit: Money | None,
        is_active: bool,
        notes: str = "",
    ) -> None:
        require(actor, CUSTOMERS_EDIT)
        name = compact_text(name)
        if not name:
            raise ValidationError("اسم العميل مطلوب")
        if credit_limit is not None and credit_limit < Money.zero():
            raise ValidationError("حد الائتمان لا يكون سالبًا")
        if credit_limit is not None and credit_limit.is_zero():
            credit_limit = None
        with self._db.transaction() as session:
            customer = session.get(Customer, customer_id)
            if customer is None:
                raise NotFoundError("العميل غير موجود")
            before = {"credit_limit": str(customer.credit_limit), "is_active": customer.is_active}
            customer.name_ar = name
            customer.phone = compact_text(phone)
            customer.address = address.strip()
            customer.credit_limit = credit_limit
            customer.is_active = is_active
            customer.notes = notes.strip()
            write_audit(
                session,
                actor=actor,
                action="customer.update",
                entity_type="customer",
                entity_uid=customer.uid,
                before=before,
                after={"credit_limit": str(credit_limit), "is_active": is_active},
            )

    @staticmethod
    def _statement_rows(
        session: Session, customer_id: int
    ) -> tuple[list[LedgerRow], Money, Money, Money]:
        entries = session.scalars(
            select(CustomerLedger)
            .where(CustomerLedger.customer_id == customer_id)
            .order_by(CustomerLedger.ts, CustomerLedger.id)
        ).all()
        running = Money.zero()
        total_debit = Money.zero()
        total_credit = Money.zero()
        total_payments = Money.zero()
        rows: list[LedgerRow] = []
        for entry in entries:
            running = running + entry.debit - entry.credit
            total_debit = total_debit + entry.debit
            total_credit = total_credit + entry.credit
            if entry.entry_type == "payment":
                total_payments = total_payments + entry.credit
            rows.append(
                LedgerRow(
                    id=entry.id,
                    ts=entry.ts,
                    business_date=entry.business_date,
                    entry_type=entry.entry_type,
                    description=entry.notes or entry.ref_type,
                    debit=entry.debit,
                    credit=entry.credit,
                    balance=running,
                )
            )
        return rows, total_debit, total_payments, total_credit

    def statement(self, customer_id: int, *, actor: Actor) -> list[LedgerRow]:
        require(actor, CUSTOMERS_READ)
        with self._db.read() as session:
            customer = session.get(Customer, customer_id)
            if customer is None:
                raise NotFoundError("العميل غير موجود")
            rows, _debit, _payments, _credit = self._statement_rows(session, customer_id)
            return rows

    def statement_summary(self, customer_id: int, *, actor: Actor) -> CustomerStatement:
        require(actor, CUSTOMERS_READ)
        with self._db.read() as session:
            customer = session.get(Customer, customer_id)
            if customer is None:
                raise NotFoundError("العميل غير موجود")
            rows, total_debit, total_payments, total_credit = self._statement_rows(
                session, customer_id
            )
            pharmacy_name = str(get_setting(session, "pharmacy.name", "صيدلية") or "").strip()
            return CustomerStatement(
                customer_id=customer.id,
                customer_name=customer.name_ar,
                phone=customer.phone,
                pharmacy_name=pharmacy_name or "صيدلية",
                credit_limit=customer.credit_limit,
                balance=customer.balance,
                total_debit=total_debit,
                total_payments=total_payments,
                adjustments=total_credit - total_payments,
                rows=tuple(rows),
            )

    def statement_message(self, customer_id: int, *, actor: Actor) -> str:
        return format_statement_message(self.statement_summary(customer_id, actor=actor))

    def statement_whatsapp_url(
        self, customer_id: int, *, actor: Actor, phone: str = ""
    ) -> str:
        statement = self.statement_summary(customer_id, actor=actor)
        message = format_statement_message(statement)
        return whatsapp_url(phone or statement.phone, message)

    def list_credit_transactions(
        self,
        customer_id: int | None = None,
        *,
        actor: Actor,
        limit: int | None = 500,
    ) -> list[CreditTransactionRow]:
        require(actor, CUSTOMERS_READ)
        with self._db.read() as session:
            query = (
                select(CreditTransaction, User)
                .outerjoin(User, User.id == CreditTransaction.user_id)
                .order_by(CreditTransaction.ts, CreditTransaction.id)
            )
            if customer_id is not None:
                query = query.where(CreditTransaction.customer_id == customer_id)
            if limit is not None:
                query = query.limit(limit)
            rows = session.execute(query).all()
            return [
                CreditTransactionRow(
                    id=transaction.id,
                    customer_id=transaction.customer_id,
                    ledger_entry_id=transaction.ledger_entry_id,
                    audit_log_id=transaction.audit_log_id,
                    ts=transaction.ts,
                    business_date=transaction.business_date,
                    transaction_type=transaction.transaction_type,
                    debit=transaction.debit,
                    credit=transaction.credit,
                    balance_after=transaction.balance_after,
                    ref_type=transaction.ref_type,
                    ref_id=transaction.ref_id,
                    user_name=user.full_name if user is not None else "",
                    notes=transaction.notes,
                )
                for transaction, user in rows
            ]

    def open_credit_sales(self, customer_id: int, *, actor: Actor) -> list[SaleRow]:
        require(actor, CUSTOMERS_READ)
        with self._db.read() as session:
            customer = session.get(Customer, customer_id)
            if customer is None:
                raise NotFoundError("العميل غير موجود")
            sales = session.scalars(
                select(Sale)
                .where(
                    Sale.customer_id == customer_id,
                    Sale.status == "posted",
                    Sale.type == "credit",
                    Sale.due_total > Money.zero(),
                )
                .order_by(Sale.business_date, Sale.id)
            ).all()
            return [
                SaleRow(
                    id=sale.id,
                    doc_no=sale.doc_no,
                    business_date=sale.business_date,
                    customer_name=customer.name_ar,
                    cashier_name="",
                    type=sale.type,
                    total=sale.total,
                    paid_total=sale.paid_total,
                    due_total=sale.due_total,
                    payment_status=sale.payment_status,
                    status=sale.status,
                )
                for sale in sales
            ]

    def collect_payment(
        self,
        actor: Actor,
        *,
        customer_id: int,
        amount: Money,
        method: str = "cash",
        notes: str = "",
        manual_allocations: list[tuple[int, Money]] | None = None,
    ) -> int:
        require(actor, CREDIT_COLLECT)
        if amount <= Money.zero():
            raise ValidationError("مبلغ التحصيل يجب أن يكون أكبر من صفر")
        with self._db.write_transaction() as session:
            self._check_clock(session, actor, "credit.collect")
            customer = session.get(Customer, customer_id)
            if customer is None:
                raise NotFoundError("العميل غير موجود")
            if amount > customer.balance:
                raise ValidationError(
                    "مبلغ التحصيل أكبر من مديونية العميل. "
                    "الدفع الزائد مرفوض ولا يوجد رصيد مقدم للعميل وفق سياسة النظام (OD-29)."
                )
            shift = open_shift(session)
            if shift is None:
                raise ValidationError("التحصيل يتطلب وردية مفتوحة")
            payment = CustomerPayment(
                uid=new_uid(),
                customer_id=customer.id,
                amount=amount,
                method=method,
                shift_id=shift.id,
                ts=utc_now_iso(),
                user_id=actor.user_id,
                notes=notes.strip(),
            )
            session.add(payment)
            session.flush()
            remaining = amount
            if manual_allocations:
                require(actor, CREDIT_ALLOCATE_MANUAL)
                for sale_id, allocation in manual_allocations:
                    if allocation <= Money.zero():
                        raise ValidationError("توزيع الدفعة يجب أن يكون أكبر من صفر")
                    sale = session.get(Sale, sale_id)
                    if sale is None or sale.customer_id != customer.id or sale.status != "posted":
                        raise ValidationError("فاتورة التوزيع غير صالحة")
                    if allocation > sale.due_total:
                        raise ValidationError("التوزيع أكبر من المتبقي على الفاتورة")
                    if allocation > remaining:
                        raise ValidationError("إجمالي التوزيع أكبر من مبلغ الدفعة")
                    self._apply_allocation(session, payment.id, sale, allocation)
                    remaining = remaining - allocation
            open_sales = session.scalars(
                select(Sale)
                .where(
                    Sale.customer_id == customer.id,
                    Sale.status == "posted",
                    Sale.type == "credit",
                    Sale.due_total > Money.zero(),
                )
                .order_by(Sale.business_date, Sale.id)
            ).all()
            for sale in open_sales:
                if remaining <= Money.zero():
                    break
                applied = sale.due_total if sale.due_total <= remaining else remaining
                self._apply_allocation(session, payment.id, sale, applied)
                remaining = remaining - applied
            if remaining > Money.zero():
                raise ValidationError("تعذر توزيع كامل المبلغ على فواتير العميل")
            customer.balance = customer.balance - amount
            payment_ledger = CustomerLedger(
                uid=new_uid(),
                customer_id=customer.id,
                ts=utc_now_iso(),
                business_date=shift.business_date,
                entry_type="payment",
                debit=Money.zero(),
                credit=amount,
                ref_type="customer_payment",
                ref_id=payment.id,
                user_id=actor.user_id,
                notes=notes,
            )
            session.add(payment_ledger)
            if method == "cash":
                record_cash_movement(
                    session,
                    actor=actor,
                    shift_id=shift.id,
                    direction="in",
                    amount=amount,
                    category="customer_collection",
                    ref_type="customer_payment",
                    ref_id=payment.id,
                    notes=notes,
                )
            audit_entry = write_audit(
                session,
                actor=actor,
                action="credit.collect",
                entity_type="customer_payment",
                entity_uid=payment.uid,
                after={"amount": str(amount), "customer": customer.name_ar},
                reason=notes,
            )
            record_credit_transaction(
                session,
                payment_ledger,
                balance_after=customer.balance,
                audit_log_id=audit_entry.id,
            )
            return payment.id

    @staticmethod
    def _apply_allocation(session: Session, payment_id: int, sale: Sale, amount: Money) -> None:
        session.add(
            CustomerPaymentAllocation(payment_id=payment_id, sale_id=sale.id, amount=amount)
        )
        sale.paid_total = sale.paid_total + amount
        sale.due_total = sale.due_total - amount
        sale.payment_status = "paid" if sale.due_total.is_zero() else "partial"

    def aging(self, *, actor: Actor) -> list[AgingBuckets]:
        require(actor, CUSTOMERS_READ)
        with self._db.read() as session:
            today = self._clock.today()
            customers = session.scalars(
                select(Customer).where(Customer.balance > Money.zero()).order_by(Customer.name_ar)
            ).all()
            result: list[AgingBuckets] = []
            for customer in customers:
                buckets = {
                    "current": Money.zero(),
                    "31_60": Money.zero(),
                    "61_90": Money.zero(),
                    "91_180": Money.zero(),
                    "over_180": Money.zero(),
                }
                sales = session.scalars(
                    select(Sale)
                    .where(
                        Sale.customer_id == customer.id,
                        Sale.status == "posted",
                        Sale.type == "credit",
                        Sale.due_total > Money.zero(),
                    )
                    .order_by(Sale.business_date)
                ).all()
                aged_total = Money.zero()
                for sale in sales:
                    age = (today - date.fromisoformat(sale.business_date)).days
                    if age <= 30:
                        buckets["current"] = buckets["current"] + sale.due_total
                    elif age <= 60:
                        buckets["31_60"] = buckets["31_60"] + sale.due_total
                    elif age <= 90:
                        buckets["61_90"] = buckets["61_90"] + sale.due_total
                    elif age <= 180:
                        buckets["91_180"] = buckets["91_180"] + sale.due_total
                    else:
                        buckets["over_180"] = buckets["over_180"] + sale.due_total
                    aged_total = aged_total + sale.due_total
                residual = customer.balance - aged_total
                if not residual.is_zero():
                    buckets["current"] = buckets["current"] + residual
                result.append(
                    AgingBuckets(
                        customer_id=customer.id,
                        customer_name=customer.name_ar,
                        balance=customer.balance,
                        current=buckets["current"],
                        days_31_60=buckets["31_60"],
                        days_61_90=buckets["61_90"],
                        days_91_180=buckets["91_180"],
                        days_over_180=buckets["over_180"],
                    )
                )
            return result

    def write_off_debt(
        self,
        actor: Actor,
        *,
        customer_id: int,
        amount: Money,
        reason: str,
        approver: str,
    ) -> int:
        require(actor, CREDIT_WRITEOFF)
        if not reason.strip():
            raise ValidationError("سبب إعدام الدين مطلوب")
        if not approver.strip():
            raise ValidationError("اسم المعتمد مطلوب")
        if amount <= Money.zero():
            raise ValidationError("مبلغ الإعدام يجب أن يكون أكبر من صفر")
        with self._db.write_transaction() as session:
            self._check_clock(session, actor, "credit.writeoff")
            customer = session.get(Customer, customer_id)
            if customer is None:
                raise NotFoundError("العميل غير موجود")
            if amount > customer.balance:
                raise ValidationError("مبلغ الإعدام أكبر من مديونية العميل")
            shift = open_shift(session)
            business_date = shift.business_date if shift else self._clock.today().isoformat()
            writeoff_ledger = CustomerLedger(
                uid=new_uid(),
                customer_id=customer.id,
                ts=utc_now_iso(),
                business_date=business_date,
                entry_type="writeoff",
                debit=Money.zero(),
                credit=amount,
                ref_type="bad_debt_writeoff",
                user_id=actor.user_id,
                notes=f"{reason} — اعتماد: {approver}",
            )
            session.add(writeoff_ledger)
            customer.balance = customer.balance - amount
            remaining = amount
            sales = session.scalars(
                select(Sale)
                .where(
                    Sale.customer_id == customer.id,
                    Sale.status == "posted",
                    Sale.type == "credit",
                    Sale.due_total > Money.zero(),
                )
                .order_by(Sale.business_date, Sale.id)
            ).all()
            for sale in sales:
                if remaining <= Money.zero():
                    break
                reduction = sale.due_total if sale.due_total <= remaining else remaining
                sale.due_total = sale.due_total - reduction
                sale.payment_status = "paid" if sale.due_total.is_zero() else "partial"
                remaining = remaining - reduction
            audit_entry = write_audit(
                session,
                actor=actor,
                action="credit.writeoff",
                entity_type="customer",
                entity_uid=customer.uid,
                before={"balance": str(customer.balance + amount)},
                after={"balance": str(customer.balance)},
                reason=f"{reason} — اعتماد: {approver}",
            )
            record_credit_transaction(
                session,
                writeoff_ledger,
                balance_after=customer.balance,
                audit_log_id=audit_entry.id,
            )
            return customer.id

    def balance_equals_ledger(self, customer_id: int, *, actor: Actor) -> tuple[bool, str]:
        require(actor, CUSTOMERS_READ)
        with self._db.read() as session:
            customer = session.get(Customer, customer_id)
            if customer is None:
                return False, "العميل غير موجود"
            debit = session.scalar(
                select(func.coalesce(func.sum(CustomerLedger.debit), 0)).where(
                    CustomerLedger.customer_id == customer_id
                )
            )
            credit = session.scalar(
                select(func.coalesce(func.sum(CustomerLedger.credit), 0)).where(
                    CustomerLedger.customer_id == customer_id
                )
            )
            ledger_balance = money_from_sum(debit) - money_from_sum(credit)
            if ledger_balance != customer.balance:
                return (
                    False,
                    f"رصيد العميل {customer.balance} لا يساوي دفتر الحساب {ledger_balance}",
                )
            return True, "رصيد العميل مطابق لدفتر الحساب"
