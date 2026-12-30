"""POS checkout, cash/credit sales, receivables, returns and voids."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from pharmadesk.application.audit import write_audit
from pharmadesk.application.cash_service import (
    expected_cash,
    open_shift,
    record_cash_movement,
)
from pharmadesk.application.catalog_service import CatalogService
from pharmadesk.application.clock_guard import ClockGuard
from pharmadesk.application.credit_transactions import record_credit_transaction
from pharmadesk.application.dto import (
    BarcodeMatch,
    PaymentInput,
    ReturnLineInput,
    SaleDetail,
    SaleLineRow,
    SaleReturnRow,
    SaleRow,
)
from pharmadesk.application.errors import (
    NotFoundError,
    ShiftRequiredError,
    StockFailure,
    ValidationError,
)
from pharmadesk.application.ids import new_uid
from pharmadesk.application.inventory_service import InventoryService
from pharmadesk.application.permissions import (
    CASH_READ,
    CUSTOMERS_CREDIT_LIMIT,
    INVENTORY_NEGATIVE_OVERRIDE,
    INVENTORY_RESTOCK_AFTER_INSPECTION,
    REPORTS_COST,
    SALES_CREATE,
    SALES_CREDIT,
    SALES_DISCOUNT,
    SALES_PRICE_OVERRIDE,
    SALES_READ,
    SALES_REPRINT,
    SALES_RETURN,
    SALES_RETURN_REVERSE,
    SALES_VOID,
    SHIFT_CLOSE,
    Actor,
    require,
)
from pharmadesk.application.sql_utils import money_from_sum, quantity_from_sum
from pharmadesk.application.stock_ops import (
    apply_stock_delta,
    get_or_create_shortage_batch,
)
from pharmadesk.application.trade_status import ensure_tradeable_for_sale
from pharmadesk.domain.cart import Cart, CartError, CartItem
from pharmadesk.domain.clock import Clock, SystemClock
from pharmadesk.domain.formatting import money_text
from pharmadesk.domain.inventory import (
    BatchCandidate,
    allocate_fefo,
    is_expired,
    is_near_expiry,
)
from pharmadesk.domain.money import Money
from pharmadesk.domain.pricing import (
    LineAmounts,
    allocate_proportionally,
    calculate_line,
    convert_to_base_quantity,
    normalize_tax_category,
    prorate_money,
    tax_rate_from_bp,
)
from pharmadesk.domain.quantity import Quantity
from pharmadesk.infrastructure.persistence.models import (
    Batch,
    Customer,
    CustomerLedger,
    CustomerPayment,
    CustomerPaymentAllocation,
    Payment,
    Product,
    ProductUnit,
    Sale,
    SaleItem,
    SaleItemBatch,
    SaleReturn,
    SaleReturnItem,
    Shift,
    User,
)
from pharmadesk.infrastructure.persistence.session import (
    Database,
    get_setting,
    next_sequence,
    utc_now_iso,
)

TENDER_METHODS = ("cash", "card", "wallet", "instapay")


def _tax_bp_for_session(session: Session) -> int:
    raw = get_setting(session, "tax.rate_bp", 0)
    if isinstance(raw, bool):
        raise ValidationError("قيمة نسبة الضريبة العامة غير صالحة")
    try:
        bp = int(str(raw))
    except (TypeError, ValueError):
        raise ValidationError("قيمة نسبة الضريبة العامة غير صالحة") from None
    if not 0 <= bp <= 10000:
        raise ValidationError("نسبة الضريبة العامة يجب أن تكون بين 0 و 10000 نقطة أساس")
    return bp


def _payment_plan(
    *,
    payment_type: str,
    total: Money,
    down_payment: Money,
    tendered: Money | None,
    payments: Sequence[PaymentInput] | None,
) -> list[tuple[str, Money, Money, Money, str]]:
    """Return ``(method, applied, tendered, change, reference)`` per tender."""
    plan: list[tuple[str, Money, Money, Money, str]] = []
    if payments is None:
        if payment_type == "cash":
            offered = tendered if tendered is not None else total
            if offered < total:
                raise ValidationError("المبلغ المستلم نقدًا أقل من إجمالي الفاتورة")
            plan.append(("cash", total, offered, offered - total, ""))
        elif down_payment > Money.zero():
            plan.append(("cash", down_payment, down_payment, Money.zero(), ""))
        return plan

    if down_payment > Money.zero():
        raise ValidationError(
            "لا يمكن إرسال دفعات مع مقدم بيع آجل. أرسل الدفعات فقط أو استخدم المقدم."
        )
    if tendered is not None:
        raise ValidationError("لا يمكن إرسال دفعات مع مبلغ مستلم يدوي. أرسل الدفعات فقط.")
    remaining = total
    for payment in payments:
        method = str(payment.method).strip().lower()
        if method not in TENDER_METHODS:
            raise ValidationError(
                "وسيلة الدفع غير مدعومة. استخدم cash أو card أو wallet أو instapay."
            )
        amount = payment.amount
        if not isinstance(amount, Money):
            raise ValidationError("قيمة الدفعة يجب أن تكون من نوع Money")
        if amount <= Money.zero():
            raise ValidationError("قيمة الدفعة يجب أن تكون أكبر من صفر.")
        if remaining <= Money.zero():
            raise ValidationError("لا يمكن إضافة دفعة بعد سداد كامل الإجمالي.")
        if method == "cash":
            applied = remaining if amount > remaining else amount
            change = amount - applied
            reference = payment.reference.strip()
        else:
            if amount > remaining:
                raise ValidationError("الدفعات غير النقدية لا يجوز أن تتجاوز المتبقي من الإجمالي.")
            applied = amount
            change = Money.zero()
            reference = payment.reference.strip()
        plan.append((method, applied, amount, change, reference))
        remaining = remaining - applied
    if payment_type == "cash" and remaining > Money.zero():
        raise ValidationError("الدفعات النقدية لا تغطي كامل إجمالي الفاتورة النقدية.")
    return plan


_METHOD_ORDER = {method: index for index, method in enumerate(TENDER_METHODS)}


def _tender_method(value: object) -> str:
    method = str(value or "cash").strip().lower()
    return method or "cash"


def _ordered_methods(methods: Sequence[str] | dict[str, Money]) -> list[str]:
    keys = list(methods)
    return sorted(
        keys,
        key=lambda method: (_METHOD_ORDER.get(method, len(_METHOD_ORDER)), method),
    )


def _add_tender(target: dict[str, Money], method: object, amount: Money) -> None:
    if amount <= Money.zero():
        return
    key = _tender_method(method)
    target[key] = target.get(key, Money.zero()) + amount


def _original_tenders(session: Session, sale: Sale) -> dict[str, Money]:
    """Original money received for a sale, grouped by tender method."""
    buckets: dict[str, Money] = {}
    rows = session.execute(
        select(Payment.method, Payment.amount).where(
            Payment.sale_id == sale.id,
            Payment.direction == "in",
            Payment.sale_return_id.is_(None),
        )
    ).all()
    for method, amount in rows:
        _add_tender(buckets, method, amount)
    collection_rows = session.execute(
        select(CustomerPayment.method, CustomerPaymentAllocation.amount)
        .join(CustomerPayment, CustomerPayment.id == CustomerPaymentAllocation.payment_id)
        .where(CustomerPaymentAllocation.sale_id == sale.id)
    ).all()
    for method, amount in collection_rows:
        _add_tender(buckets, method, amount)
    if not buckets and sale.paid_total > Money.zero():
        # Legacy databases/tests created before Payment rows existed.
        buckets["cash"] = sale.paid_total
    return buckets


def _previous_tender_refunds(session: Session, sale_id: int) -> dict[str, Money]:
    """Refunds already paid out for posted returns of one sale."""
    refunded: dict[str, Money] = {}
    linked_by_return: dict[int, Money] = {}
    rows = session.execute(
        select(Payment.method, Payment.amount, Payment.sale_return_id)
        .join(SaleReturn, SaleReturn.id == Payment.sale_return_id)
        .where(
            Payment.sale_id == sale_id,
            Payment.direction == "out",
            SaleReturn.status == "posted",
        )
    ).all()
    for method, amount, return_id in rows:
        _add_tender(refunded, method, amount)
        if return_id is not None:
            linked_by_return[return_id] = linked_by_return.get(return_id, Money.zero()) + amount
    legacy_rows = session.execute(
        select(SaleReturn.id, SaleReturn.refund_amount).where(
            SaleReturn.sale_id == sale_id,
            SaleReturn.status == "posted",
        )
    ).all()
    for return_id, refund_amount in legacy_rows:
        unlinked = refund_amount - linked_by_return.get(return_id, Money.zero())
        if unlinked > Money.zero():
            _add_tender(refunded, "cash", unlinked)
    return refunded


def _remaining_tenders(session: Session, sale: Sale) -> tuple[dict[str, Money], dict[str, Money]]:
    original = _original_tenders(session, sale)
    prior = _previous_tender_refunds(session, sale.id)
    remaining: dict[str, Money] = {}
    for method, total in original.items():
        left = total - prior.get(method, Money.zero())
        if left > Money.zero():
            remaining[method] = left
    for method, total in prior.items():
        if method not in original and total > Money.zero():
            remaining[method] = Money.zero()
    return original, remaining


@dataclass(frozen=True, slots=True)
class ScanOutcome:
    added: bool
    incremented: bool
    product_name: str
    unit_name: str
    quantity: Quantity
    line_total: Money
    expiry_warning: str = ""
    gs1_expiry: str | None = None
    gs1_batch: str | None = None
    gs1_serial: str | None = None


@dataclass(frozen=True, slots=True)
class ExpiryAlert:
    product_id: int
    product_name: str
    batch_no: str
    expiry_date: str
    quantity: Quantity
    expired: bool
    message: str


@dataclass(frozen=True, slots=True)
class LineBatchPlan:
    """One FEFO allocation the cashier can inspect before paying.

    This mirrors the allocation ``post_sale`` will perform.  It is a read-only
    preview, not a reservation and not an alternative dispensing policy.
    """

    product_id: int
    unit_id: int
    product_name: str
    batch_no: str
    expiry_date: str
    quantity: Quantity
    expired: bool


def _sellable_expired(
    candidates: list[BatchCandidate], business_date: date
) -> list[BatchCandidate]:
    """Expired active batches that still hold physical stock."""
    return [
        candidate
        for candidate in candidates
        if candidate.status == "active"
        and candidate.quantity > Quantity.zero()
        and is_expired(candidate.expiry_date, business_date)
    ]


def _expired_details(candidates: list[BatchCandidate]) -> str:
    return "، ".join(
        f"تشغيلة {candidate.batch_no or candidate.batch_id} "
        f"(تنتهي في {candidate.expiry_date.isoformat() if candidate.expiry_date else 'غير محدد'})"
        for candidate in candidates
    )


_UNSAFE_BATCH_STATUSES = frozenset({"expired", "writeoff", "recalled", "quarantined"})


def _is_unsafe_batch(batch: Batch, business_date: date) -> bool:
    """A returned/voided unit may never re-enter sellable stock in these cases."""
    if batch.status in _UNSAFE_BATCH_STATUSES:
        return True
    if not batch.expiry_date:
        return False
    return is_expired(date.fromisoformat(batch.expiry_date), business_date)


@dataclass(frozen=True, slots=True)
class CheckoutResult:
    sale_id: int
    doc_no: str
    total: Money
    paid_total: Money
    due_total: Money
    change_amount: Money


class SalesService:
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
        self._inventory = InventoryService(db, self._clock)

    def _check_clock(self, session: Session, actor: Actor, operation: str) -> None:
        if self._clock_guard is not None:
            self._clock_guard.check(session, actor=actor, operation=operation)

    # ---------------------------------------------------------------- queries
    def list_sales(
        self,
        *,
        actor: Actor,
        text: str = "",
        date_from: str | None = None,
        date_to: str | None = None,
        status: str | None = None,
        limit: int = 500,
    ) -> list[SaleRow]:
        require(actor, SALES_READ)
        with self._db.read() as session:
            query = (
                select(Sale, Customer, User)
                .outerjoin(Customer, Customer.id == Sale.customer_id)
                .join(User, User.id == Sale.cashier_id)
            )
            if text.strip():
                like = f"%{text.strip()}%"
                query = query.where(
                    or_(
                        Sale.doc_no.ilike(like),
                        Customer.name_ar.ilike(like),
                        Customer.phone.ilike(like),
                    )
                )
            if date_from:
                query = query.where(Sale.business_date >= date_from)
            if date_to:
                query = query.where(Sale.business_date <= date_to)
            if status:
                query = query.where(Sale.status == status)
            rows = session.execute(query.order_by(Sale.id.desc()).limit(limit)).all()
            return [
                SaleRow(
                    id=sale.id,
                    doc_no=sale.doc_no,
                    business_date=sale.business_date,
                    customer_name=customer.name_ar if customer else "",
                    cashier_name=user.full_name,
                    type=sale.type,
                    total=sale.total,
                    paid_total=sale.paid_total,
                    due_total=sale.due_total,
                    payment_status=sale.payment_status,
                    status=sale.status,
                )
                for sale, customer, user in rows
            ]

    def record_receipt_reprint(self, sale_id: int, *, actor: Actor) -> None:
        """Audit that a stored receipt was reprinted; the sale is not touched.

        The audit row is the only persisted effect: no column, total, stock or
        cash value changes, so the schema and the financial data stay intact.
        """
        require(actor, SALES_REPRINT)
        with self._db.transaction() as session:
            sale = session.get(Sale, sale_id)
            if sale is None:
                raise NotFoundError("الفاتورة غير موجودة")
            write_audit(
                session,
                actor=actor,
                action="receipt.reprint",
                entity_type="sale",
                entity_uid=sale.uid,
                after={"doc_no": sale.doc_no},
            )

    def get_sale(self, sale_id: int, *, actor: Actor) -> SaleDetail:
        require(actor, SALES_READ)
        show_cost = actor.can(REPORTS_COST)
        with self._db.read() as session:
            sale = session.get(Sale, sale_id)
            if sale is None:
                raise NotFoundError("الفاتورة غير موجودة")
            customer = session.get(Customer, sale.customer_id) if sale.customer_id else None
            cashier = session.get(User, sale.cashier_id)
            items = session.execute(
                select(SaleItem, Product, ProductUnit)
                .join(Product, Product.id == SaleItem.product_id)
                .join(ProductUnit, ProductUnit.id == SaleItem.unit_id)
                .where(SaleItem.sale_id == sale_id)
                .order_by(SaleItem.id)
            ).all()
            returned_rows = session.execute(
                select(SaleReturnItem.sale_item_id, SaleReturnItem.qty_base)
                .join(SaleReturn, SaleReturn.id == SaleReturnItem.return_id)
                .where(SaleReturn.sale_id == sale_id, SaleReturn.status == "posted")
            ).all()
            returned: dict[int, int] = {}
            for item_id, qty in returned_rows:
                returned[item_id] = returned.get(item_id, 0) + qty.to_storage()
            payments = session.scalars(
                select(Payment).where(Payment.sale_id == sale_id).order_by(Payment.id)
            ).all()
            recorded_change: Money | None = None
            for payment in payments:
                if payment.direction == "in":
                    recorded_change = (
                        payment.change_amount
                        if recorded_change is None
                        else recorded_change + payment.change_amount
                    )
            return SaleDetail(
                id=sale.id,
                doc_no=sale.doc_no,
                uid=sale.uid,
                business_date=sale.business_date,
                created_at=sale.created_at,
                customer_id=sale.customer_id,
                customer_name=customer.name_ar if customer else "",
                cashier_name=cashier.full_name if cashier else "",
                type=sale.type,
                subtotal=sale.subtotal,
                line_discount_total=sale.line_discount_total,
                invoice_discount=sale.invoice_discount,
                tax_total=sale.tax_total,
                rounding_adj=sale.rounding_adj,
                total=sale.total,
                paid_total=sale.paid_total,
                due_total=sale.due_total,
                payment_status=sale.payment_status,
                status=sale.status,
                notes=sale.notes,
                lines=tuple(
                    SaleLineRow(
                        id=item.id,
                        product_id=item.product_id,
                        product_name=product.name_ar,
                        unit_name=unit.name_ar,
                        qty_units=item.qty_units,
                        qty_base=item.qty_base,
                        unit_price=item.unit_price,
                        line_discount=item.line_discount,
                        line_tax=item.line_tax,
                        line_total=item.line_total,
                        unit_cost_wac=item.unit_cost_wac if show_cost else Money.zero(),
                        cost_total=item.cost_total if show_cost else Money.zero(),
                        returned_base=Quantity.from_storage(returned.get(item.id, 0)),
                        tax_category=normalize_tax_category(item.tax_category),
                        tax_rate_bp=item.tax_rate_bp,
                    )
                    for item, product, unit in items
                ),
                payments=tuple(
                    (
                        payment.method,
                        payment.amount if payment.direction == "in" else -payment.amount,
                    )
                    for payment in payments
                ),
                change_amount=recorded_change,
                taxable_total=sale.taxable_total,
            )

    # --------------------------------------------------------------- checkout
    def post_sale(
        self,
        actor: Actor,
        cart: Cart,
        *,
        payment_type: str,
        customer_id: int | None = None,
        down_payment: Money | None = None,
        tendered: Money | None = None,
        payments: Sequence[PaymentInput] | None = None,
        override_reason: str = "",
        price_override_reason: str = "",
        notes: str = "",
        allow_stale_shift: bool = False,
    ) -> CheckoutResult:
        require(actor, SALES_CREATE)
        if cart.is_empty():
            raise ValidationError("الفاتورة فارغة. امسح صنفًا أولًا.")
        if payment_type not in {"cash", "credit"}:
            raise ValidationError("نوع الدفع غير صالح")
        down = down_payment or Money.zero()
        cart.totals()
        if cart.invoice_discount > Money.zero() or any(
            item.discount > Money.zero() for item in cart.items
        ):
            require(actor, SALES_DISCOUNT)
        if payment_type == "credit":
            require(actor, SALES_CREDIT)
            if customer_id is None:
                raise ValidationError("البيع الآجل يتطلب اختيار عميل مسجل")
        with self._db.write_transaction() as session:
            self._check_clock(session, actor, "sale.post")
            result = self._post_sale_in_session(
                session,
                actor,
                cart,
                payment_type=payment_type,
                customer_id=customer_id,
                down_payment=down,
                tendered=tendered,
                payments=payments,
                override_reason=override_reason,
                price_override_reason=price_override_reason,
                notes=notes,
                allow_stale_shift=allow_stale_shift,
            )
        cart.posted_sale_id = result.sale_id
        return result

    def _post_sale_in_session(
        self,
        session: Session,
        actor: Actor,
        cart: Cart,
        *,
        payment_type: str,
        customer_id: int | None,
        down_payment: Money,
        tendered: Money | None,
        payments: Sequence[PaymentInput] | None,
        override_reason: str,
        price_override_reason: str,
        notes: str,
        allow_stale_shift: bool = False,
    ) -> CheckoutResult:
        existing = session.scalar(select(Sale).where(Sale.uid == cart.uid))
        if existing is not None:
            return CheckoutResult(
                sale_id=existing.id,
                doc_no=existing.doc_no,
                total=existing.total,
                paid_total=existing.paid_total,
                due_total=existing.due_total,
                change_amount=Money.zero(),
            )
        shift = self._required_shift(session, actor=actor, allow_stale_shift=allow_stale_shift)
        business_date = shift.business_date
        customer: Customer | None = None
        if payment_type == "credit":
            if customer_id is None:
                raise ValidationError("البيع الآجل يتطلب عميلًا")
            customer = session.get(Customer, customer_id)
            if customer is None or not customer.is_active:
                raise ValidationError("العميل غير موجود أو غير نشط")
        elif customer_id is not None:
            customer = session.get(Customer, customer_id)

        totals = cart.totals()
        if down_payment < Money.zero():
            raise ValidationError("الدفعة المقدمة لا تكون سالبة")
        if payments is None and payment_type == "credit" and down_payment > totals.total:
            raise ValidationError("الدفعة المقدمة أكبر من إجمالي الفاتورة")
        _tax_bp_for_session(session)
        plan = _payment_plan(
            payment_type=payment_type,
            total=totals.total,
            down_payment=down_payment,
            tendered=tendered,
            payments=payments,
        )
        paid_total = Money.sum([applied for _method, applied, _offered, _change, _ref in plan])
        due = totals.total - paid_total if payment_type == "credit" else Money.zero()
        change = Money.sum(
            [tender_change for _method, _applied, _offered, tender_change, _ref in plan]
        )
        if (
            payment_type == "credit"
            and customer is not None
            and customer.credit_limit is not None
            and customer.credit_limit > Money.zero()
        ):
            exposure = customer.balance + due
            if exposure > customer.credit_limit and not (
                actor.can(CUSTOMERS_CREDIT_LIMIT) and override_reason.strip()
            ):
                raise ValidationError(
                    f"تحذير: الفاتورة تتجاوز حد الائتمان للعميل {customer.name_ar}. "
                    f"الرصيد الحالي: {money_text(customer.balance)}، "
                    f"حد الائتمان: {money_text(customer.credit_limit)}، "
                    f"المستحق بعد الفاتورة: {money_text(exposure)}. "
                    "يلزم صلاحية تجاوز حد الائتمان وسبب مكتوب."
                )

        sale = Sale(
            uid=cart.uid,
            doc_no=next_sequence(session, "SAL"),
            business_date=business_date,
            cashier_id=actor.user_id,
            shift_id=shift.id,
            customer_id=customer.id if customer else None,
            type=payment_type,
            subtotal=totals.subtotal,
            line_discount_total=totals.line_discount_total,
            invoice_discount=totals.invoice_discount,
            tax_total=totals.tax_total,
            taxable_total=totals.taxable_total,
            rounding_adj=totals.rounding_adj,
            total=totals.total,
            paid_total=Money.zero(),
            due_total=Money.zero(),
            payment_status="unpaid",
            status="posted",
            notes=notes.strip() or cart.notes,
            created_at=utc_now_iso(),
        )
        session.add(sale)
        session.flush()

        prepared: list[tuple[CartItem, Product, ProductUnit, str, int, LineAmounts]] = []
        for item in cart.items:
            product = session.get(Product, item.product_id)
            unit = session.get(ProductUnit, item.unit_id)
            if product is None or unit is None or unit.product_id != product.id:
                raise NotFoundError("أحد بنود الفاتورة يشير إلى صنف غير موجود")
            if item.unit_price != unit.retail_price and not actor.can(SALES_PRICE_OVERRIDE):
                raise ValidationError(
                    f"تعديل سعر الصنف {product.name_ar} يتطلب صلاحية تعديل الأسعار"
                )
            if item.unit_price != unit.retail_price and not price_override_reason.strip():
                raise ValidationError("سبب تعديل السعر مطلوب")
            ensure_tradeable_for_sale(product.name_ar, product.trade_status)
            tax_category = normalize_tax_category(item.tax_category)
            item_tax_rate_bp = item.tax_rate_bp
            line_rate = tax_rate_from_bp(item_tax_rate_bp) if item_tax_rate_bp else item.tax_rate
            amounts = calculate_line(
                unit_price=item.unit_price,
                quantity=item.qty_units,
                unit_cost=product.cost_wac,
                discount=item.discount,
                tax_rate=line_rate,
                tax_category=tax_category,
            )
            prepared.append((item, product, unit, tax_category, item_tax_rate_bp, amounts))

        for item, product, unit, tax_category, item_tax_rate_bp, amounts in prepared:
            qty_base = convert_to_base_quantity(item.qty_units, unit.factor_to_base)
            # Expiry is a real-time hard block: it must not depend on how long a
            # shift has been left open, a scheduled job, or a restart.
            business_day = self._clock.today()
            candidates = self._inventory.batch_candidates(session, product.id)
            allocations = allocate_fefo(candidates, qty_base, business_day)
            if not allocations.is_complete:
                expired = _sellable_expired(candidates, business_day)
                if expired:
                    raise StockFailure(
                        f"لا يمكن بيع {product.name_ar}: "
                        f"{_expired_details(expired)} منتهية الصلاحية. "
                        "التشغيلات المنتهية لا تدخل في المخزون القابل للبيع، "
                        "ولا يمكن تجاوز حظر الصلاحية برصيد سالب أو بأي صلاحية إدارية. "
                        f"المتاح الصالح: {allocations.allocated} والمطلوب: {qty_base}."
                    )
                if not (actor.can(INVENTORY_NEGATIVE_OVERRIDE) and override_reason.strip()):
                    raise StockFailure(
                        f"الكمية المتاحة من {product.name_ar} غير كافية. "
                        f"المتاح: {allocations.allocated} والمطلوب: {qty_base}. "
                        "تجاوز الرصيد السالب يحتاج صلاحية وسببًا."
                    )
            sale_item = SaleItem(
                sale_id=sale.id,
                product_id=product.id,
                unit_id=unit.id,
                factor=unit.factor_to_base,
                qty_units=item.qty_units,
                qty_base=qty_base,
                unit_price=item.unit_price,
                unit_cost_wac=product.cost_wac,
                line_discount=amounts.discount,
                line_tax=amounts.tax,
                tax_category=tax_category,
                tax_rate_bp=item_tax_rate_bp,
                line_total=amounts.line_total,
                cost_total=amounts.cost_total,
            )
            session.add(sale_item)
            session.flush()
            for allocation in allocations.allocations:
                batch = session.get(Batch, allocation.batch_id)
                if batch is None:
                    raise NotFoundError("تشغيلة المخزون غير موجودة")
                apply_stock_delta(
                    session,
                    product=product,
                    batch=batch,
                    delta=-allocation.quantity,
                    movement_type="sale",
                    actor_id=actor.user_id,
                    business_date=business_date,
                    ref_type="sale",
                    ref_id=sale.id,
                    shift_id=shift.id,
                )
                session.add(
                    SaleItemBatch(
                        sale_item_id=sale_item.id,
                        batch_id=batch.id,
                        qty_base=allocation.quantity,
                        unit_cost_base=batch.unit_cost_base,
                    )
                )
            if not allocations.is_complete:
                shortage = get_or_create_shortage_batch(
                    session, product, actor_id=actor.user_id, business_date=business_date
                )
                apply_stock_delta(
                    session,
                    product=product,
                    batch=shortage,
                    delta=-allocations.shortfall,
                    movement_type="sale",
                    actor_id=actor.user_id,
                    business_date=business_date,
                    ref_type="sale",
                    ref_id=sale.id,
                    shift_id=shift.id,
                    unit_cost=product.cost_wac,
                    reason=override_reason,
                )
                session.add(
                    SaleItemBatch(
                        sale_item_id=sale_item.id,
                        batch_id=shortage.id,
                        qty_base=allocations.shortfall,
                        unit_cost_base=product.cost_wac,
                    )
                )
                from pharmadesk.infrastructure.persistence.models import (
                    NegativeStockOverride,
                )

                session.add(
                    NegativeStockOverride(
                        uid=new_uid(),
                        sale_item_id=sale_item.id,
                        product_id=product.id,
                        requested_qty_base=qty_base,
                        available_qty_base=allocations.allocated,
                        shortage_qty_base=allocations.shortfall,
                        reason=override_reason,
                        user_id=actor.user_id,
                        ts=utc_now_iso(),
                    )
                )
                write_audit(
                    session,
                    actor=actor,
                    action="sale.negative_override",
                    entity_type="sale_item",
                    entity_uid=sale.uid,
                    after={
                        "product": product.name_ar,
                        "requested": str(qty_base),
                        "available": str(allocations.allocated),
                        "shortage": str(allocations.shortfall),
                    },
                    reason=override_reason,
                )

        # Payments are recorded only for money actually received.  A split
        # payment writes one immutable Payment row per allocated tender, and
        # only the cash share enters the drawer.
        cash_category = "sale" if payment_type == "cash" else "sale_down_payment"
        for method, applied, offered, tender_change, reference in plan:
            session.add(
                Payment(
                    uid=new_uid(),
                    direction="in",
                    method=method,
                    amount=applied,
                    tendered=offered,
                    change_amount=tender_change,
                    reference=reference,
                    sale_id=sale.id,
                    shift_id=shift.id,
                    ts=utc_now_iso(),
                    user_id=actor.user_id,
                )
            )
            if method == "cash":
                record_cash_movement(
                    session,
                    actor=actor,
                    shift_id=shift.id,
                    direction="in",
                    amount=applied,
                    category=cash_category,
                    ref_type="sale",
                    ref_id=sale.id,
                )
        sale.paid_total = paid_total
        credit_ledger: CustomerLedger | None = None
        if payment_type == "cash":
            sale.due_total = Money.zero()
            sale.payment_status = "paid"
        else:
            sale.due_total = due
            sale.payment_status = (
                "paid" if due.is_zero() else ("partial" if paid_total > Money.zero() else "unpaid")
            )
            if customer is not None:
                credit_ledger = CustomerLedger(
                    uid=new_uid(),
                    customer_id=customer.id,
                    ts=utc_now_iso(),
                    business_date=business_date,
                    entry_type="sale",
                    debit=totals.total,
                    credit=paid_total,
                    ref_type="sale",
                    ref_id=sale.id,
                    user_id=actor.user_id,
                    notes=sale.doc_no,
                )
                session.add(credit_ledger)
                customer.balance = customer.balance + due
            if due > Money.zero() and override_reason.strip():
                write_audit(
                    session,
                    actor=actor,
                    action="sale.credit_limit_override",
                    entity_type="customer",
                    entity_uid=customer.uid if customer else "",
                    after={"due": str(due)},
                    reason=override_reason,
                )
        session.flush()
        sale_audit = write_audit(
            session,
            actor=actor,
            action="sale.post",
            entity_type="sale",
            entity_uid=sale.uid,
            after={
                "doc_no": sale.doc_no,
                "type": payment_type,
                "total": str(sale.total),
                "paid": str(sale.paid_total),
                "due": str(sale.due_total),
            },
            reason=price_override_reason,
        )
        if credit_ledger is not None and customer is not None:
            record_credit_transaction(
                session,
                credit_ledger,
                balance_after=customer.balance,
                audit_log_id=sale_audit.id,
            )
        return CheckoutResult(
            sale_id=sale.id,
            doc_no=sale.doc_no,
            total=sale.total,
            paid_total=sale.paid_total,
            due_total=sale.due_total,
            change_amount=change,
        )

    def _required_shift(
        self,
        session: Session,
        *,
        actor: Actor | None = None,
        allow_stale_shift: bool = False,
    ) -> Shift:
        # Cash reconciliation is mandatory in the first release; the setting is
        # kept for a future "sales without shift" mode but not enabled by default.
        shift = open_shift(session)
        if shift is None:
            raise ShiftRequiredError("افتح وردية أولًا قبل تسجيل المبيعات")
        today = self._clock.today().isoformat()
        if shift.business_date < today:
            if allow_stale_shift and actor is not None and actor.can(SHIFT_CLOSE):
                write_audit(
                    session,
                    actor=actor,
                    action="shift.stale_override",
                    entity_type="shift",
                    entity_uid=shift.uid,
                    after={"shift_business_date": shift.business_date, "today": today},
                    reason="متابعة البيع على وردية يوم سابق بتأكيد مدير (OD-40)",
                )
                return shift
            raise ShiftRequiredError(
                f"الوردية المفتوحة بتاريخ قديم ({shift.business_date} بينما اليوم {today}). "
                "أغلق الوردية القديمة وافتح وردية جديدة لليوم قبل تسجيل المبيعات، "
                "أو استخدم تأكيد مدير."
            )
        return shift

    # ----------------------------------------------------------------- void
    def void_sale(self, actor: Actor, sale_id: int, reason: str) -> None:
        require(actor, SALES_VOID)
        if not reason.strip():
            raise ValidationError("سبب إلغاء الفاتورة مطلوب")
        with self._db.write_transaction() as session:
            self._check_clock(session, actor, "sale.void")
            self._void_in_session(session, actor, sale_id, reason)

    def _void_in_session(self, session: Session, actor: Actor, sale_id: int, reason: str) -> None:
        sale = session.get(Sale, sale_id)
        if sale is None:
            raise NotFoundError("الفاتورة غير موجودة")
        if sale.status != "posted":
            raise ValidationError("الفاتورة ملغاة بالفعل أو غير مرحّلة")
        posted_return = session.scalar(
            select(SaleReturn.id)
            .where(SaleReturn.sale_id == sale_id, SaleReturn.status == "posted")
            .limit(1)
        )
        if posted_return is not None:
            # Voiding re-reverses every sold unit and refunds ``paid_total`` in
            # full.  Once a return is posted, part of that quantity and money was
            # already reversed, so a void would double-count both and corrupt the
            # customer ledger and the reports.  Reversal architecture is out of
            # scope for this release, so the operation is refused outright.
            raise ValidationError(
                "لا يمكن إلغاء فاتورة عليها مرتجع مسجّل. "
                "استخدم مرتجع البيع لتعديل الكميات أو المبالغ بدلًا من إلغاء الفاتورة."
            )
        allocated = session.scalar(
            select(CustomerPaymentAllocation.id)
            .where(CustomerPaymentAllocation.sale_id == sale_id)
            .limit(1)
        )
        if allocated is not None:
            raise ValidationError("لا يمكن إلغاء فاتورة تم تخصيص تحصيل لها. استخدم مرتجع البيع.")
        shift = open_shift(session)
        if shift is None:
            raise ShiftRequiredError("افتح وردية أولًا لاسترداد النقدية")
        # The expiry safety decision is real-time and must not depend on how long
        # the shift has been left open.  A shift that crosses midnight keeps its
        # original ``business_date`` for accounting, but a void performed after
        # midnight must still quarantine a batch that expired in the meantime.
        business_day = self._clock.today()
        items = session.scalars(select(SaleItem).where(SaleItem.sale_id == sale.id)).all()
        for item in items:
            product = session.get(Product, item.product_id)
            if product is None:
                raise NotFoundError("الصنف غير موجود")
            links = session.scalars(
                select(SaleItemBatch).where(SaleItemBatch.sale_item_id == item.id)
            ).all()
            for link in links:
                batch = session.get(Batch, link.batch_id)
                if batch is None:
                    raise NotFoundError("تشغيلة المرتجع غير موجودة")
                apply_stock_delta(
                    session,
                    product=product,
                    batch=batch,
                    delta=link.qty_base,
                    movement_type="sale_void",
                    actor_id=actor.user_id,
                    business_date=shift.business_date,
                    ref_type="sale_void",
                    ref_id=sale.id,
                    shift_id=shift.id,
                    reason=reason,
                )
                if _is_unsafe_batch(batch, business_day):
                    # A cancelled sale must not make expired/damaged stock
                    # sellable again.  It stays physically in stock, quarantined.
                    batch.status = "quarantined"
        if sale.paid_total > Money.zero():
            original = _original_tenders(session, sale)
            methods = _ordered_methods(original)
            if methods:
                shares = allocate_proportionally(
                    sale.paid_total, [original[method] for method in methods], places=4
                )
                for method, share in zip(methods, shares, strict=True):
                    if share <= Money.zero():
                        continue
                    session.add(
                        Payment(
                            uid=new_uid(),
                            direction="out",
                            method=method,
                            amount=share,
                            sale_id=sale.id,
                            shift_id=shift.id,
                            ts=utc_now_iso(),
                            user_id=actor.user_id,
                        )
                    )
                    if method == "cash":
                        record_cash_movement(
                            session,
                            actor=actor,
                            shift_id=shift.id,
                            direction="out",
                            amount=share,
                            category="sale_void",
                            ref_type="sale",
                            ref_id=sale.id,
                            notes=reason,
                        )
            else:
                session.add(
                    Payment(
                        uid=new_uid(),
                        direction="out",
                        method="cash",
                        amount=sale.paid_total,
                        sale_id=sale.id,
                        shift_id=shift.id,
                        ts=utc_now_iso(),
                        user_id=actor.user_id,
                    )
                )
                record_cash_movement(
                    session,
                    actor=actor,
                    shift_id=shift.id,
                    direction="out",
                    amount=sale.paid_total,
                    category="sale_void",
                    ref_type="sale",
                    ref_id=sale.id,
                    notes=reason,
                )
        void_ledger: CustomerLedger | None = None
        void_customer: Customer | None = None
        if sale.customer_id is not None and sale.type == "credit":
            customer = session.get(Customer, sale.customer_id)
            if customer is not None:
                void_ledger = CustomerLedger(
                    uid=new_uid(),
                    customer_id=customer.id,
                    ts=utc_now_iso(),
                    business_date=shift.business_date,
                    entry_type="void",
                    debit=sale.paid_total,
                    credit=sale.total,
                    ref_type="sale_void",
                    ref_id=sale.id,
                    user_id=actor.user_id,
                    notes=reason,
                )
                session.add(void_ledger)
                customer.balance = customer.balance - sale.due_total
                void_customer = customer
        sale.status = "voided"
        sale.due_total = Money.zero()
        void_audit = write_audit(
            session,
            actor=actor,
            action="sale.void",
            entity_type="sale",
            entity_uid=sale.uid,
            before={"status": "posted"},
            after={"status": "voided", "refund": str(sale.paid_total)},
            reason=reason,
        )
        if void_ledger is not None and void_customer is not None:
            record_credit_transaction(
                session,
                void_ledger,
                balance_after=void_customer.balance,
                audit_log_id=void_audit.id,
            )

    # --------------------------------------------------------------- returns
    def list_sale_returns(
        self,
        *,
        actor: Actor,
        sale_id: int | None = None,
        limit: int = 500,
    ) -> list[SaleReturnRow]:
        require(actor, SALES_READ)
        with self._db.read() as session:
            query = (
                select(SaleReturn, User)
                .join(User, User.id == SaleReturn.user_id)
                .order_by(SaleReturn.id.desc())
                .limit(limit)
            )
            if sale_id is not None:
                query = query.where(SaleReturn.sale_id == sale_id)
            rows = session.execute(query).all()
            return [
                SaleReturnRow(
                    id=return_doc.id,
                    doc_no=return_doc.doc_no,
                    sale_id=return_doc.sale_id,
                    business_date=return_doc.business_date,
                    ts=return_doc.ts,
                    total=return_doc.total,
                    refund_mode=return_doc.refund_mode,
                    refund_amount=return_doc.refund_amount,
                    reason=return_doc.reason,
                    status=return_doc.status,
                    user_name=user.full_name,
                    reversed_at=return_doc.reversed_at,
                    reversal_reason=return_doc.reversal_reason,
                    tax_total=return_doc.tax_total,
                )
                for return_doc, user in rows
            ]

    def return_sale(
        self,
        actor: Actor,
        *,
        sale_id: int,
        lines: list[ReturnLineInput],
        refund_mode: str = "cash",
        reason: str,
    ) -> int:
        require(actor, SALES_RETURN)
        if not reason.strip():
            raise ValidationError("سبب مرتجع البيع مطلوب")
        if not lines:
            raise ValidationError("حدد بندًا واحدًا على الأقل للمرتجع")
        if refund_mode not in {"cash", "credit_note", "original"}:
            raise ValidationError("طريقة الاسترداد غير صالحة")
        with self._db.write_transaction() as session:
            self._check_clock(session, actor, "sale.return")
            return self._return_in_session(
                session,
                actor,
                sale_id=sale_id,
                lines=lines,
                refund_mode=refund_mode,
                reason=reason,
            )

    def _return_in_session(
        self,
        session: Session,
        actor: Actor,
        *,
        sale_id: int,
        lines: list[ReturnLineInput],
        refund_mode: str,
        reason: str,
    ) -> int:
        sale = session.get(Sale, sale_id)
        if sale is None:
            raise NotFoundError("الفاتورة غير موجودة")
        if sale.status != "posted":
            raise ValidationError("لا يمكن إرجاع فاتورة غير مرحّلة أو ملغاة أو سبق إرجاعها بالكامل")
        shift = open_shift(session)
        if shift is None:
            raise ShiftRequiredError("افتح وردية أولًا لتسجيل مرتجع البيع")
        business_day = self._clock.today()

        sale_items = session.scalars(
            select(SaleItem).where(SaleItem.sale_id == sale.id).order_by(SaleItem.id)
        ).all()
        if not sale_items:
            raise ValidationError("لا توجد بنود قابلة للإرجاع في الفاتورة")
        items_by_id = {item.id: item for item in sale_items}
        paid_values = [item.line_total + item.line_tax for item in sale_items]
        try:
            discount_shares = allocate_proportionally(sale.invoice_discount, paid_values)
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc
        discount_by_item = {
            item.id: share for item, share in zip(sale_items, discount_shares, strict=True)
        }
        net_value_by_item = {
            item.id: item.line_total + item.line_tax - discount_by_item[item.id]
            for item in sale_items
        }
        prior_tenders = _previous_tender_refunds(session, sale.id)
        original_tenders, remaining_tenders = _remaining_tenders(session, sale)
        previous_tender_refunded = Money.sum(list(prior_tenders.values()))
        refundable_cash = Money.sum(list(remaining_tenders.values()))
        due_before = sale.due_total

        return_doc = SaleReturn(
            uid=new_uid(),
            doc_no=next_sequence(session, "RET"),
            sale_id=sale.id,
            ts=utc_now_iso(),
            business_date=shift.business_date,
            refund_mode=refund_mode,
            refund_amount=Money.zero(),
            reason=reason.strip(),
            user_id=actor.user_id,
            shift_id=shift.id,
            status="posted",
        )
        session.add(return_doc)
        session.flush()
        returned_total = Money.zero()
        returned_tax_total = Money.zero()
        restock_inspections: list[str] = []
        audit_lines: list[dict[str, object]] = []
        for requested in lines:
            item = items_by_id.get(requested.sale_item_id)
            if item is None or item.sale_id != sale.id:
                raise NotFoundError("بند الفاتورة غير موجود ضمن هذه الفاتورة")
            if requested.disposition not in {"restock", "quarantine", "destroy"}:
                raise ValidationError(
                    "مصير بند المرتجع غير صالح. استخدم restock أو quarantine أو destroy."
                )
            previous = session.scalar(
                select(func.sum(SaleReturnItem.qty_base))
                .join(SaleReturn, SaleReturn.id == SaleReturnItem.return_id)
                .where(
                    SaleReturnItem.sale_item_id == item.id,
                    SaleReturn.sale_id == sale.id,
                    SaleReturn.status == "posted",
                )
            )
            previously_returned = quantity_from_sum(previous)
            remaining = item.qty_base - previously_returned
            qty_base = convert_to_base_quantity(requested.qty_units, item.factor)
            if qty_base <= Quantity.zero():
                raise ValidationError("كمية المرتجع يجب أن تكون أكبر من صفر.")
            if qty_base > remaining:
                raise ValidationError(
                    f"كمية المرتجع أكبر من الكمية المتبقية القابلة للإرجاع: {remaining}"
                )
            already_refunded = money_from_sum(
                session.scalar(
                    select(func.coalesce(func.sum(SaleReturnItem.refund_amount), 0))
                    .join(SaleReturn, SaleReturn.id == SaleReturnItem.return_id)
                    .where(
                        SaleReturnItem.sale_item_id == item.id,
                        SaleReturn.sale_id == sale.id,
                        SaleReturn.status == "posted",
                    )
                )
                or 0
            )
            already_tax_refunded = money_from_sum(
                session.scalar(
                    select(func.coalesce(func.sum(SaleReturnItem.tax_amount), 0))
                    .join(SaleReturn, SaleReturn.id == SaleReturnItem.return_id)
                    .where(
                        SaleReturnItem.sale_item_id == item.id,
                        SaleReturn.sale_id == sale.id,
                        SaleReturn.status == "posted",
                    )
                )
                or 0
            )
            net_value = net_value_by_item[item.id]
            cumulative_qty = previously_returned + qty_base
            cumulative_refund = prorate_money(net_value, cumulative_qty, item.qty_base, places=4)
            if cumulative_qty == item.qty_base:
                cumulative_refund = net_value
            refund = cumulative_refund - already_refunded
            if refund < Money.zero():
                refund = Money.zero()
            cumulative_tax = prorate_money(item.line_tax, cumulative_qty, item.qty_base, places=4)
            if cumulative_qty == item.qty_base:
                cumulative_tax = item.line_tax
            tax_now = cumulative_tax - already_tax_refunded
            if tax_now < Money.zero():
                tax_now = Money.zero()
            links = session.scalars(
                select(SaleItemBatch).where(SaleItemBatch.sale_item_id == item.id)
            ).all()
            if not links:
                raise NotFoundError("تعذّر العثور على تخصيص دفعات لبند الفاتورة")
            returned_rows = session.execute(
                select(SaleReturnItem.batch_id, func.sum(SaleReturnItem.qty_base))
                .join(SaleReturn, SaleReturn.id == SaleReturnItem.return_id)
                .where(
                    SaleReturnItem.sale_item_id == item.id,
                    SaleReturn.sale_id == sale.id,
                    SaleReturn.status == "posted",
                )
                .group_by(SaleReturnItem.batch_id)
            ).all()
            returned_by_batch = {
                batch_id: quantity_from_sum(total) for batch_id, total in returned_rows
            }
            product = session.get(Product, item.product_id)
            if product is None:
                raise NotFoundError("الصنف غير موجود")
            still_to_place = qty_base
            placements: list[tuple[Batch, Quantity, str]] = []
            for link in links:
                if still_to_place <= Quantity.zero():
                    break
                already_from_batch = returned_by_batch.get(link.batch_id, Quantity.zero())
                remaining_from_batch = link.qty_base - already_from_batch
                if remaining_from_batch <= Quantity.zero():
                    continue
                take = min(still_to_place, remaining_from_batch)
                batch = session.get(Batch, link.batch_id)
                if batch is None:
                    raise NotFoundError("تشغيلة السحب المخصصة للمرتجع غير موجودة")
                disposition = requested.disposition
                unsafe = _is_unsafe_batch(batch, business_day)
                if disposition == "restock" and unsafe:
                    disposition = "quarantine"
                if disposition == "restock":
                    if not actor.can(INVENTORY_RESTOCK_AFTER_INSPECTION):
                        raise ValidationError(
                            "إعادة المرتجع إلى المخزون القابل للبيع تتطلب صلاحية "
                            "«إعادة مرتجع بعد فحص موثق»."
                        )
                    inspection_reference = requested.inspection_reference.strip()
                    if not inspection_reference:
                        raise ValidationError(
                            "إعادة المرتجع إلى المخزون القابل للبيع تتطلب مرجع فحص موثق."
                        )
                    restock_inspections.append(inspection_reference)
                if disposition != "destroy":
                    apply_stock_delta(
                        session,
                        product=product,
                        batch=batch,
                        delta=take,
                        movement_type="sale_return",
                        actor_id=actor.user_id,
                        business_date=shift.business_date,
                        ref_type="sale_return",
                        ref_id=return_doc.id,
                        shift_id=shift.id,
                        reason=reason,
                    )
                    if disposition == "quarantine" or unsafe:
                        batch.status = "quarantined"
                placements.append((batch, take, disposition))
                still_to_place = still_to_place - take
            if still_to_place > Quantity.zero():
                raise NotFoundError("تعذّر سحب كمية المرتجع من دفعات الفاتورة الأصلية")
            weights = [Money(take.amount) for _batch, take, _disposition in placements]
            refund_shares = allocate_proportionally(refund, weights, places=4)
            tax_shares = allocate_proportionally(tax_now, weights, places=4)
            for (batch, take, disposition), share, tax_share in zip(
                placements, refund_shares, tax_shares, strict=True
            ):
                session.add(
                    SaleReturnItem(
                        return_id=return_doc.id,
                        sale_item_id=item.id,
                        product_id=item.product_id,
                        batch_id=batch.id,
                        qty_base=take,
                        unit_price=item.unit_price,
                        refund_amount=share,
                        tax_amount=tax_share,
                        disposition=disposition,
                    )
                )
            returned_total = returned_total + refund
            returned_tax_total = returned_tax_total + tax_now
            audit_lines.append(
                {
                    "sale_item_id": str(item.id),
                    "product_id": str(item.product_id),
                    "line_total": str(item.line_total),
                    "line_tax": str(item.line_tax),
                    "tax_category": normalize_tax_category(item.tax_category),
                    "tax_rate_bp": str(item.tax_rate_bp),
                    "allocated_invoice_discount": str(discount_by_item[item.id]),
                    "net_value": str(net_value),
                    "previously_returned": str(previously_returned),
                    "returned_now": str(qty_base),
                    "cumulative_returned": str(cumulative_qty),
                    "cumulative_refund": str(cumulative_refund),
                    "previously_refunded": str(already_refunded),
                    "refund_now": str(refund),
                    "previously_tax_refunded": str(already_tax_refunded),
                    "cumulative_tax": str(cumulative_tax),
                    "tax_now": str(tax_now),
                }
            )
        return_doc.total = returned_total
        return_doc.tax_total = returned_tax_total
        receivable_reduction = Money.zero()
        return_ledger: CustomerLedger | None = None
        return_customer: Customer | None = None
        if sale.type == "credit" and sale.customer_id is not None:
            customer = session.get(Customer, sale.customer_id)
            if customer is not None:
                receivable_reduction = min(returned_total, due_before)
                if receivable_reduction > Money.zero():
                    return_ledger = CustomerLedger(
                        uid=new_uid(),
                        customer_id=customer.id,
                        ts=utc_now_iso(),
                        business_date=shift.business_date,
                        entry_type="return",
                        debit=Money.zero(),
                        credit=receivable_reduction,
                        ref_type="sale_return",
                        ref_id=return_doc.id,
                        user_id=actor.user_id,
                        notes=reason,
                    )
                    session.add(return_ledger)
                    customer.balance = customer.balance - receivable_reduction
                    return_customer = customer
                    sale.due_total = sale.due_total - receivable_reduction
                    sale.payment_status = (
                        "paid"
                        if sale.due_total.is_zero()
                        else ("partial" if sale.paid_total > Money.zero() else "unpaid")
                    )
        cash_part = returned_total - receivable_reduction
        refunds: list[tuple[str, Money]] = []
        if refund_mode == "credit_note":
            if returned_total > receivable_reduction:
                raise ValidationError(
                    "إشعار الدائن لا يكفي لاسترداد الجزء النقدي من الفاتورة لأنه "
                    "يتجاوز المتبقي من المستحق على العميل. استخدم وسيلة استرداد "
                    "مناسبة أو راجع سياسة الاسترداد (OD-29)."
                )
        elif refund_mode == "cash":
            original_methods = [m for m, v in original_tenders.items() if v > Money.zero()]
            if any(method != "cash" for method in original_methods):
                raise ValidationError(
                    "الاسترداد النقدي غير مسموح لأن الفاتورة تحتوي على دفعات غير نقدية. "
                    "استخدم الإرجاع بنفس وسائل الدفع الأصلية."
                )
            if cash_part > refundable_cash:
                raise ValidationError(
                    "المبلغ النقدي المطلوب استرداده يتجاوز النقد المتبقي القابل للاسترداد. "
                    f"المطلوب: {cash_part} المتاح: {refundable_cash}. "
                    "راجع سياسة الاسترداد (OD-29)."
                )
            if cash_part > Money.zero():
                refunds = [("cash", cash_part)]
        else:
            if cash_part > refundable_cash:
                raise ValidationError(
                    "المبلغ النقدي المطلوب استرداده يتجاوز النقد المتبقي القابل للاسترداد. "
                    f"المطلوب: {cash_part} المتاح: {refundable_cash}. "
                    "راجع سياسة الاسترداد (OD-29)."
                )
            if cash_part > Money.zero():
                methods = _ordered_methods(
                    {m: v for m, v in remaining_tenders.items() if v > Money.zero()}
                )
                if not methods:
                    raise ValidationError(
                        "لا توجد أرصدة وسائل دفع متبقية كافية لاسترداد الجزء النقدي (OD-29)."
                    )
                shares = allocate_proportionally(
                    cash_part, [remaining_tenders[m] for m in methods], places=4
                )
                refunds = [
                    (method, share)
                    for method, share in zip(methods, shares, strict=True)
                    if share > Money.zero()
                ]
        for method, amount in refunds:
            session.add(
                Payment(
                    uid=new_uid(),
                    direction="out",
                    method=method,
                    amount=amount,
                    sale_id=sale.id,
                    sale_return_id=return_doc.id,
                    shift_id=shift.id,
                    ts=utc_now_iso(),
                    user_id=actor.user_id,
                )
            )
        cash_refund = Money.sum([amount for method, amount in refunds if method == "cash"])
        total_refunded = Money.sum([amount for _method, amount in refunds])
        if cash_refund > Money.zero():
            record_cash_movement(
                session,
                actor=actor,
                shift_id=shift.id,
                direction="out",
                amount=cash_refund,
                category="sale_return",
                ref_type="sale_return",
                ref_id=return_doc.id,
                notes=reason,
            )
        return_doc.refund_amount = total_refunded
        return_audit = write_audit(
            session,
            actor=actor,
            action="sale.return",
            entity_type="sale_return",
            entity_uid=return_doc.uid,
            after={
                "total": str(returned_total),
                "cash_refund": str(cash_refund),
                "refund_total": str(total_refunded),
                "receivable_reduction": str(receivable_reduction),
                "invoice_discount": str(sale.invoice_discount),
                "paid_total": str(sale.paid_total),
                "previous_cash_refund": str(previous_tender_refunded),
                "refundable_cash_before": str(refundable_cash),
                "due_before": str(due_before),
                "due_after": str(sale.due_total),
                "tax_total": str(returned_tax_total),
                "tender_refunds": [
                    {"method": method, "amount": str(amount)} for method, amount in refunds
                ],
                "original_tenders": {
                    method: str(amount) for method, amount in original_tenders.items()
                },
                "tender_balances_before": {
                    method: str(amount) for method, amount in remaining_tenders.items()
                },
                "lines": audit_lines,
                "restock_inspections": "; ".join(restock_inspections),
            },
            reason=reason,
        )
        if return_ledger is not None and return_customer is not None:
            record_credit_transaction(
                session,
                return_ledger,
                balance_after=return_customer.balance,
                audit_log_id=return_audit.id,
            )
        return return_doc.id

    def reverse_sale_return(
        self,
        actor: Actor,
        return_id: int,
        *,
        reason: str,
    ) -> int:
        """Reverse one posted sale return without deleting the original document.

        Stock is deducted from the same batches, the customer receivable is
        restored by the credit portion, and a cash refund is returned to the
        open shift as a cash-in movement.  Repeating the call on an already
        reversed return returns its id without writing anything.
        """
        require(actor, SALES_RETURN_REVERSE)
        if not reason.strip():
            raise ValidationError("سبب عكس مرتجع البيع مطلوب")
        with self._db.write_transaction() as session:
            self._check_clock(session, actor, "sale.return.reverse")
            return_doc = session.get(SaleReturn, return_id)
            if return_doc is None:
                raise NotFoundError("مرتجع البيع غير موجود")
            if return_doc.status == "reversed":
                return return_doc.id
            if return_doc.status != "posted":
                raise ValidationError("لا يمكن عكس مرتجع بيع غير مرحّل")
            sale = session.get(Sale, return_doc.sale_id)
            if sale is None:
                raise NotFoundError("الفاتورة غير موجودة")
            if sale.status != "posted":
                raise ValidationError("لا يمكن عكس مرتجع لفاتورة ملغاة")
            items = session.scalars(
                select(SaleReturnItem)
                .where(SaleReturnItem.return_id == return_doc.id)
                .order_by(SaleReturnItem.id)
            ).all()
            if not items:
                raise ValidationError("مرتجع البيع لا يحتوي على بنود قابلة للعكس")
            if any(item.disposition == "destroy" for item in items):
                raise ValidationError(
                    "لا يمكن عكس مرتجع البيع لأنه يحتوي على بند إتلاف. "
                    "الإتلاف لا يعيد البضاعة إلى المخزون، لذلك يُرفض عكس المستند بالكامل."
                )
            if any(item.disposition not in {"restock", "quarantine"} for item in items):
                raise ValidationError("مصير بند مرتجع البيع غير صالح للعكس")
            out_rows = session.scalars(
                select(Payment)
                .where(
                    Payment.sale_return_id == return_doc.id,
                    Payment.direction == "out",
                )
                .order_by(Payment.id)
            ).all()
            refund_by_method: dict[str, Money] = {}
            linked_total = Money.zero()
            for payment in out_rows:
                _add_tender(refund_by_method, payment.method, payment.amount)
                linked_total = linked_total + payment.amount
            legacy_unlinked = return_doc.refund_amount - linked_total
            if legacy_unlinked > Money.zero():
                _add_tender(refund_by_method, "cash", legacy_unlinked)
            tender_refunded = Money.sum(list(refund_by_method.values()))
            cash_part = refund_by_method.get("cash", Money.zero())
            receivable_part = return_doc.total - tender_refunded
            if cash_part < Money.zero() or receivable_part < Money.zero():
                raise ValidationError("قيم مرتجع البيع غير متسقة ولا يمكن عكسها")
            shift: Shift | None = open_shift(session)
            if cash_part > Money.zero() and shift is None:
                raise ShiftRequiredError("افتح وردية أولًا لعكس الاسترداد النقدي للمرتجع")
            payment_shift_id: int | None = None
            if shift is not None:
                payment_shift_id = shift.id
            elif out_rows:
                payment_shift_id = out_rows[0].shift_id
            elif return_doc.shift_id is not None:
                payment_shift_id = return_doc.shift_id
            else:
                payment_shift_id = sale.shift_id
            if refund_by_method and payment_shift_id is None:
                raise ShiftRequiredError("افتح وردية أولًا لتسجيل قيود عكس مرتجع البيع")
            customer: Customer | None = None
            if receivable_part > Money.zero():
                if sale.type != "credit" or sale.customer_id is None:
                    raise ValidationError("مرتجع البيع يحتوي على جزء آجل دون فاتورة بيع آجلة صالحة")
                customer = session.get(Customer, sale.customer_id)
                if customer is None:
                    raise NotFoundError("العميل غير موجود")
            business_date = self._clock.today().isoformat()
            due_before = sale.due_total
            customer_balance_before = customer.balance if customer is not None else Money.zero()
            stock_lines: list[dict[str, str]] = []
            for item in items:
                batch = session.get(Batch, item.batch_id)
                if batch is None:
                    raise NotFoundError("تشغيلة المرتجع غير موجودة")
                product = session.get(Product, item.product_id)
                if product is None:
                    raise NotFoundError("الصنف غير موجود")
                qty_before = batch.qty_on_hand_base
                apply_stock_delta(
                    session,
                    product=product,
                    batch=batch,
                    delta=-item.qty_base,
                    movement_type="sale_return_reversal",
                    actor_id=actor.user_id,
                    business_date=business_date,
                    ref_type="sale_return",
                    ref_id=return_doc.id,
                    reason=reason.strip(),
                    shift_id=shift.id if shift is not None else None,
                    unit_cost=batch.unit_cost_base,
                )
                # apply_stock_delta preserves a quarantined batch as quarantined
                # and marks an emptied active batch as depleted.
                stock_lines.append(
                    {
                        "return_item_id": str(item.id),
                        "product_id": str(item.product_id),
                        "batch_id": str(item.batch_id),
                        "qty_deducted": str(item.qty_base),
                        "batch_qty_before": str(qty_before),
                        "batch_qty_after": str(batch.qty_on_hand_base),
                        "batch_status_after": batch.status,
                        "disposition": item.disposition,
                    }
                )
            reversal_ledger: CustomerLedger | None = None
            if receivable_part > Money.zero() and customer is not None:
                reversal_ledger = CustomerLedger(
                    uid=new_uid(),
                    customer_id=customer.id,
                    ts=utc_now_iso(),
                    business_date=business_date,
                    entry_type="return_reversal",
                    debit=receivable_part,
                    credit=Money.zero(),
                    ref_type="sale_return",
                    ref_id=return_doc.id,
                    user_id=actor.user_id,
                    notes=f"عكس مرتجع بيع — {reason.strip()}",
                )
                session.add(reversal_ledger)
                customer.balance = customer.balance + receivable_part
                sale.due_total = sale.due_total + receivable_part
                sale.payment_status = (
                    "paid"
                    if sale.due_total.is_zero()
                    else ("partial" if sale.paid_total > Money.zero() else "unpaid")
                )
            for method in _ordered_methods(refund_by_method):
                amount = refund_by_method[method]
                if amount <= Money.zero():
                    continue
                session.add(
                    Payment(
                        uid=new_uid(),
                        direction="in",
                        method=method,
                        amount=amount,
                        sale_id=sale.id,
                        sale_return_id=return_doc.id,
                        shift_id=payment_shift_id,
                        ts=utc_now_iso(),
                        user_id=actor.user_id,
                    )
                )
            if cash_part > Money.zero() and shift is not None:
                record_cash_movement(
                    session,
                    actor=actor,
                    shift_id=shift.id,
                    direction="in",
                    amount=cash_part,
                    category="sale_return_reversal",
                    ref_type="sale_return",
                    ref_id=return_doc.id,
                    notes=f"عكس مرتجع بيع — {reason.strip()}",
                )
            return_doc.status = "reversed"
            return_doc.reversed_at = utc_now_iso()
            return_doc.reversed_by = actor.user_id
            return_doc.reversal_reason = reason.strip()
            reversal_audit = write_audit(
                session,
                actor=actor,
                action="sale.return.reverse",
                entity_type="sale_return",
                entity_uid=return_doc.uid,
                before={
                    "status": "posted",
                    "total": str(return_doc.total),
                    "refund_amount": str(return_doc.refund_amount),
                    "due_total": str(due_before),
                    "customer_balance": str(customer_balance_before),
                },
                after={
                    "status": "reversed",
                    "total": str(return_doc.total),
                    "cash_reversed": str(cash_part),
                    "refund_reversed_total": str(tender_refunded),
                    "tenders_reversed": [
                        {"method": method, "amount": str(refund_by_method[method])}
                        for method in _ordered_methods(refund_by_method)
                        if refund_by_method[method] > Money.zero()
                    ],
                    "receivable_restored": str(receivable_part),
                    "due_total": str(sale.due_total),
                    "payment_status": sale.payment_status,
                    "customer_balance": str(customer.balance) if customer is not None else "",
                    "stock_lines": stock_lines,
                },
                reason=reason.strip(),
            )
            if reversal_ledger is not None and customer is not None:
                record_credit_transaction(
                    session,
                    reversal_ledger,
                    balance_after=customer.balance,
                    audit_log_id=reversal_audit.id,
                )
            return return_doc.id

    def expected_cash_for_shift(self, shift_id: int, *, actor: Actor) -> Money:
        require(actor, CASH_READ)
        with self._db.read() as session:
            shift = session.get(Shift, shift_id)
            if shift is None:
                raise NotFoundError("الوردية غير موجودة")
            return expected_cash(session, shift)


class PosService:
    """Barcode-driven cart orchestration used by the cashier screen."""

    def __init__(self, db: Database, clock: Clock | None = None) -> None:
        self._db = db
        self._clock = clock or SystemClock()
        self._catalog = CatalogService(db, self._clock)
        self.sales = SalesService(db, self._clock)

    def new_cart(self) -> Cart:
        return Cart(uid=new_uid())

    def expiry_alerts(
        self, actor: Actor, cart: Cart, *, warning_days: int = 90
    ) -> list[ExpiryAlert]:
        """Report near-expiry warnings and hard-block reasons for a cart.

        Near-expiry stock is still sellable and only raises a warning.  An
        ``expired=True`` alert means valid stock cannot cover the line and
        expired batches exist, so ``SalesService.post_sale`` will refuse it.
        This method mirrors the same FEFO policy for clear cashier feedback; it
        is not an alternative enforcement layer.
        """
        require(actor, SALES_CREATE)
        if cart.is_empty():
            return []
        business_date = self._clock.today()
        alerts: list[ExpiryAlert] = []
        with self._db.read() as session:
            product_ids = sorted({item.product_id for item in cart.items})
            batches_by_product = self._batches_by_product(session, product_ids)
            for item in cart.items:
                qty_base = convert_to_base_quantity(item.qty_units, item.factor)
                batches = batches_by_product.get(item.product_id, [])
                candidates = [
                    BatchCandidate(
                        batch_id=batch.id,
                        expiry_date=date.fromisoformat(batch.expiry_date)
                        if batch.expiry_date
                        else None,
                        received_at=batch.received_at,
                        quantity=batch.qty_on_hand_base,
                        status=batch.status,
                        batch_no=batch.batch_no,
                    )
                    for batch in batches
                ]
                result = allocate_fefo(candidates, qty_base, business_date)
                by_id = {batch.id: batch for batch in batches}
                for allocation in result.allocations:
                    if is_near_expiry(allocation.expiry_date, business_date, days=warning_days):
                        batch = by_id[allocation.batch_id]
                        expiry_text = batch.expiry_date or "بدون تاريخ"
                        message = (
                            f"{item.product_name}: تشغيلة {batch.batch_no} قريبة الانتهاء "
                            f"({expiry_text})."
                        )
                        alerts.append(
                            ExpiryAlert(
                                product_id=item.product_id,
                                product_name=item.product_name,
                                batch_no=batch.batch_no,
                                expiry_date=expiry_text,
                                quantity=allocation.quantity,
                                expired=False,
                                message=message,
                            )
                        )
                if not result.is_complete:
                    for candidate in _sellable_expired(candidates, business_date):
                        batch = by_id[candidate.batch_id]
                        expiry_text = batch.expiry_date or "غير محدد"
                        message = (
                            f"{item.product_name}: تشغيلة {batch.batch_no} منتهية الصلاحية "
                            f"({expiry_text}) — لا يمكن بيعها. "
                            "التشغيلة لا تدخل في المخزون القابل للبيع."
                        )
                        alerts.append(
                            ExpiryAlert(
                                product_id=item.product_id,
                                product_name=item.product_name,
                                batch_no=batch.batch_no,
                                expiry_date=expiry_text,
                                quantity=candidate.quantity,
                                expired=True,
                                message=message,
                            )
                        )
        return alerts

    @staticmethod
    def _batches_by_product(session: Session, product_ids: list[int]) -> dict[int, list[Batch]]:
        """Load every sellable-looking batch in one query for the whole cart."""
        if not product_ids:
            return {}
        rows = session.scalars(
            select(Batch)
            .where(
                Batch.product_id.in_(product_ids),
                Batch.status == "active",
                Batch.qty_on_hand_base > Quantity.zero(),
            )
            .order_by(Batch.expiry_date, Batch.received_at, Batch.id)
        ).all()
        grouped: dict[int, list[Batch]] = {}
        for batch in rows:
            grouped.setdefault(int(batch.product_id), []).append(batch)
        return grouped

    def cart_batch_plan(self, actor: Actor, cart: Cart) -> list[LineBatchPlan]:
        """Preview the FEFO allocation each cart line will consume.

        The result is grouped by cart line and batch.  Expired batches are only
        listed when valid stock is insufficient, matching the hard block at
        checkout.  Nothing is reserved and no stock is written.
        """
        require(actor, SALES_CREATE)
        if cart.is_empty():
            return []
        business_date = self._clock.today()
        plan: list[LineBatchPlan] = []
        with self._db.read() as session:
            product_ids = sorted({item.product_id for item in cart.items})
            batches_by_product = self._batches_by_product(session, product_ids)
            for item in cart.items:
                qty_base = convert_to_base_quantity(item.qty_units, item.factor)
                batches = batches_by_product.get(item.product_id, [])
                by_id = {batch.id: batch for batch in batches}
                candidates = [
                    BatchCandidate(
                        batch_id=batch.id,
                        expiry_date=date.fromisoformat(batch.expiry_date)
                        if batch.expiry_date
                        else None,
                        received_at=batch.received_at,
                        quantity=batch.qty_on_hand_base,
                        status=batch.status,
                        batch_no=batch.batch_no,
                    )
                    for batch in batches
                ]
                result = allocate_fefo(candidates, qty_base, business_date)
                for allocation in result.allocations:
                    batch = by_id[allocation.batch_id]
                    plan.append(
                        LineBatchPlan(
                            product_id=item.product_id,
                            unit_id=item.unit_id,
                            product_name=item.product_name,
                            batch_no=batch.batch_no,
                            expiry_date=batch.expiry_date or "",
                            quantity=allocation.quantity,
                            expired=False,
                        )
                    )
                if not result.is_complete:
                    for candidate in _sellable_expired(candidates, business_date):
                        batch = by_id[candidate.batch_id]
                        plan.append(
                            LineBatchPlan(
                                product_id=item.product_id,
                                unit_id=item.unit_id,
                                product_name=item.product_name,
                                batch_no=batch.batch_no,
                                expiry_date=batch.expiry_date or "",
                                quantity=candidate.quantity,
                                expired=True,
                            )
                        )
        return plan

    def scan(
        self, actor: Actor, cart: Cart, code: str, quantity: Quantity | None = None
    ) -> ScanOutcome:
        require(actor, SALES_CREATE)
        match = self._catalog.find_by_barcode(code, actor=actor)
        return self.add_match(actor, cart, match, quantity)

    def add_match(
        self,
        actor: Actor,
        cart: Cart,
        match: BarcodeMatch,
        quantity: Quantity | None = None,
    ) -> ScanOutcome:
        require(actor, SALES_CREATE)
        with self._db.read() as session:
            product = session.get(Product, match.product_id)
            tax_rate_bp = _tax_bp_for_session(session)
        if product is None:
            raise NotFoundError("الصنف غير موجود")
        ensure_tradeable_for_sale(product.name_ar, product.trade_status)
        if match.expiry_date is not None and is_expired(
            date.fromisoformat(match.expiry_date), self._clock.today()
        ):
            batch_text = f"تشغيلة {match.batch_no}" if match.batch_no else "تشغيلة غير محددة"
            raise StockFailure(
                f"لا يمكن بيع {match.product_name}: الباركود يحمل {batch_text} "
                f"منتهية الصلاحية ({match.expiry_date}). "
                "التشغيلة المنتهية لا تدخل في المخزون القابل للبيع."
            )
        try:
            item = CartItem(
                product_id=match.product_id,
                unit_id=match.unit_id,
                product_name=match.product_name,
                unit_name=match.unit_name,
                factor=match.factor,
                qty_units=Quantity.zero(),
                unit_price=match.unit_price,
                barcode=match.barcode,
                available_base=match.available_base,
                is_prescription=match.is_prescription,
                tax_category=normalize_tax_category(product.tax_category),
                tax_rate_bp=tax_rate_bp,
            )
            existing = next((line for line in cart.items if line.key == item.key), None)
            added = cart.add(item, quantity)
        except CartError as exc:
            raise ValidationError(str(exc)) from exc
        amounts = added.amounts()
        warnings = [
            alert.message
            for alert in self.expiry_alerts(actor, cart)
            if alert.product_id == added.product_id
        ]
        return ScanOutcome(
            added=existing is None,
            incremented=existing is not None,
            product_name=added.product_name,
            unit_name=added.unit_name,
            quantity=added.qty_units,
            line_total=amounts.line_total,
            expiry_warning="\n".join(dict.fromkeys(warnings)),
            gs1_expiry=match.expiry_date,
            gs1_batch=match.batch_no,
            gs1_serial=match.serial,
        )

    def add_product(
        self,
        actor: Actor,
        cart: Cart,
        *,
        product_id: int,
        unit_id: int | None = None,
        quantity: Quantity | None = None,
    ) -> ScanOutcome:
        require(actor, SALES_CREATE)
        detail = self._catalog.get_product(product_id, actor=actor)
        unit = None
        if unit_id is not None:
            unit = next((candidate for candidate in detail.units if candidate.id == unit_id), None)
        if unit is None:
            unit = next(
                (candidate for candidate in detail.units if candidate.is_default_sale),
                detail.units[0] if detail.units else None,
            )
        if unit is None:
            raise ValidationError("الصنف لا يحتوي على وحدة بيع")
        match = BarcodeMatch(
            product_id=detail.id,
            unit_id=unit.id,
            product_name=detail.name_ar,
            unit_name=unit.name_ar,
            factor=unit.factor_to_base,
            unit_price=unit.retail_price,
            barcode=unit.barcodes[0] if unit.barcodes else "",
            is_prescription=detail.is_prescription,
            available_base=self._catalog.sellable_base(product_id, actor=actor),
            symbology="",
        )
        return self.add_match(actor, cart, match, quantity)

    def change_unit(
        self,
        actor: Actor,
        cart: Cart,
        *,
        product_id: int,
        from_unit_id: int,
        to_unit_id: int,
    ) -> CartItem:
        """Switch one cart line to another selling unit (box ↔ strip ↔ tablet).

        The numeric quantity is kept and the line price, conversion factor and
        display unit follow the target unit's existing catalogue definition, so
        checkout deducts the correct equivalent base stock.  If the target unit
        is already on the invoice, the two lines are merged to keep keys unique.
        """
        require(actor, SALES_CREATE)
        source = next(
            (
                line
                for line in cart.items
                if line.product_id == product_id and line.unit_id == from_unit_id
            ),
            None,
        )
        if source is None:
            raise ValidationError("البند غير موجود في الفاتورة")
        if from_unit_id == to_unit_id:
            return source
        detail = self._catalog.get_product(product_id, actor=actor)
        ensure_tradeable_for_sale(detail.name_ar, detail.trade_status)
        target = next((unit for unit in detail.units if unit.id == to_unit_id), None)
        if target is None:
            raise ValidationError("الوحدة المطلوبة غير متاحة لهذا الصنف")
        available = self._catalog.sellable_base(product_id, actor=actor)
        target_barcode = target.barcodes[0] if target.barcodes else ""
        existing = next(
            (
                line
                for line in cart.items
                if line.product_id == product_id and line.unit_id == to_unit_id
            ),
            None,
        )
        if existing is not None:
            existing.qty_units = existing.qty_units + source.qty_units
            existing.unit_price = target.retail_price
            existing.factor = target.factor_to_base
            existing.unit_name = target.name_ar
            existing.barcode = target_barcode
            existing.available_base = available
            existing.discount = Money.zero()
            cart.items.remove(source)
            return existing
        source.unit_id = target.id
        source.unit_name = target.name_ar
        source.factor = target.factor_to_base
        source.unit_price = target.retail_price
        source.barcode = target_barcode
        source.available_base = available
        source.discount = Money.zero()
        return source

    def set_quantity(
        self, actor: Actor, cart: Cart, product_id: int, unit_id: int, quantity: Quantity
    ) -> None:
        require(actor, SALES_CREATE)
        try:
            cart.set_quantity(product_id, unit_id, quantity)
        except CartError as exc:
            raise ValidationError(str(exc)) from exc

    def remove(self, actor: Actor, cart: Cart, product_id: int, unit_id: int) -> None:
        require(actor, SALES_CREATE)
        try:
            cart.remove(product_id, unit_id)
        except CartError as exc:
            raise ValidationError(str(exc)) from exc

    def set_line_discount(
        self, actor: Actor, cart: Cart, product_id: int, unit_id: int, discount: Money
    ) -> None:
        require(actor, SALES_DISCOUNT)
        try:
            cart.set_discount(product_id, unit_id, discount)
        except CartError as exc:
            raise ValidationError(str(exc)) from exc

    def set_invoice_discount(self, actor: Actor, cart: Cart, discount: Money) -> None:
        require(actor, SALES_DISCOUNT)
        try:
            cart.set_invoice_discount(discount)
        except CartError as exc:
            raise ValidationError(str(exc)) from exc
