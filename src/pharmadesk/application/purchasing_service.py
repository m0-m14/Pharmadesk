"""Suppliers, purchase invoices, batches, supplier ledger and returns."""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import delete, func, or_, select
from sqlalchemy.orm import Session

from pharmadesk.application.audit import write_audit
from pharmadesk.application.cash_service import open_shift, record_cash_movement
from pharmadesk.application.clock_guard import ClockGuard
from pharmadesk.application.dto import (
    LedgerRow,
    PurchaseDetail,
    PurchaseLineInput,
    PurchaseLineRow,
    PurchaseReturnRow,
    PurchaseRow,
    SupplierAccount,
    SupplierAgingRow,
    SupplierOfferComparison,
    SupplierOfferRow,
    SupplierPaymentRow,
    SupplierRow,
    SupplierStatement,
)
from pharmadesk.application.errors import ConflictError, NotFoundError, ValidationError
from pharmadesk.application.ids import new_uid
from pharmadesk.application.permissions import (
    CASH_MOVEMENT,
    PURCHASES_POST,
    PURCHASES_READ,
    PURCHASES_RETURN,
    PURCHASES_RETURN_REVERSE,
    REPORTS_COST,
    SUPPLIER_PAYMENT_CREATE,
    SUPPLIER_PAYMENT_REVERSE,
    SUPPLIER_STATEMENT_EXPORT,
    Actor,
    PermissionDeniedError,
    require,
)
from pharmadesk.application.sql_utils import money_from_sum, quantity_from_sum
from pharmadesk.application.stock_ops import (
    apply_stock_delta,
    shortage_batch,
    wac_audit_entry,
)
from pharmadesk.application.trade_status import ensure_tradeable_for_purchase
from pharmadesk.domain.clock import Clock, SystemClock
from pharmadesk.domain.credit import (
    consume_credit_fifo,
    overpayment_credit,
    return_excess_credit,
)
from pharmadesk.domain.discount import MAX_DISCOUNT_BP, discount_bp_from_values
from pharmadesk.domain.inventory import is_expired
from pharmadesk.domain.money import Money
from pharmadesk.domain.pricing import (
    allocate_proportionally,
    convert_to_base_quantity,
    divide_money,
    round_money_2,
)
from pharmadesk.domain.quantity import Quantity
from pharmadesk.domain.text import compact_text, parse_date_text
from pharmadesk.domain.wac import wac_after_addition, wac_after_return
from pharmadesk.infrastructure.persistence.models import (
    AppMeta,
    Batch,
    Product,
    ProductUnit,
    PurchaseInvoice,
    PurchaseItem,
    PurchaseReturn,
    PurchaseReturnItem,
    Supplier,
    SupplierCreditAllocation,
    SupplierCreditEntry,
    SupplierCreditOperation,
    SupplierLedger,
    SupplierPayment,
    SupplierPaymentAllocation,
    SupplierProductOffer,
    User,
)
from pharmadesk.infrastructure.persistence.session import (
    Database,
    next_sequence,
    utc_now_iso,
)


def _require_purchase_read(actor: Actor | None) -> None:
    """Purchase documents and supplier balances contain acquisition cost."""
    if actor is None or not (
        actor.can(PURCHASES_POST) or actor.can(PURCHASES_RETURN) or actor.can(REPORTS_COST)
    ):
        raise PermissionDeniedError(REPORTS_COST)


PAYMENT_METHODS = frozenset({"cash", "card", "transfer", "cheque", "wallet"})

PENDING_PURCHASE_META_KEY = "purchase.pending_idempotency"

PURCHASE_ATTEMPT_PREFIX = "p.att."
LEGACY_PURCHASE_ATTEMPT_KEY = PENDING_PURCHASE_META_KEY


def _attempt_meta_key(fingerprint: str) -> str:
    """One ``app_meta`` row per request fingerprint (6 + 64 = 70 chars)."""
    return f"{PURCHASE_ATTEMPT_PREFIX}{fingerprint}"


@dataclass(frozen=True, slots=True)
class PurchaseClaim:
    """The key for one purchase attempt and any recoverable earlier result.

    ``invoice_id`` is set only when a previous attempt committed but its result
    was never acknowledged; the caller must then show that invoice instead of
    writing a second one.
    """

    key: str
    invoice_id: int | None = None
    doc_no: str = ""


def _fingerprint_date(value: str | date | None) -> str | None:
    if not value:
        return None
    try:
        return parse_date_text(value).isoformat()
    except ValueError:
        return str(value).strip()


def purchase_request_fingerprint(
    *,
    supplier_id: int,
    invoice_date: str | date,
    items: list[PurchaseLineInput],
    discount_total: Money | None = None,
    tax_total: Money | None = None,
    supplier_invoice_no: str = "",
    notes: str = "",
    auto_post: bool = True,
    planning_draft: bool = False,
    due_date: str | date | None = None,
    paid_at_purchase: Money | None = None,
    payment_method: str = "cash",
    payment_reference: str = "",
) -> str:
    """Return a stable digest of every field that changes the posted invoice.

    The digest is stored with the invoice, so a repeated idempotency key can be
    proven to describe the same request before the original document is
    returned.  Dates are normalised and money/quantity use their canonical
    fixed-point text, so ``2026-11-15`` and ``date(2026, 11, 15)`` hash alike.
    """
    discount = round_money_2(discount_total or Money.zero())
    tax = round_money_2(tax_total or Money.zero())
    paid_now = round_money_2(paid_at_purchase or Money.zero())
    payload = {
        "supplier_id": supplier_id,
        "invoice_date": _fingerprint_date(invoice_date),
        "due_date": _fingerprint_date(due_date),
        "supplier_invoice_no": supplier_invoice_no.strip(),
        "notes": notes.strip(),
        "discount_total": str(discount),
        "tax_total": str(tax),
        "paid_at_purchase": str(paid_now),
        "payment_method": payment_method if paid_now > Money.zero() else "cash",
        "payment_reference": payment_reference.strip(),
        "auto_post": bool(auto_post),
        "planning_draft": bool(planning_draft),
        "items": [
            {
                "product_id": line.product_id,
                "unit_id": line.unit_id,
                "qty_units": str(line.qty_units),
                "unit_cost": str(line.unit_cost),
                "batch_no": line.batch_no.strip(),
                "expiry_date": _fingerprint_date(line.expiry_date),
                "line_discount": str(line.line_discount),
            }
            for line in items
        ],
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _pending_record(value: str) -> dict[str, object] | None:
    """Parse the attempt record; anything unexpected is treated as absent."""
    try:
        data = json.loads(value)
    except (TypeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _validate_lead_time(lead_time_days: int) -> None:
    """0 means 'not known' and must never be read as 'delivers today'."""
    if not isinstance(lead_time_days, int) or isinstance(lead_time_days, bool):
        raise ValidationError("مدة التوريد يجب أن تكون عددًا صحيحًا من الأيام")
    if lead_time_days < 0 or lead_time_days > 365:
        raise ValidationError("مدة التوريد يجب أن تكون بين 0 و365 يومًا (0 = غير معروفة)")


def payment_status_text(status: str) -> str:
    return {
        "unpaid": "غير مدفوعة",
        "partial": "مدفوعة جزئيًا",
        "paid": "مدفوعة",
    }.get(status, status)


def return_status_text(status: str) -> str:
    return {
        "none": "لا يوجد مرتجع",
        "partial": "مرتجعة جزئيًا",
        "full": "مرتجعة كليًا",
    }.get(status, status)


def statement_entry_label(entry_type: str) -> str:
    return {
        "opening": "رصيد افتتاحي",
        "purchase": "فاتورة شراء",
        "payment": "سداد مورد",
        "return": "مرتجع شراء",
        "return_reversal": "عكس مرتجع شراء",
        "payment_reversal": "عكس سداد",
        "credit_refund": "استرداد رصيد دائن",
        "adjustment": "تسوية",
    }.get(entry_type, entry_type)


def credit_operation_fingerprint(
    *,
    operation_type: str,
    supplier_id: int,
    amount: Money,
    business_date: str | date | None,
    invoice_id: int | None = None,
    manual_allocations: list[tuple[int, Money]] | None = None,
    auto_allocate: bool = False,
    reference: str = "",
    notes: str = "",
) -> str:
    """Stable digest of a supplier-credit operation request.

    A repeated idempotency key is accepted only when the same logical request
    is replayed; any difference in type, supplier, amount, date, target invoice
    or allocation mode is rejected instead of returning a mismatched operation.
    """
    payload = {
        "operation_type": operation_type,
        "supplier_id": supplier_id,
        "amount": str(round_money_2(amount)),
        "business_date": _fingerprint_date(business_date),
        "invoice_id": invoice_id,
        "manual_allocations": [
            [int(target_id), str(round_money_2(value))]
            for target_id, value in sorted(
                manual_allocations or [], key=lambda pair: (pair[0], str(pair[1]))
            )
        ],
        "auto_allocate": bool(auto_allocate),
        "reference": reference.strip(),
        "notes": notes.strip(),
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _effective_line_discount_bp(item: PurchaseItem) -> int:
    """Effective discount including both line and invoice-level discounts."""
    gross = item.line_total + item.line_discount
    net = Money.rounded(item.unit_cost_base.amount * item.qty_base.amount, places=4)
    return discount_bp_from_values(gross.amount, net.amount)


def _offer_rank(offer: SupplierProductOffer) -> tuple[object, ...]:
    """Primary offer rank: highest discount, then lowest known cost.

    Callers apply stable pre-sorts (newest ``updated_at`` first, then supplier
    name) so equal ranks keep the documented tie-break order.
    """
    cost = offer.lowest_unit_cost_base
    return (
        -int(offer.best_discount_bp or 0),
        0 if cost is not None else 1,
        cost.amount if cost is not None else Decimal(0),
    )


def _offer_audit_value(offer: SupplierProductOffer) -> dict[str, object]:
    return {
        "supplier_id": offer.supplier_id,
        "product_id": offer.product_id,
        "best_discount_bp": offer.best_discount_bp,
        "last_discount_bp": offer.last_discount_bp,
        "lowest_unit_cost_base": (
            str(offer.lowest_unit_cost_base)
            if offer.lowest_unit_cost_base is not None
            else None
        ),
        "last_purchase_date": offer.last_purchase_date,
        "source": offer.source,
        "notes": offer.notes,
    }


@dataclass(slots=True)
class _PreparedLine:
    """Validated purchase line before invoice-level discount allocation."""

    line: PurchaseLineInput
    product: Product
    unit: ProductUnit
    qty_base: Quantity
    line_net: Money
    expiry_text: str | None


class PurchasingService:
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

    # ------------------------------------------------------------- suppliers
    def list_suppliers(
        self, *, actor: Actor | None = None, text: str = "", include_inactive: bool = True
    ) -> list[SupplierRow]:
        _require_purchase_read(actor)
        with self._db.read() as session:
            query = select(Supplier)
            if not include_inactive:
                query = query.where(Supplier.is_active.is_(True))
            if text.strip():
                like = f"%{text.strip()}%"
                query = query.where(
                    or_(
                        Supplier.name.ilike(like),
                        Supplier.phone.ilike(like),
                    )
                )
            suppliers = session.scalars(query.order_by(Supplier.name)).all()
            return [
                SupplierRow(
                    id=supplier.id,
                    name=supplier.name,
                    phone=supplier.phone,
                    address=supplier.address,
                    balance=supplier.balance,
                    is_active=supplier.is_active,
                    tax_id=supplier.tax_id or "",
                    notes=supplier.notes,
                    lead_time_days=supplier.lead_time_days,
                )
                for supplier in suppliers
            ]

    def create_supplier(
        self,
        actor: Actor,
        *,
        name: str,
        phone: str = "",
        address: str = "",
        tax_id: str = "",
        notes: str = "",
        opening_balance: Money | None = None,
        lead_time_days: int = 0,
    ) -> int:
        require(actor, PURCHASES_POST)
        name = compact_text(name)
        if not name:
            raise ValidationError("اسم المورد مطلوب")
        _validate_lead_time(lead_time_days)
        opening = opening_balance or Money.zero()
        if opening < Money.zero():
            raise ValidationError("الرصيد الافتتاحي لا يكون سالبًا")
        with self._db.transaction() as session:
            if session.scalar(select(Supplier).where(Supplier.name == name)) is not None:
                raise ConflictError("اسم المورد مستخدم بالفعل")
            supplier = Supplier(
                uid=new_uid(),
                name=name,
                phone=compact_text(phone),
                address=address.strip(),
                tax_id=tax_id.strip() or None,
                opening_balance=opening,
                balance=opening,
                notes=notes.strip(),
                lead_time_days=lead_time_days,
                is_active=True,
                created_at=utc_now_iso(),
            )
            session.add(supplier)
            session.flush()
            if not opening.is_zero():
                session.add(
                    SupplierLedger(
                        uid=new_uid(),
                        supplier_id=supplier.id,
                        ts=utc_now_iso(),
                        business_date=self._clock.today().isoformat(),
                        entry_type="opening",
                        debit=opening,
                        credit=Money.zero(),
                        ref_type="opening",
                        user_id=actor.user_id,
                        notes="رصيد افتتاحي",
                    )
                )
            write_audit(
                session,
                actor=actor,
                action="supplier.create",
                entity_type="supplier",
                entity_uid=supplier.uid,
                after={
                    "name": name,
                    "opening_balance": str(opening),
                    "lead_time_days": lead_time_days,
                },
            )
            return supplier.id

    def update_supplier(
        self,
        actor: Actor,
        supplier_id: int,
        *,
        name: str,
        phone: str,
        address: str,
        tax_id: str,
        is_active: bool,
        notes: str = "",
        lead_time_days: int = 0,
    ) -> None:
        require(actor, PURCHASES_POST)
        name = compact_text(name)
        if not name:
            raise ValidationError("اسم المورد مطلوب")
        _validate_lead_time(lead_time_days)
        with self._db.transaction() as session:
            supplier = session.get(Supplier, supplier_id)
            if supplier is None:
                raise NotFoundError("المورد غير موجود")
            duplicate = session.scalar(
                select(Supplier).where(Supplier.name == name, Supplier.id != supplier_id)
            )
            if duplicate is not None:
                raise ConflictError("اسم المورد مستخدم بالفعل")
            supplier.name = name
            supplier.phone = compact_text(phone)
            supplier.address = address.strip()
            supplier.tax_id = tax_id.strip() or None
            supplier.notes = notes.strip()
            supplier.lead_time_days = lead_time_days
            supplier.is_active = is_active
            write_audit(
                session,
                actor=actor,
                action="supplier.update",
                entity_type="supplier",
                entity_uid=supplier.uid,
                after={
                    "name": name,
                    "is_active": is_active,
                    "lead_time_days": lead_time_days,
                },
            )

    # ------------------------------------------------------- supplier offers
    def record_supplier_offer(
        self,
        actor: Actor,
        *,
        supplier_id: int,
        product_id: int,
        discount_bp: int,
        lowest_unit_cost_base: Money | None = None,
        purchase_date: str | None = None,
        notes: str = "",
    ) -> int:
        """Create or overwrite a manual supplier discount offer."""
        require(actor, PURCHASES_POST)
        if (
            not isinstance(discount_bp, int)
            or isinstance(discount_bp, bool)
            or discount_bp < 0
            or discount_bp > MAX_DISCOUNT_BP
        ):
            raise ValidationError("نسبة الخصم يجب أن تكون بين 0% و100%")
        if lowest_unit_cost_base is not None and lowest_unit_cost_base < Money.zero():
            raise ValidationError("تكلفة الشراء لا تكون سالبة")
        if purchase_date:
            try:
                day = parse_date_text(purchase_date).isoformat()
            except ValueError as exc:
                raise ValidationError(f"تاريخ عرض السعر غير صالح: {purchase_date}") from exc
        else:
            day = self._clock.today().isoformat()
        with self._db.transaction() as session:
            supplier = session.get(Supplier, supplier_id)
            if supplier is None:
                raise NotFoundError("المورد غير موجود")
            product = session.get(Product, product_id)
            if product is None:
                raise NotFoundError("الصنف غير موجود")
            offer = session.scalar(
                select(SupplierProductOffer).where(
                    SupplierProductOffer.supplier_id == supplier_id,
                    SupplierProductOffer.product_id == product_id,
                )
            )
            before = _offer_audit_value(offer) if offer is not None else None
            now = utc_now_iso()
            if offer is None:
                offer = SupplierProductOffer(
                    uid=new_uid(),
                    supplier_id=supplier_id,
                    product_id=product_id,
                    created_at=now,
                )
                session.add(offer)
            offer.best_discount_bp = discount_bp
            offer.last_discount_bp = discount_bp
            offer.lowest_unit_cost_base = lowest_unit_cost_base
            offer.last_unit_cost_base = lowest_unit_cost_base
            offer.last_purchase_date = day
            offer.last_purchase_invoice_id = None
            offer.source = "manual"
            offer.notes = notes.strip()
            offer.updated_by = actor.user_id
            offer.updated_at = now
            session.flush()
            write_audit(
                session,
                actor=actor,
                action="supplier_offer.update" if before is not None else "supplier_offer.create",
                entity_type="supplier_product_offer",
                entity_uid=offer.uid,
                before=before,
                after=_offer_audit_value(offer),
                reason="حفظ عرض خصم مورد",
            )
            return offer.id

    def delete_supplier_offer(self, actor: Actor, offer_id: int) -> None:
        require(actor, PURCHASES_POST)
        with self._db.transaction() as session:
            offer = session.get(SupplierProductOffer, offer_id)
            if offer is None:
                raise NotFoundError("عرض المورد غير موجود")
            before = _offer_audit_value(offer)
            write_audit(
                session,
                actor=actor,
                action="supplier_offer.delete",
                entity_type="supplier_product_offer",
                entity_uid=offer.uid,
                before=before,
                reason="حذف عرض خصم مورد",
            )
            session.delete(offer)

    def list_supplier_offers(
        self,
        actor: Actor,
        *,
        product_id: int | None = None,
        supplier_id: int | None = None,
        text: str = "",
    ) -> list[SupplierOfferRow]:
        require(actor, PURCHASES_READ)
        show_cost = actor.can(REPORTS_COST)
        with self._db.read() as session:
            query = (
                select(
                    SupplierProductOffer,
                    Supplier.name,
                    Product.name_ar,
                )
                .join(Supplier, Supplier.id == SupplierProductOffer.supplier_id)
                .join(Product, Product.id == SupplierProductOffer.product_id)
            )
            if product_id is not None:
                query = query.where(SupplierProductOffer.product_id == product_id)
            if supplier_id is not None:
                query = query.where(SupplierProductOffer.supplier_id == supplier_id)
            if text.strip():
                like = f"%{text.strip()}%"
                query = query.where(
                    or_(Product.name_ar.ilike(like), Supplier.name.ilike(like))
                )
            rows = list(session.execute(query).all())
            rows.sort(key=lambda row: str(row[1]))
            rows.sort(key=lambda row: row[0].updated_at, reverse=True)
            rows.sort(
                key=lambda row: (
                    str(row[2]),
                    *_offer_rank(row[0]),
                )
            )
            return [
                self._offer_dto(offer, supplier_name, product_name, show_cost)
                for offer, supplier_name, product_name in rows
            ]

    def compare_product_offers(
        self,
        actor: Actor,
        product_id: int,
    ) -> SupplierOfferComparison:
        """Return every supplier offer for a product, highest discount first."""
        require(actor, PURCHASES_READ)
        show_cost = actor.can(REPORTS_COST)
        with self._db.read() as session:
            product = session.get(Product, product_id)
            if product is None:
                raise NotFoundError("الصنف غير موجود")
            rows = list(
                session.execute(
                    select(SupplierProductOffer, Supplier.name)
                    .join(Supplier, Supplier.id == SupplierProductOffer.supplier_id)
                    .where(SupplierProductOffer.product_id == product_id)
                ).all()
            )
            rows.sort(key=lambda row: str(row[1]))
            rows.sort(key=lambda row: row[0].updated_at, reverse=True)
            rows.sort(key=lambda row: _offer_rank(row[0]))
            offers = tuple(
                self._offer_dto(offer, supplier_name, product.name_ar, show_cost)
                for offer, supplier_name in rows
            )
            return SupplierOfferComparison(
                product_id=product.id,
                product_name=product.name_ar,
                base_unit_name=product.base_unit_name,
                offers=offers,
            )

    @staticmethod
    def _offer_dto(
        offer: SupplierProductOffer,
        supplier_name: str,
        product_name: str,
        show_cost: bool,
    ) -> SupplierOfferRow:
        return SupplierOfferRow(
            id=offer.id,
            supplier_id=offer.supplier_id,
            supplier_name=supplier_name,
            product_id=offer.product_id,
            product_name=product_name,
            best_discount_bp=offer.best_discount_bp,
            last_discount_bp=offer.last_discount_bp,
            lowest_unit_cost_base=offer.lowest_unit_cost_base if show_cost else None,
            last_unit_cost_base=offer.last_unit_cost_base if show_cost else None,
            last_purchase_date=offer.last_purchase_date,
            source=offer.source,
            notes=offer.notes,
            updated_at=offer.updated_at,
        )

    # ---------------------------------------------------------- purchase docs
    def list_invoices(
        self,
        *,
        actor: Actor | None = None,
        text: str = "",
        date_from: str | None = None,
        date_to: str | None = None,
        status: str | None = None,
        supplier_id: int | None = None,
        limit: int = 500,
    ) -> list[PurchaseRow]:
        _require_purchase_read(actor)
        with self._db.read() as session:
            query = select(PurchaseInvoice, Supplier).join(
                Supplier, Supplier.id == PurchaseInvoice.supplier_id
            )
            if text.strip():
                like = f"%{text.strip()}%"
                query = query.where(
                    or_(
                        PurchaseInvoice.doc_no.ilike(like),
                        PurchaseInvoice.supplier_invoice_no.ilike(like),
                        Supplier.name.ilike(like),
                    )
                )
            if date_from:
                query = query.where(PurchaseInvoice.invoice_date >= date_from)
            if date_to:
                query = query.where(PurchaseInvoice.invoice_date <= date_to)
            if status:
                query = query.where(PurchaseInvoice.status == status)
            if supplier_id is not None:
                query = query.where(PurchaseInvoice.supplier_id == supplier_id)
            rows = session.execute(query.order_by(PurchaseInvoice.id.desc()).limit(limit)).all()
            returned = self._returned_totals(session, [invoice.id for invoice, _ in rows])
            return [
                self._invoice_row(invoice, supplier, returned.get(invoice.id, Money.zero()))
                for invoice, supplier in rows
            ]

    @staticmethod
    def _returned_totals(session: Session, invoice_ids: list[int]) -> dict[int, Money]:
        if not invoice_ids:
            return {}
        rows = session.execute(
            select(PurchaseReturn.invoice_id, func.coalesce(func.sum(PurchaseReturn.total), 0))
            .where(
                PurchaseReturn.invoice_id.in_(invoice_ids),
                PurchaseReturn.status == "posted",
            )
            .group_by(PurchaseReturn.invoice_id)
        ).all()
        return {int(invoice_id): money_from_sum(total) for invoice_id, total in rows}

    @staticmethod
    def _invoice_due(invoice: PurchaseInvoice, returned: Money) -> Money:
        due = invoice.total - invoice.paid_total - returned
        return due if due > Money.zero() else Money.zero()

    @staticmethod
    def _payment_status(invoice: PurchaseInvoice, returned: Money) -> str:
        due = PurchasingService._invoice_due(invoice, returned)
        if due <= Money.zero():
            return "paid" if invoice.paid_total > Money.zero() else "unpaid"
        return "partial" if invoice.paid_total > Money.zero() else "unpaid"

    @staticmethod
    def _return_status(invoice: PurchaseInvoice, returned: Money) -> str:
        if returned <= Money.zero():
            return "none"
        return "full" if returned >= invoice.total else "partial"

    def _invoice_row(
        self, invoice: PurchaseInvoice, supplier: Supplier, returned: Money
    ) -> PurchaseRow:
        return PurchaseRow(
            id=invoice.id,
            doc_no=invoice.doc_no,
            supplier_name=supplier.name,
            supplier_invoice_no=invoice.supplier_invoice_no,
            invoice_date=invoice.invoice_date,
            total=invoice.total,
            paid_total=invoice.paid_total,
            status=invoice.status,
            supplier_id=invoice.supplier_id,
            due_date=invoice.due_date,
            due_total=self._invoice_due(invoice, returned),
            returned_total=returned,
            paid_at_purchase=invoice.paid_at_purchase,
            payment_status=self._payment_status(invoice, returned),
            return_status=self._return_status(invoice, returned),
        )

    def get_invoice(self, invoice_id: int, *, actor: Actor | None = None) -> PurchaseDetail:
        _require_purchase_read(actor)
        with self._db.read() as session:
            invoice = session.get(PurchaseInvoice, invoice_id)
            if invoice is None:
                raise NotFoundError("فاتورة الشراء غير موجودة")
            supplier = session.get(Supplier, invoice.supplier_id)
            returned = self._returned_totals(session, [invoice.id]).get(invoice.id, Money.zero())
            lines = session.execute(
                select(PurchaseItem, Product, ProductUnit)
                .join(Product, Product.id == PurchaseItem.product_id)
                .join(ProductUnit, ProductUnit.id == PurchaseItem.unit_id)
                .where(PurchaseItem.invoice_id == invoice_id)
                .order_by(PurchaseItem.id)
            ).all()
            return PurchaseDetail(
                id=invoice.id,
                doc_no=invoice.doc_no,
                uid=invoice.uid,
                supplier_id=invoice.supplier_id,
                supplier_name=supplier.name if supplier else "",
                supplier_invoice_no=invoice.supplier_invoice_no,
                invoice_date=invoice.invoice_date,
                subtotal=invoice.subtotal,
                discount_total=invoice.discount_total,
                tax_total=invoice.tax_total,
                total=invoice.total,
                paid_total=invoice.paid_total,
                status=invoice.status,
                notes=invoice.notes,
                lines=tuple(
                    PurchaseLineRow(
                        id=item.id,
                        product_id=item.product_id,
                        product_name=product.name_ar,
                        unit_id=item.unit_id,
                        unit_name=unit.name_ar,
                        qty_units=item.qty_units,
                        qty_base=item.qty_base,
                        unit_cost_base=item.unit_cost_base,
                        line_discount=item.line_discount,
                        line_total=item.line_total,
                        batch_no=item.batch_no,
                        expiry_date=item.expiry_date,
                    )
                    for item, product, unit in lines
                ),
                due_date=invoice.due_date,
                paid_at_purchase=invoice.paid_at_purchase,
                returned_total=returned,
                due_total=self._invoice_due(invoice, returned),
                payment_status=self._payment_status(invoice, returned),
                return_status=self._return_status(invoice, returned),
            )

    def _prepare_lines(
        self,
        session: Session,
        items: list[PurchaseLineInput],
        *,
        planning_draft: bool,
    ) -> tuple[list[_PreparedLine], Money, Money]:
        """Validate every line and compute its net before invoice discounts.

        A planning draft is the only mode that allows an empty batch number;
        posting such a draft is blocked later until the batch is supplied.
        """
        prepared: list[_PreparedLine] = []
        subtotal = Money.zero()
        line_discount_total = Money.zero()
        for line in items:
            product = session.get(Product, line.product_id)
            unit = session.get(ProductUnit, line.unit_id)
            if product is None or unit is None or unit.product_id != product.id:
                raise NotFoundError("أحد بنود الفاتورة يشير إلى صنف أو وحدة غير موجودة")
            ensure_tradeable_for_purchase(product.name_ar, product.trade_status)
            if line.qty_units <= Quantity.zero():
                raise ValidationError("كمية الشراء يجب أن تكون أكبر من صفر")
            if line.unit_cost < Money.zero():
                raise ValidationError("تكلفة الشراء لا تكون سالبة")
            if not line.batch_no.strip() and not planning_draft:
                raise ValidationError("رقم التشغيلة مطلوب لكل بند شراء")
            expiry_text: str | None = None
            if line.expiry_date:
                try:
                    expiry_text = parse_date_text(line.expiry_date).isoformat()
                except ValueError as exc:
                    raise ValidationError(
                        f"تاريخ صلاحية غير صالح للصنف {product.name_ar}: {exc}"
                    ) from exc
            qty_base = convert_to_base_quantity(line.qty_units, unit.factor_to_base)
            gross = Money.rounded(line.unit_cost.amount * line.qty_units.amount, places=2)
            line_discount = line.line_discount
            if line_discount < Money.zero() or line_discount > gross:
                raise ValidationError("خصم بند الشراء غير صالح")
            line_net = round_money_2(gross - line_discount)
            prepared.append(
                _PreparedLine(
                    line=line,
                    product=product,
                    unit=unit,
                    qty_base=qty_base,
                    line_net=line_net,
                    expiry_text=expiry_text,
                )
            )
            subtotal = subtotal + line_net
            line_discount_total = line_discount_total + line_discount
        return prepared, subtotal, line_discount_total

    def _materialize_lines(
        self,
        session: Session,
        invoice: PurchaseInvoice,
        prepared: list[_PreparedLine],
        discount_shares: list[Money],
    ) -> list[PurchaseItem]:
        """Create the stored lines, allocating the invoice discount by net value."""
        created: list[PurchaseItem] = []
        for line_data, share in zip(prepared, discount_shares, strict=True):
            acquisition_net = line_data.line_net - share
            unit_cost_base = divide_money(acquisition_net, line_data.qty_base.amount)
            item = PurchaseItem(
                invoice_id=invoice.id,
                product_id=line_data.product.id,
                unit_id=line_data.unit.id,
                factor=line_data.unit.factor_to_base,
                qty_units=line_data.line.qty_units,
                qty_base=line_data.qty_base,
                unit_cost_base=unit_cost_base,
                line_discount=line_data.line.line_discount,
                line_total=line_data.line_net,
                batch_no=line_data.line.batch_no.strip(),
                expiry_date=line_data.expiry_text,
            )
            session.add(item)
            created.append(item)
        return created

    def _reject_planning_duplicates(
        self,
        session: Session,
        supplier_id: int,
        prepared: list[_PreparedLine],
    ) -> None:
        """A planning draft may not silently duplicate an open draft line.

        The rule is intentionally stricter than an identical-invoice check:
        while a product is still waiting in a draft from the same supplier, a
        second planning draft for it is almost always an accidental double
        order.  The user can edit the existing draft instead.
        """
        if len({item.product.id for item in prepared}) != len(prepared):
            raise ValidationError("لا يمكن تكرار الصنف نفسه في مسودة تخطيط واحدة")
        product_ids = {item.product.id for item in prepared}
        existing = session.execute(
            select(PurchaseInvoice.doc_no, PurchaseItem.product_id)
            .join(PurchaseItem, PurchaseItem.invoice_id == PurchaseInvoice.id)
            .where(
                PurchaseInvoice.status == "draft",
                PurchaseInvoice.supplier_id == supplier_id,
                PurchaseItem.product_id.in_(product_ids),
            )
        ).all()
        if existing:
            docs = sorted({str(doc_no) for doc_no, _product_id in existing})
            raise ConflictError(
                "أحد الأصناف المختارة موجود بالفعل في مسودة شراء مفتوحة لنفس المورد "
                f"({('، '.join(docs))}). عدّل المسودة القائمة بدل إنشاء مسودة مكررة."
            )

    def claim_purchase_idempotency(self, fingerprint: str) -> PurchaseClaim:
        """Return the key of this request's attempt, or start a fresh one.

        Each fingerprint owns its own ``app_meta`` row, so a different purchase
        can never replace this attempt.  A migrated legacy row is copied into
        the per-fingerprint row and retired in the same transaction, which keeps
        an older pending/completed attempt intact during the upgrade.
        """
        with self._db.write_transaction() as session:
            meta_key = _attempt_meta_key(fingerprint)
            row = session.get(AppMeta, meta_key)
            record = _pending_record(row.value) if row is not None else None
            if record is not None and record.get("fingerprint") != fingerprint:
                record = None
            if record is None and row is None:
                legacy = session.get(AppMeta, LEGACY_PURCHASE_ATTEMPT_KEY)
                legacy_record = _pending_record(legacy.value) if legacy is not None else None
                if (
                    legacy_record is not None
                    and legacy_record.get("fingerprint") == fingerprint
                    and isinstance(legacy_record.get("key"), str)
                    and legacy_record.get("key")
                ):
                    # Copy into the per-fingerprint row before deleting the
                    # legacy row; both writes share this transaction, so a crash
                    # can never lose the pending attempt.
                    row = AppMeta(
                        key=meta_key,
                        value=json.dumps(legacy_record, ensure_ascii=False),
                    )
                    session.add(row)
                    session.delete(legacy)
                    record = dict(legacy_record)
            if record is not None and record.get("fingerprint") == fingerprint:
                key = record.get("key")
                if isinstance(key, str) and key:
                    if record.get("state") != "completed":
                        return PurchaseClaim(key=key)
                    invoice_id = record.get("invoice_id")
                    if isinstance(invoice_id, int):
                        invoice = session.get(PurchaseInvoice, invoice_id)
                        if invoice is not None:
                            return PurchaseClaim(
                                key=key, invoice_id=invoice.id, doc_no=invoice.doc_no
                            )
            key = uuid.uuid4().hex
            value = json.dumps(
                {"state": "pending", "key": key, "fingerprint": fingerprint},
                ensure_ascii=False,
            )
            if row is None:
                session.add(AppMeta(key=meta_key, value=value))
            else:
                row.value = value
            return PurchaseClaim(key=key)

    def start_new_purchase(self, fingerprint: str) -> None:
        """Explicitly abandon a recovered result so a new invoice can be saved.

        Only completed records for the same payload are removed, whether they
        live in the per-fingerprint row or in the legacy row.  A pending record
        is never discarded: its commit may already have happened, so its key
        must stay available for the idempotent retry.
        """
        with self._db.write_transaction() as session:
            for meta_key in (_attempt_meta_key(fingerprint), LEGACY_PURCHASE_ATTEMPT_KEY):
                row = session.get(AppMeta, meta_key)
                record = _pending_record(row.value) if row is not None else None
                if (
                    record is not None
                    and record.get("state") == "completed"
                    and record.get("fingerprint") == fingerprint
                ):
                    session.delete(row)

    def acknowledge_purchase_result(self, fingerprint: str, key: str, invoice_id: int) -> None:
        """Forget this attempt once its result has been shown to the user.

        The lookup is scoped to the fingerprint and the key, so acknowledging
        one result never touches a different purchase's record.
        """
        with self._db.transaction() as session:
            for meta_key in (_attempt_meta_key(fingerprint), LEGACY_PURCHASE_ATTEMPT_KEY):
                row = session.get(AppMeta, meta_key)
                record = _pending_record(row.value) if row is not None else None
                if record is None:
                    continue
                if record.get("fingerprint") != fingerprint or record.get("key") != key:
                    continue
                state = record.get("state")
                if state == "completed" and record.get("invoice_id") != invoice_id:
                    continue
                if state not in {"pending", "completed"}:
                    continue
                session.delete(row)
                return

    def _mark_attempt_completed(
        self,
        session: Session,
        key: str,
        fingerprint: str,
        invoice: PurchaseInvoice,
    ) -> None:
        """Turn this fingerprint's pending attempt into a completed one.

        Because this write shares the invoice transaction, a durable completed
        record exists exactly when the invoice itself exists: a crash can never
        leave a committed invoice with no recoverable result.
        """
        row = session.get(AppMeta, _attempt_meta_key(fingerprint))
        record = _pending_record(row.value) if row is not None else None
        if row is None or record is None or record.get("key") != key:
            return
        row.value = json.dumps(
            {
                "state": "completed",
                "key": key,
                "fingerprint": fingerprint,
                "invoice_id": invoice.id,
                "doc_no": invoice.doc_no,
            },
            ensure_ascii=False,
        )

    def create_purchase(
        self,
        actor: Actor,
        *,
        supplier_id: int,
        invoice_date: str,
        items: list[PurchaseLineInput],
        discount_total: Money | None = None,
        tax_total: Money | None = None,
        supplier_invoice_no: str = "",
        notes: str = "",
        auto_post: bool = True,
        planning_draft: bool = False,
        due_date: str | None = None,
        paid_at_purchase: Money | None = None,
        payment_method: str = "cash",
        payment_reference: str = "",
        idempotency_key: str | None = None,
    ) -> int:
        require(actor, PURCHASES_POST)
        if not items:
            raise ValidationError("أضف بندًا واحدًا على الأقل للفاتورة")
        key = idempotency_key.strip() if idempotency_key else None
        if key is not None and len(key) > 120:
            raise ValidationError("مفتاح منع التكرار أطول من الحد المسموح")
        if planning_draft and auto_post:
            raise ValidationError(
                "مسودة التخطيط لا تُرحّل تلقائيًا؛ احفظها كمسودة وراجع أرقام التشغيلات أولًا"
            )
        discount = round_money_2(discount_total or Money.zero())
        tax = round_money_2(tax_total or Money.zero())
        if discount < Money.zero() or tax < Money.zero():
            raise ValidationError("الخصم والضريبة لا يكونان سالبين")
        paid_now = round_money_2(paid_at_purchase or Money.zero())
        if paid_now < Money.zero():
            raise ValidationError("المدفوع عند الشراء لا يكون سالبًا")
        if paid_now > Money.zero() and payment_method not in PAYMENT_METHODS:
            raise ValidationError("طريقة دفع غير صالحة")
        try:
            invoice_day = parse_date_text(invoice_date)
            due_day = parse_date_text(due_date) if due_date else None
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc
        if due_day is not None and due_day < invoice_day:
            raise ValidationError("تاريخ الاستحقاق لا يسبق تاريخ الفاتورة")
        fingerprint = purchase_request_fingerprint(
            supplier_id=supplier_id,
            invoice_date=invoice_date,
            items=items,
            discount_total=discount_total,
            tax_total=tax_total,
            supplier_invoice_no=supplier_invoice_no,
            notes=notes,
            auto_post=auto_post,
            planning_draft=planning_draft,
            due_date=due_date,
            paid_at_purchase=paid_at_purchase,
            payment_method=payment_method,
            payment_reference=payment_reference,
        )
        with self._db.write_transaction() as session:
            self._check_clock(session, actor, "purchase.create")
            if key is not None:
                # Same key => same logical request.  The write lock taken by
                # ``write_transaction`` makes this check-then-insert atomic, and
                # the partial unique index in the database is the final guard.
                # A replay returns the original invoice untouched: no stock
                # movement, ledger entry, cash movement or audit row is written
                # a second time.
                existing = session.scalar(
                    select(PurchaseInvoice).where(PurchaseInvoice.idempotency_key == key)
                )
                if existing is not None:
                    if (
                        existing.request_fingerprint is not None
                        and existing.request_fingerprint != fingerprint
                    ):
                        # Never return a different invoice silently: the key is
                        # already bound to another payload.  Raising here leaves
                        # the database untouched (the transaction only read).
                        raise ConflictError(
                            f"مفتاح منع التكرار مرتبط بالفاتورة {existing.doc_no} "
                            "ببيانات مختلفة. لم تُكتب أي حركة جديدة؛ افتح فاتورة جديدة."
                        )
                    self._mark_attempt_completed(session, key, fingerprint, existing)
                    return existing.id
            supplier = session.get(Supplier, supplier_id)
            if supplier is None or not supplier.is_active:
                raise NotFoundError("المورد غير موجود أو غير نشط")
            invoice = PurchaseInvoice(
                uid=new_uid(),
                doc_no=next_sequence(session, "PUR"),
                supplier_id=supplier_id,
                supplier_invoice_no=supplier_invoice_no.strip(),
                idempotency_key=key,
                request_fingerprint=fingerprint,
                invoice_date=invoice_day.isoformat(),
                due_date=due_day.isoformat() if due_day is not None else None,
                status="draft",
                notes=notes.strip(),
                created_at=utc_now_iso(),
            )
            session.add(invoice)
            session.flush()

            # INV-A-02: validate all lines first, because the invoice-level
            # discount can only be allocated once every line's net value (after
            # its own line discount) is known.  Amounts stay exact until the
            # documented two-decimal invoice boundary.
            prepared, subtotal, line_discount_total = self._prepare_lines(
                session, items, planning_draft=planning_draft
            )
            if discount > subtotal:
                raise ValidationError("خصم الفاتورة أكبر من صافي بنود الفاتورة")
            if planning_draft:
                self._reject_planning_duplicates(session, supplier_id, prepared)

            # The invoice discount reduces the acquisition cost of every line
            # proportionally to that line's net value, with the largest-
            # remainder method so the shares always add up to the discount.
            line_nets = [item.line_net for item in prepared]
            discount_shares = allocate_proportionally(discount, line_nets, places=2)
            created = self._materialize_lines(session, invoice, prepared, discount_shares)

            invoice.subtotal = round_money_2(subtotal)
            invoice.discount_total = discount
            invoice.tax_total = tax
            invoice.total = round_money_2(
                invoice.subtotal - invoice.discount_total + invoice.tax_total
            )
            if invoice.total < Money.zero():
                raise ValidationError("إجمالي الفاتورة لا يكون سالبًا")
            if paid_now > invoice.total:
                raise ValidationError("المدفوع عند الشراء أكبر من إجمالي الفاتورة")
            invoice.paid_at_purchase = paid_now
            invoice.paid_at_purchase_method = payment_method if paid_now > Money.zero() else "cash"
            invoice.paid_at_purchase_reference = payment_reference.strip()
            session.flush()
            cost_basis = [
                {
                    "purchase_item_id": item.id,
                    "batch_no": item.batch_no,
                    "qty_base": str(item.qty_base),
                    "unit_cost_base": str(item.unit_cost_base),
                    "line_total": str(item.line_total),
                    "invoice_discount_share": str(share),
                }
                for item, share in zip(created, discount_shares, strict=True)
            ]
            write_audit(
                session,
                actor=actor,
                action="purchase.create",
                entity_type="purchase_invoice",
                entity_uid=invoice.uid,
                after={
                    "doc_no": invoice.doc_no,
                    "subtotal": str(invoice.subtotal),
                    "line_discount_total": str(line_discount_total),
                    "invoice_discount": str(invoice.discount_total),
                    "tax_total": str(invoice.tax_total),
                    "total": str(invoice.total),
                    "planning_draft": planning_draft,
                    "batch_policy": (
                        "مسودة تخطيط: رقم التشغيلة مؤجل حتى المراجعة قبل الترحيل"
                        if planning_draft
                        else "رقم التشغيلة مطلوب عند الإنشاء"
                    ),
                    "cost_basis": cost_basis,
                    "tax_cost_policy": ("الضريبة مستبعدة من تكلفة الاقتناء لحين اعتماد معالجتها"),
                },
            )
            if auto_post:
                self._post(session, actor, invoice, reason="ترحيل تلقائي عند الحفظ")
            if key is not None:
                self._mark_attempt_completed(session, key, fingerprint, invoice)
            return invoice.id

    def update_draft(
        self,
        actor: Actor,
        invoice_id: int,
        *,
        supplier_id: int,
        invoice_date: str,
        items: list[PurchaseLineInput],
        discount_total: Money | None = None,
        tax_total: Money | None = None,
        supplier_invoice_no: str = "",
        notes: str = "",
        planning_draft: bool = False,
        due_date: str | None = None,
        paid_at_purchase: Money | None = None,
        payment_method: str = "cash",
        payment_reference: str = "",
    ) -> int:
        """Replace a draft's header and lines without touching stock or ledger.

        Planning drafts start with an empty ``batch_no``.  The user reviews the
        draft here, fills the real batches/expiries, and only then may post it.
        Posted invoices can never be edited, and a draft line that already has
        a linked batch is rejected rather than silently rewritten.
        """
        require(actor, PURCHASES_POST)
        if not items:
            raise ValidationError("أضف بندًا واحدًا على الأقل للفاتورة")
        discount = round_money_2(discount_total or Money.zero())
        tax = round_money_2(tax_total or Money.zero())
        if discount < Money.zero() or tax < Money.zero():
            raise ValidationError("الخصم والضريبة لا يكونان سالبين")
        paid_now = round_money_2(paid_at_purchase or Money.zero())
        if paid_now < Money.zero():
            raise ValidationError("المدفوع عند الشراء لا يكون سالبًا")
        if paid_now > Money.zero() and payment_method not in PAYMENT_METHODS:
            raise ValidationError("طريقة دفع غير صالحة")
        try:
            invoice_day = parse_date_text(invoice_date)
            due_day = parse_date_text(due_date) if due_date else None
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc
        if due_day is not None and due_day < invoice_day:
            raise ValidationError("تاريخ الاستحقاق لا يسبق تاريخ الفاتورة")
        with self._db.transaction() as session:
            self._check_clock(session, actor, "purchase.update_draft")
            invoice = session.get(PurchaseInvoice, invoice_id)
            if invoice is None:
                raise NotFoundError("فاتورة الشراء غير موجودة")
            if invoice.status != "draft":
                raise ValidationError("لا يمكن تعديل فاتورة شراء غير مسودة")
            supplier = session.get(Supplier, supplier_id)
            if supplier is None or not supplier.is_active:
                raise NotFoundError("المورد غير موجود أو غير نشط")
            existing_items = session.scalars(
                select(PurchaseItem)
                .where(PurchaseItem.invoice_id == invoice.id)
                .order_by(PurchaseItem.id)
            ).all()
            if any(item.batch_id is not None for item in existing_items):
                raise ValidationError("لا يمكن تعديل مسودة مرتبطة بتشغيلات مخزون")
            before = {
                "supplier_id": invoice.supplier_id,
                "invoice_date": invoice.invoice_date,
                "lines": [
                    {
                        "product_id": item.product_id,
                        "qty_units": str(item.qty_units),
                        "batch_no": item.batch_no,
                    }
                    for item in existing_items
                ],
            }
            session.execute(delete(PurchaseItem).where(PurchaseItem.invoice_id == invoice.id))
            session.flush()

            invoice.supplier_id = supplier_id
            invoice.supplier_invoice_no = supplier_invoice_no.strip()
            invoice.invoice_date = invoice_day.isoformat()
            invoice.due_date = due_day.isoformat() if due_day is not None else None
            invoice.notes = notes.strip()
            invoice.paid_at_purchase_method = payment_method if paid_now > Money.zero() else "cash"
            invoice.paid_at_purchase_reference = payment_reference.strip()
            prepared, subtotal, line_discount_total = self._prepare_lines(
                session, items, planning_draft=planning_draft
            )
            if discount > subtotal:
                raise ValidationError("خصم الفاتورة أكبر من صافي بنود الفاتورة")
            line_nets = [item.line_net for item in prepared]
            discount_shares = allocate_proportionally(discount, line_nets, places=2)
            created = self._materialize_lines(session, invoice, prepared, discount_shares)
            invoice.subtotal = round_money_2(subtotal)
            invoice.discount_total = discount
            invoice.tax_total = tax
            invoice.total = round_money_2(
                invoice.subtotal - invoice.discount_total + invoice.tax_total
            )
            if invoice.total < Money.zero():
                raise ValidationError("إجمالي الفاتورة لا يكون سالبًا")
            if paid_now > invoice.total:
                raise ValidationError("المدفوع عند الشراء أكبر من إجمالي الفاتورة")
            invoice.paid_at_purchase = paid_now
            session.flush()
            write_audit(
                session,
                actor=actor,
                action="purchase.update_draft",
                entity_type="purchase_invoice",
                entity_uid=invoice.uid,
                before=before,
                after={
                    "supplier_id": supplier_id,
                    "invoice_date": invoice.invoice_date,
                    "subtotal": str(invoice.subtotal),
                    "line_discount_total": str(line_discount_total),
                    "total": str(invoice.total),
                    "planning_draft": planning_draft,
                    "lines": [
                        {
                            "product_id": item.product_id,
                            "qty_units": str(item.qty_units),
                            "batch_no": item.batch_no,
                        }
                        for item in created
                    ],
                },
                reason="تعديل مسودة شراء",
            )
            return invoice.id

    def post_invoice(self, actor: Actor, invoice_id: int, *, reason: str = "") -> int:
        require(actor, PURCHASES_POST)
        with self._db.write_transaction() as session:
            self._check_clock(session, actor, "purchase.post")
            invoice = session.get(PurchaseInvoice, invoice_id)
            if invoice is None:
                raise NotFoundError("فاتورة الشراء غير موجودة")
            if invoice.status == "posted":
                return invoice.id
            if invoice.status != "draft":
                raise ValidationError("لا يمكن ترحيل فاتورة غير مسودة")
            self._post(session, actor, invoice, reason=reason)
            return invoice.id

    def _post(
        self, session: Session, actor: Actor, invoice: PurchaseInvoice, *, reason: str
    ) -> None:
        if invoice.status != "draft":
            raise ValidationError("الفاتورة ليست مسودة")
        supplier = session.get(Supplier, invoice.supplier_id)
        if supplier is None:
            raise NotFoundError("المورد غير موجود")
        items = session.scalars(
            select(PurchaseItem)
            .where(PurchaseItem.invoice_id == invoice.id)
            .order_by(PurchaseItem.id)
        ).all()
        if not items:
            raise ValidationError("الفاتورة بلا بنود")
        for item in items:
            product = session.get(Product, item.product_id)
            if product is None:
                raise NotFoundError("صنف البند غير موجود")
            ensure_tradeable_for_purchase(product.name_ar, product.trade_status)
            if not item.batch_no.strip():
                raise ValidationError(
                    f"البند «{product.name_ar}» بلا رقم تشغيلة. "
                    "عدّل المسودة وأضف أرقام التشغيلات وتواريخ الصلاحية قبل الترحيل."
                )
            existing_batch = session.scalar(
                select(Batch).where(
                    Batch.product_id == product.id,
                    Batch.batch_no == item.batch_no,
                    Batch.expiry_date == item.expiry_date,
                    Batch.status != "shortage",
                )
            )
            old_on_hand = product.on_hand_base
            if existing_batch is None:
                batch = Batch(
                    uid=new_uid(),
                    product_id=product.id,
                    batch_no=item.batch_no,
                    expiry_date=item.expiry_date,
                    received_at=utc_now_iso(),
                    supplier_id=supplier.id,
                    purchase_item_id=item.id,
                    unit_cost_base=item.unit_cost_base,
                    qty_received_base=Quantity.zero(),
                    qty_on_hand_base=Quantity.zero(),
                    status="active",
                    created_at=utc_now_iso(),
                )
                session.add(batch)
                session.flush()
            else:
                batch = existing_batch
                computed_expired = bool(
                    batch.expiry_date
                    and is_expired(date.fromisoformat(batch.expiry_date), self._clock.today())
                )
                if batch.status in {"expired", "writeoff", "quarantined", "recalled"}:
                    raise ValidationError(
                        f"التشغيلة {batch.batch_no} للصنف {product.name_ar} "
                        f"حالتها «{batch.status}» ولا يمكن إضافة كمية إليها. "
                        "استخدم رقم تشغيلة جديدًا أو أنهِ إجراء الحجر/الاستدعاء أولًا."
                    )
                if computed_expired:
                    raise ValidationError(
                        f"التشغيلة {batch.batch_no} للصنف {product.name_ar} منتهية الصلاحية "
                        f"({batch.expiry_date}). استخدم رقم تشغيلة جديدًا."
                    )
                if batch.status == "depleted":
                    batch.status = "active"
            batch.qty_received_base = batch.qty_received_base + item.qty_base
            batch.supplier_id = supplier.id
            batch.unit_cost_base = item.unit_cost_base
            item.batch_id = batch.id

            # Settle any negative shortage before valuing positive stock.
            shortage = shortage_batch(session, product.id)
            settled = Quantity.zero()
            if shortage is not None and shortage.qty_on_hand_base < Quantity.zero():
                settle_qty = min(item.qty_base, -shortage.qty_on_hand_base)
                if settle_qty > Quantity.zero():
                    apply_stock_delta(
                        session,
                        product=product,
                        batch=batch,
                        delta=-settle_qty,
                        movement_type="shortage_settlement",
                        actor_id=actor.user_id,
                        business_date=invoice.invoice_date,
                        ref_type="purchase_invoice",
                        ref_id=invoice.id,
                        reason="تسوية عجز من استلام",
                    )
                    apply_stock_delta(
                        session,
                        product=product,
                        batch=shortage,
                        delta=settle_qty,
                        movement_type="shortage_settlement",
                        actor_id=actor.user_id,
                        business_date=invoice.invoice_date,
                        ref_type="purchase_invoice",
                        ref_id=invoice.id,
                        reason=(
                            "تسوية عجز؛ فرق التكلفة مسجل في حركة المخزون "
                            f"(WAC {product.cost_wac} / استلام {item.unit_cost_base})"
                        ),
                    )
                    settled = settle_qty

            apply_stock_delta(
                session,
                product=product,
                batch=batch,
                delta=item.qty_base,
                movement_type="purchase",
                actor_id=actor.user_id,
                business_date=invoice.invoice_date,
                ref_type="purchase_invoice",
                ref_id=invoice.id,
                unit_cost=item.unit_cost_base,
            )

            positive_received = item.qty_base - settled
            if positive_received > Quantity.zero():
                old_positive = max(old_on_hand.amount, Decimal(0))
                new_qty = max(product.on_hand_base.amount, Decimal(0))
                if new_qty > 0:
                    old_value = old_positive * product.cost_wac.amount
                    added_value = positive_received.amount * item.unit_cost_base.amount
                    product.cost_wac = Money.rounded((old_value + added_value) / new_qty, places=4)
            product.updated_at = utc_now_iso()

        self._record_purchase_offers(session, actor, invoice, items)

        invoice.status = "posted"
        invoice.posted_by = actor.user_id
        invoice.posted_at = utc_now_iso()
        supplier.balance = supplier.balance + invoice.total
        session.add(
            SupplierLedger(
                uid=new_uid(),
                supplier_id=supplier.id,
                ts=utc_now_iso(),
                business_date=invoice.invoice_date,
                entry_type="purchase",
                debit=invoice.total,
                credit=Money.zero(),
                ref_type="purchase_invoice",
                ref_id=invoice.id,
                user_id=actor.user_id,
                notes=invoice.doc_no,
            )
        )
        session.flush()
        if invoice.paid_at_purchase > Money.zero():
            self._register_purchase_deposit(session, actor, supplier, invoice)
        write_audit(
            session,
            actor=actor,
            action="purchase.post",
            entity_type="purchase_invoice",
            entity_uid=invoice.uid,
            before={"status": "draft"},
            after={"status": "posted", "total": str(invoice.total)},
            reason=reason,
        )

    def _record_purchase_offers(
        self,
        session: Session,
        actor: Actor,
        invoice: PurchaseInvoice,
        items: Sequence[PurchaseItem],
    ) -> None:
        """Merge posted purchase lines into the best-offer table.

        This hook is part of posting, so its updates share the invoice
        transaction and never add a second audit row (``purchase.post`` already
        records the document).  Highest discount and lowest cost are kept;
        "last" values follow the newest invoice date.
        """
        now = utc_now_iso()
        cache: dict[tuple[int, int], SupplierProductOffer] = {}
        for item in items:
            key = (invoice.supplier_id, item.product_id)
            offer = cache.get(key)
            if offer is None:
                offer = session.scalar(
                    select(SupplierProductOffer).where(
                        SupplierProductOffer.supplier_id == invoice.supplier_id,
                        SupplierProductOffer.product_id == item.product_id,
                    )
                )
                if offer is None:
                    offer = SupplierProductOffer(
                        uid=new_uid(),
                        supplier_id=invoice.supplier_id,
                        product_id=item.product_id,
                        best_discount_bp=0,
                        last_discount_bp=0,
                        lowest_unit_cost_base=None,
                        last_unit_cost_base=None,
                        last_purchase_date="",
                        last_purchase_invoice_id=None,
                        source="purchase",
                        notes="",
                        updated_by=None,
                        updated_at=now,
                        created_at=now,
                    )
                    session.add(offer)
                cache[key] = offer
            discount_bp = _effective_line_discount_bp(item)
            cost = item.unit_cost_base
            offer.best_discount_bp = max(int(offer.best_discount_bp or 0), discount_bp)
            lowest = offer.lowest_unit_cost_base
            if lowest is None or cost < lowest:
                offer.lowest_unit_cost_base = cost
            if invoice.invoice_date >= (offer.last_purchase_date or ""):
                offer.last_discount_bp = discount_bp
                offer.last_unit_cost_base = cost
                offer.last_purchase_date = invoice.invoice_date
                offer.last_purchase_invoice_id = invoice.id
                offer.source = "purchase"
            offer.updated_by = actor.user_id
            offer.updated_at = now
        session.flush()

    def list_purchase_returns(
        self,
        *,
        actor: Actor | None = None,
        invoice_id: int | None = None,
        limit: int = 500,
    ) -> list[PurchaseReturnRow]:
        _require_purchase_read(actor)
        with self._db.read() as session:
            query = (
                select(PurchaseReturn, User)
                .join(User, User.id == PurchaseReturn.user_id)
                .order_by(PurchaseReturn.id.desc())
                .limit(limit)
            )
            if invoice_id is not None:
                query = query.where(PurchaseReturn.invoice_id == invoice_id)
            rows = session.execute(query).all()
            return [
                PurchaseReturnRow(
                    id=return_doc.id,
                    doc_no=return_doc.doc_no,
                    invoice_id=return_doc.invoice_id,
                    business_date=(return_doc.ts or "")[:10],
                    ts=return_doc.ts,
                    total=return_doc.total,
                    reason=return_doc.reason,
                    status=return_doc.status,
                    user_name=user.full_name,
                    reversed_at=return_doc.reversed_at,
                    reversal_reason=return_doc.reversal_reason,
                )
                for return_doc, user in rows
            ]

    def create_return(
        self,
        actor: Actor,
        *,
        invoice_id: int,
        lines: list[tuple[int, Quantity]],
        reason: str,
    ) -> int:
        require(actor, PURCHASES_RETURN)
        if not reason.strip():
            raise ValidationError("سبب مرتجع الشراء مطلوب")
        if not lines:
            raise ValidationError("أضف بندًا واحدًا على الأقل للمرتجع")
        with self._db.write_transaction() as session:
            self._check_clock(session, actor, "purchase.return")
            invoice = session.get(PurchaseInvoice, invoice_id)
            if invoice is None or invoice.status != "posted":
                raise ValidationError("المرتجع يتطلب فاتورة شراء مرحّلة")
            supplier = session.get(Supplier, invoice.supplier_id)
            if supplier is None:
                raise NotFoundError("المورد غير موجود")
            purchase_return = PurchaseReturn(
                uid=new_uid(),
                doc_no=next_sequence(session, "PRET"),
                invoice_id=invoice.id,
                supplier_id=supplier.id,
                ts=utc_now_iso(),
                total=Money.zero(),
                reason=reason.strip(),
                user_id=actor.user_id,
                status="posted",
            )
            session.add(purchase_return)
            # The INSERT above takes SQLite's writer lock inside this
            # transaction, so the cumulative check below cannot race another
            # return: a concurrent writer either waits for this commit or fails
            # instead of over-returning the same purchase line.
            session.flush()
            # INV-A-01: a purchase line may be returned over several documents;
            # the running total must never exceed the quantity received.
            returned_rows = session.execute(
                select(
                    PurchaseReturnItem.purchase_item_id,
                    func.coalesce(func.sum(PurchaseReturnItem.qty_base), 0),
                )
                .join(PurchaseReturn, PurchaseReturn.id == PurchaseReturnItem.return_id)
                .where(
                    PurchaseReturn.invoice_id == invoice.id,
                    PurchaseReturn.status == "posted",
                )
                .group_by(PurchaseReturnItem.purchase_item_id)
            ).all()
            already_returned: dict[int, Quantity] = {
                item_id: quantity_from_sum(total) for item_id, total in returned_rows
            }
            requested_here: dict[int, Quantity] = {}
            total = Money.zero()
            products_seen: dict[int, Product] = {}
            qty_before_by_product: dict[int, Quantity] = {}
            wac_before_by_product: dict[int, Money] = {}
            returned_qty_by_product: dict[int, Quantity] = {}
            returned_value_by_product: dict[int, Decimal] = {}
            for purchase_item_id, qty_base in lines:
                item = session.get(PurchaseItem, purchase_item_id)
                if item is None or item.invoice_id != invoice.id:
                    raise NotFoundError("بند الشراء غير موجود في الفاتورة")
                if qty_base <= Quantity.zero():
                    raise ValidationError("كمية المرتجع يجب أن تكون أكبر من صفر")
                previous = already_returned.get(item.id, Quantity.zero()) + requested_here.get(
                    item.id, Quantity.zero()
                )
                if previous + qty_base > item.qty_base:
                    remaining = item.qty_base - previous
                    raise ValidationError(
                        "إجمالي مرتجع بند الشراء يتجاوز الكمية المستلمة؛ "
                        f"المتبقي القابل للإرجاع: {remaining}"
                    )
                requested_here[item.id] = requested_here.get(item.id, Quantity.zero()) + qty_base
                batch = session.get(Batch, item.batch_id) if item.batch_id else None
                if batch is None:
                    raise NotFoundError("تشغيلة بند الشراء غير موجودة")
                if qty_base > batch.qty_on_hand_base:
                    raise ValidationError(
                        f"الكمية المتاحة في التشغيلة {batch.batch_no} أقل من كمية المرتجع"
                    )
                product = session.get(Product, item.product_id)
                if product is None:
                    raise NotFoundError("الصنف غير موجود")
                if product.id not in products_seen:
                    products_seen[product.id] = product
                    qty_before_by_product[product.id] = product.on_hand_base
                    wac_before_by_product[product.id] = product.cost_wac
                    returned_qty_by_product[product.id] = Quantity.zero()
                    returned_value_by_product[product.id] = Decimal(0)
                returned_qty_by_product[product.id] = returned_qty_by_product[product.id] + qty_base
                returned_value_by_product[product.id] = (
                    returned_value_by_product[product.id]
                    + qty_base.amount * item.unit_cost_base.amount
                )
                apply_stock_delta(
                    session,
                    product=product,
                    batch=batch,
                    delta=-qty_base,
                    movement_type="purchase_return",
                    actor_id=actor.user_id,
                    business_date=self._clock.today().isoformat(),
                    ref_type="purchase_return",
                    ref_id=purchase_return.id,
                    reason=reason,
                    unit_cost=item.unit_cost_base,
                )
                line_total = Money.rounded(item.unit_cost_base.amount * qty_base.amount, places=2)
                session.add(
                    PurchaseReturnItem(
                        return_id=purchase_return.id,
                        purchase_item_id=item.id,
                        batch_id=batch.id,
                        qty_base=qty_base,
                        unit_cost_base=item.unit_cost_base,
                        total=line_total,
                    )
                )
                total = total + line_total
            wac_changes: list[dict[str, Any]] = []
            for product_id, product in products_seen.items():
                change = wac_after_return(
                    qty_before=qty_before_by_product[product_id],
                    wac_before=wac_before_by_product[product_id],
                    returned_qty=returned_qty_by_product[product_id],
                    returned_value=returned_value_by_product[product_id],
                )
                product.cost_wac = change.wac_after
                product.updated_at = utc_now_iso()
                wac_changes.append(wac_audit_entry(change, product_id=product_id))
            purchase_return.total = round_money_2(total)
            returned_before = money_from_sum(
                session.scalar(
                    select(func.coalesce(func.sum(PurchaseReturn.total), 0)).where(
                        PurchaseReturn.invoice_id == invoice.id,
                        PurchaseReturn.status == "posted",
                        PurchaseReturn.id != purchase_return.id,
                    )
                )
                or 0
            )
            due_before_return = self._invoice_due(invoice, returned_before)
            supplier.balance = supplier.balance - purchase_return.total
            session.add(
                SupplierLedger(
                    uid=new_uid(),
                    supplier_id=supplier.id,
                    ts=utc_now_iso(),
                    business_date=self._clock.today().isoformat(),
                    entry_type="return",
                    debit=Money.zero(),
                    credit=purchase_return.total,
                    ref_type="purchase_return",
                    ref_id=purchase_return.id,
                    user_id=actor.user_id,
                    notes=reason,
                )
            )
            return_credit = return_excess_credit(purchase_return.total, due_before_return)
            if return_credit > Money.zero():
                session.add(
                    SupplierCreditEntry(
                        uid=new_uid(),
                        supplier_id=supplier.id,
                        source_type="return",
                        source_id=purchase_return.id,
                        business_date=self._clock.today().isoformat(),
                        ts=utc_now_iso(),
                        amount=return_credit,
                        remaining_amount=return_credit,
                        status="active",
                        notes=reason,
                    )
                )
            write_audit(
                session,
                actor=actor,
                action="purchase.return",
                entity_type="purchase_return",
                entity_uid=purchase_return.uid,
                after={"total": str(purchase_return.total), "wac_changes": wac_changes},
                reason=reason,
            )
            return purchase_return.id

    def reverse_purchase_return(
        self,
        actor: Actor,
        return_id: int,
        *,
        reason: str,
    ) -> int:
        """Reverse one posted purchase return without deleting the original.

        Every item is restored to its original batch and averages the current
        product WAC with the original ``unit_cost_base``.  Because WAC is stored
        at four decimal places, this recomposition is not guaranteed to be a
        bit-exact inverse of the original return's WAC change; the recalculated
        values are recorded in the audit entry.  Repeating the call on an
        already reversed return returns its id without writing anything.
        """
        require(actor, PURCHASES_RETURN_REVERSE)
        if not reason.strip():
            raise ValidationError("سبب عكس مرتجع الشراء مطلوب")
        with self._db.write_transaction() as session:
            self._check_clock(session, actor, "purchase.return.reverse")
            return_doc = session.get(PurchaseReturn, return_id)
            if return_doc is None:
                raise NotFoundError("مرتجع الشراء غير موجود")
            if return_doc.status == "reversed":
                return return_doc.id
            if return_doc.status != "posted":
                raise ValidationError("لا يمكن عكس مرتجع شراء غير مرحّل")
            invoice = session.get(PurchaseInvoice, return_doc.invoice_id)
            if invoice is None:
                raise NotFoundError("فاتورة الشراء غير موجودة")
            if invoice.status != "posted":
                raise ValidationError("لا يمكن عكس مرتجع لفاتورة شراء غير مرحّلة")
            supplier = session.get(Supplier, return_doc.supplier_id)
            if supplier is None:
                raise NotFoundError("المورد غير موجود")
            items = session.scalars(
                select(PurchaseReturnItem)
                .where(PurchaseReturnItem.return_id == return_doc.id)
                .order_by(PurchaseReturnItem.id)
            ).all()
            if not items:
                raise ValidationError("مرتجع الشراء لا يحتوي على بنود قابلة للعكس")
            prepared: list[tuple[PurchaseReturnItem, Batch, Product]] = []
            for item in items:
                batch = session.get(Batch, item.batch_id)
                if batch is None:
                    raise NotFoundError("تشغيلة مرتجع الشراء غير موجودة")
                if batch.status in {"writeoff", "recalled"}:
                    state = "معدومة" if batch.status == "writeoff" else "مسحوبة"
                    raise ValidationError(
                        f"لا يمكن عكس مرتجع الشراء لأن التشغيلة {batch.batch_no} {state}؛ "
                        "لا يمكن إعادة الكمية إلى تشغيلة غير صالحة."
                    )
                product = session.get(Product, batch.product_id)
                if product is None:
                    raise NotFoundError("الصنف غير موجود")
                prepared.append((item, batch, product))
            credit_entry = session.scalar(
                select(SupplierCreditEntry).where(
                    SupplierCreditEntry.source_type == "return",
                    SupplierCreditEntry.source_id == return_doc.id,
                )
            )
            if credit_entry is not None:
                allocated = session.scalar(
                    select(SupplierCreditAllocation.id)
                    .where(SupplierCreditAllocation.entry_id == credit_entry.id)
                    .limit(1)
                )
                if (
                    credit_entry.status != "active"
                    or credit_entry.remaining_amount != credit_entry.amount
                    or allocated is not None
                ):
                    raise ValidationError(
                        "لا يمكن عكس مرتجع الشراء لأن جزءًا من رصيده الدائن استُخدم أو استُرد. "
                        "أعد أولًا تسوية تأثير الرصيد الدائن."
                    )
            business_date = self._clock.today().isoformat()
            supplier_balance_before = supplier.balance
            wac_changes: list[dict[str, Any]] = []
            stock_lines: list[dict[str, str]] = []
            for item, batch, product in prepared:
                qty_before = product.on_hand_base
                wac_before = product.cost_wac
                batch_qty_before = batch.qty_on_hand_base
                apply_stock_delta(
                    session,
                    product=product,
                    batch=batch,
                    delta=item.qty_base,
                    movement_type="purchase_return_reversal",
                    actor_id=actor.user_id,
                    business_date=business_date,
                    ref_type="purchase_return",
                    ref_id=return_doc.id,
                    reason=reason.strip(),
                    unit_cost=item.unit_cost_base,
                )
                change = wac_after_addition(
                    qty_before=qty_before,
                    wac_before=wac_before,
                    added_qty=item.qty_base,
                    unit_cost=item.unit_cost_base,
                )
                product.cost_wac = change.wac_after
                product.updated_at = utc_now_iso()
                wac_entry = wac_audit_entry(change, product_id=product.id)
                wac_entry["return_item_id"] = item.id
                wac_entry["unit_cost"] = str(item.unit_cost_base)
                wac_changes.append(wac_entry)
                stock_lines.append(
                    {
                        "return_item_id": str(item.id),
                        "product_id": str(product.id),
                        "batch_id": str(batch.id),
                        "qty_restored": str(item.qty_base),
                        "batch_qty_before": str(batch_qty_before),
                        "batch_qty_after": str(batch.qty_on_hand_base),
                        "batch_status_after": batch.status,
                    }
                )
            supplier.balance = supplier.balance + return_doc.total
            session.add(
                SupplierLedger(
                    uid=new_uid(),
                    supplier_id=supplier.id,
                    ts=utc_now_iso(),
                    business_date=business_date,
                    entry_type="return_reversal",
                    debit=return_doc.total,
                    credit=Money.zero(),
                    ref_type="purchase_return",
                    ref_id=return_doc.id,
                    user_id=actor.user_id,
                    notes=f"عكس مرتجع شراء — {reason.strip()}",
                )
            )
            credit_voided = Money.zero()
            if credit_entry is not None:
                credit_voided = credit_entry.remaining_amount
                credit_entry.remaining_amount = Money.zero()
                credit_entry.status = "voided"
                credit_entry.notes = f"{credit_entry.notes} — أُلغي بعكس مرتجع الشراء".strip(" —")
            return_doc.status = "reversed"
            return_doc.reversed_at = utc_now_iso()
            return_doc.reversed_by = actor.user_id
            return_doc.reversal_reason = reason.strip()
            write_audit(
                session,
                actor=actor,
                action="purchase.return.reverse",
                entity_type="purchase_return",
                entity_uid=return_doc.uid,
                before={
                    "status": "posted",
                    "total": str(return_doc.total),
                    "supplier_balance": str(supplier_balance_before),
                },
                after={
                    "status": "reversed",
                    "total": str(return_doc.total),
                    "supplier_balance": str(supplier.balance),
                    "credit_voided": str(credit_voided),
                    "stock_lines": stock_lines,
                    "wac_changes": wac_changes,
                    "wac_note": (
                        "إعادة احتساب WAC بالإضافة قد لا تكون معاكسًا حسابيًا تامًا "
                        "بسبب تقريب WAC إلى أربع منازل عشرية."
                    ),
                },
                reason=reason.strip(),
            )
            return return_doc.id

    # ---------------------------------------------------------- payments
    def _invoice_due_in_session(self, session: Session, invoice: PurchaseInvoice) -> Money:
        returned = money_from_sum(
            session.scalar(
                select(func.coalesce(func.sum(PurchaseReturn.total), 0)).where(
                    PurchaseReturn.invoice_id == invoice.id,
                    PurchaseReturn.status == "posted",
                )
            )
            or 0
        )
        return self._invoice_due(invoice, returned)

    def _create_payment(
        self,
        session: Session,
        actor: Actor,
        supplier: Supplier,
        *,
        amount: Money,
        method: str,
        business_date: str,
        reference: str,
        notes: str,
        idempotency_key: str | None,
        shift_id: int | None,
        allocations: list[tuple[PurchaseInvoice, Money]],
        audit_action: str = "supplier.payment",
        reason: str = "",
    ) -> SupplierPayment:
        payment = SupplierPayment(
            uid=new_uid(),
            supplier_id=supplier.id,
            amount=amount,
            method=method,
            shift_id=shift_id,
            business_date=business_date,
            reference=reference.strip(),
            status="posted",
            idempotency_key=idempotency_key,
            ts=utc_now_iso(),
            user_id=actor.user_id,
            notes=notes.strip(),
        )
        session.add(payment)
        session.flush()
        allocated = Money.zero()
        for invoice, applied in allocations:
            session.add(
                SupplierPaymentAllocation(
                    payment_id=payment.id, invoice_id=invoice.id, amount=applied
                )
            )
            invoice.paid_total = invoice.paid_total + applied
            allocated = allocated + applied
        supplier.balance = supplier.balance - amount
        ledger_notes = " — ".join(part for part in (reference.strip(), notes.strip()) if part)
        session.add(
            SupplierLedger(
                uid=new_uid(),
                supplier_id=supplier.id,
                ts=utc_now_iso(),
                business_date=business_date,
                entry_type="payment",
                debit=Money.zero(),
                credit=amount,
                ref_type="supplier_payment",
                ref_id=payment.id,
                user_id=actor.user_id,
                notes=ledger_notes or f"سداد مورد رقم {payment.id}",
            )
        )
        if method == "cash" and shift_id is not None:
            record_cash_movement(
                session,
                actor=actor,
                shift_id=shift_id,
                direction="out",
                amount=amount,
                category="supplier_payment",
                ref_type="supplier_payment",
                ref_id=payment.id,
                notes=ledger_notes,
            )
        credit_amount = overpayment_credit(amount, allocated)
        if credit_amount > Money.zero():
            session.add(
                SupplierCreditEntry(
                    uid=new_uid(),
                    supplier_id=supplier.id,
                    source_type="payment",
                    source_id=payment.id,
                    business_date=business_date,
                    ts=utc_now_iso(),
                    amount=credit_amount,
                    remaining_amount=credit_amount,
                    status="active",
                    notes=ledger_notes or f"دفعة مورد غير مخصصة رقم {payment.id}",
                )
            )
        write_audit(
            session,
            actor=actor,
            action=audit_action,
            entity_type="supplier_payment",
            entity_uid=payment.uid,
            after={
                "amount": str(amount),
                "allocated": str(allocated),
                "unallocated": str(amount - allocated),
                "method": method,
                "reference": reference.strip(),
                "business_date": business_date,
            },
            reason=reason or ledger_notes,
        )
        return payment

    def _register_purchase_deposit(
        self, session: Session, actor: Actor, supplier: Supplier, invoice: PurchaseInvoice
    ) -> None:
        key = f"purchase:{invoice.uid}:paid_at_purchase"
        if session.scalar(select(SupplierPayment).where(SupplierPayment.idempotency_key == key)):
            return
        method = invoice.paid_at_purchase_method or "cash"
        if method not in PAYMENT_METHODS:
            raise ValidationError("طريقة دفع المبلغ المدفوع عند الشراء غير صالحة")
        shift = open_shift(session)
        if method == "cash" and shift is None:
            raise ValidationError("افتح وردية أولًا لتسجيل المبلغ المدفوع عند الشراء نقدًا")
        self._create_payment(
            session,
            actor,
            supplier,
            amount=invoice.paid_at_purchase,
            method=method,
            business_date=invoice.invoice_date,
            reference=invoice.paid_at_purchase_reference,
            notes="مدفوع عند الشراء",
            idempotency_key=key,
            shift_id=shift.id if shift is not None else None,
            allocations=[(invoice, invoice.paid_at_purchase)],
            audit_action="supplier.payment.purchase",
            reason=invoice.doc_no,
        )

    def _build_allocations(
        self,
        session: Session,
        supplier: Supplier,
        amount: Money,
        manual_allocations: list[tuple[int, Money]] | None,
        auto_allocate: bool,
    ) -> tuple[list[tuple[PurchaseInvoice, Money]], Money]:
        allocations: list[tuple[PurchaseInvoice, Money]] = []
        seen: set[int] = set()
        remaining = amount
        if manual_allocations:
            for invoice_id, value in manual_allocations:
                if value <= Money.zero():
                    raise ValidationError("تخصيص الدفعة يجب أن يكون أكبر من صفر")
                if invoice_id in seen:
                    raise ValidationError("لا يمكن تخصيص الدفعة لنفس الفاتورة أكثر من مرة")
                invoice = session.get(PurchaseInvoice, invoice_id)
                if (
                    invoice is None
                    or invoice.supplier_id != supplier.id
                    or invoice.status != "posted"
                ):
                    raise ValidationError("فاتورة التخصيص غير صالحة أو لا تتبع هذا المورد")
                due = self._invoice_due_in_session(session, invoice)
                if value > due:
                    raise ValidationError(
                        f"التخصيص أكبر من المتبقي على الفاتورة {invoice.doc_no}؛ المتاح {due}"
                    )
                if value > remaining:
                    raise ValidationError("إجمالي التخصيص أكبر من مبلغ الدفعة")
                allocations.append((invoice, value))
                seen.add(invoice.id)
                remaining = remaining - value
        if auto_allocate and remaining > Money.zero():
            open_invoices = session.scalars(
                select(PurchaseInvoice)
                .where(
                    PurchaseInvoice.supplier_id == supplier.id,
                    PurchaseInvoice.status == "posted",
                    PurchaseInvoice.paid_total < PurchaseInvoice.total,
                )
                .order_by(PurchaseInvoice.invoice_date, PurchaseInvoice.id)
            ).all()
            for invoice in open_invoices:
                if remaining <= Money.zero():
                    break
                if invoice.id in seen:
                    continue
                due = self._invoice_due_in_session(session, invoice)
                if due <= Money.zero():
                    continue
                applied = due if due <= remaining else remaining
                allocations.append((invoice, applied))
                remaining = remaining - applied
        return allocations, remaining

    def pay_supplier(
        self,
        actor: Actor,
        *,
        supplier_id: int,
        amount: Money,
        method: str = "cash",
        reference: str = "",
        notes: str = "",
        manual_allocations: list[tuple[int, Money]] | None = None,
        auto_allocate: bool = False,
        business_date: str | None = None,
        idempotency_key: str | None = None,
    ) -> int:
        require(actor, SUPPLIER_PAYMENT_CREATE)
        if amount <= Money.zero():
            raise ValidationError("مبلغ السداد يجب أن يكون أكبر من صفر")
        if method not in PAYMENT_METHODS:
            raise ValidationError("طريقة السداد غير صالحة")
        try:
            business_day = parse_date_text(business_date) if business_date else self._clock.today()
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc
        if method == "cash":
            require(actor, CASH_MOVEMENT)
        with self._db.write_transaction() as session:
            self._check_clock(session, actor, "supplier.pay")
            if idempotency_key:
                existing = session.scalar(
                    select(SupplierPayment).where(
                        SupplierPayment.idempotency_key == idempotency_key
                    )
                )
                if existing is not None:
                    return existing.id
            supplier = session.get(Supplier, supplier_id)
            if supplier is None:
                raise NotFoundError("المورد غير موجود")
            shift = open_shift(session)
            if method == "cash" and shift is None:
                raise ValidationError("افتح وردية أولًا لسداد نقدي")
            allocations, unallocated = self._build_allocations(
                session, supplier, amount, manual_allocations, auto_allocate
            )
            payment = self._create_payment(
                session,
                actor,
                supplier,
                amount=amount,
                method=method,
                business_date=business_day.isoformat(),
                reference=reference,
                notes=notes,
                idempotency_key=idempotency_key,
                shift_id=shift.id if shift is not None else None,
                allocations=allocations,
                reason=notes,
            )
            if unallocated > Money.zero():
                # Phase 6A decision: the unallocated remainder is an explicit
                # supplier credit balance, never silently written off.
                write_audit(
                    session,
                    actor=actor,
                    action="supplier.payment.credit",
                    entity_type="supplier_payment",
                    entity_uid=payment.uid,
                    after={"unallocated": str(unallocated)},
                    reason="جزء غير مخصص من دفعة المورد يظل رصيدًا دائنًا",
                )
            return payment.id

    def reverse_payment(self, actor: Actor, payment_id: int, *, reason: str) -> int:
        require(actor, SUPPLIER_PAYMENT_REVERSE)
        if not reason.strip():
            raise ValidationError("سبب عكس الدفعة مطلوب")
        with self._db.write_transaction() as session:
            self._check_clock(session, actor, "supplier.payment.reverse")
            payment = session.get(SupplierPayment, payment_id)
            if payment is None:
                raise NotFoundError("دفعة المورد غير موجودة")
            if payment.status == "reversed":
                return payment.id
            if payment.status != "posted":
                raise ValidationError("لا يمكن عكس دفعة غير مرحّلة")
            if payment.method == "cash":
                require(actor, CASH_MOVEMENT)
                shift = open_shift(session)
                if shift is None:
                    raise ValidationError("افتح وردية أولًا لعكس سداد نقدي")
            else:
                shift = None
            supplier = session.get(Supplier, payment.supplier_id)
            if supplier is None:
                raise NotFoundError("المورد غير موجود")
            credit_entry = session.scalar(
                select(SupplierCreditEntry).where(
                    SupplierCreditEntry.source_type == "payment",
                    SupplierCreditEntry.source_id == payment.id,
                )
            )
            if credit_entry is not None and (
                credit_entry.status != "active"
                or credit_entry.remaining_amount != credit_entry.amount
            ):
                raise ValidationError(
                    "لا يمكن عكس الدفعة لأن جزءًا من رصيدها الدائن استُخدم أو استُرد. "
                    "أعد أولًا تسوية تأثير الرصيد الدائن."
                )
            allocations = session.scalars(
                select(SupplierPaymentAllocation).where(
                    SupplierPaymentAllocation.payment_id == payment.id
                )
            ).all()
            for allocation in allocations:
                invoice = session.get(PurchaseInvoice, allocation.invoice_id)
                if invoice is None:
                    continue
                invoice.paid_total = invoice.paid_total - allocation.amount
                if invoice.paid_total < Money.zero():
                    invoice.paid_total = Money.zero()
            supplier.balance = supplier.balance + payment.amount
            payment.status = "reversed"
            payment.reversed_at = utc_now_iso()
            payment.reversed_by = actor.user_id
            payment.reversal_reason = reason.strip()
            if credit_entry is not None:
                credit_entry.remaining_amount = Money.zero()
                credit_entry.status = "voided"
                credit_entry.notes = f"{credit_entry.notes} — أُلغي بعكس الدفعة".strip(" —")
            session.add(
                SupplierLedger(
                    uid=new_uid(),
                    supplier_id=supplier.id,
                    ts=utc_now_iso(),
                    business_date=self._clock.today().isoformat(),
                    entry_type="payment_reversal",
                    debit=payment.amount,
                    credit=Money.zero(),
                    ref_type="supplier_payment",
                    ref_id=payment.id,
                    user_id=actor.user_id,
                    notes=f"عكس سداد — {reason.strip()}",
                )
            )
            if payment.method == "cash" and shift is not None:
                record_cash_movement(
                    session,
                    actor=actor,
                    shift_id=shift.id,
                    direction="in",
                    amount=payment.amount,
                    category="supplier_payment_reversal",
                    ref_type="supplier_payment",
                    ref_id=payment.id,
                    notes=f"عكس سداد — {reason.strip()}",
                )
            write_audit(
                session,
                actor=actor,
                action="supplier.payment.reverse",
                entity_type="supplier_payment",
                entity_uid=payment.uid,
                before={"status": "posted"},
                after={
                    "status": "reversed",
                    "amount": str(payment.amount),
                    "allocations": len(allocations),
                },
                reason=reason,
            )
            return payment.id

    # ------------------------------------------------------------ credit cycle
    @staticmethod
    def _active_credit_entries(session: Session, supplier_id: int) -> list[SupplierCreditEntry]:
        return list(
            session.scalars(
                select(SupplierCreditEntry)
                .where(
                    SupplierCreditEntry.supplier_id == supplier_id,
                    SupplierCreditEntry.status == "active",
                    SupplierCreditEntry.remaining_amount > Money.zero(),
                )
                .order_by(
                    SupplierCreditEntry.business_date,
                    SupplierCreditEntry.ts,
                    SupplierCreditEntry.id,
                )
            ).all()
        )

    @staticmethod
    def _available_credit_in_session(session: Session, supplier_id: int) -> Money:
        total = session.scalar(
            select(func.coalesce(func.sum(SupplierCreditEntry.remaining_amount), 0)).where(
                SupplierCreditEntry.supplier_id == supplier_id,
                SupplierCreditEntry.status == "active",
            )
        )
        return money_from_sum(total or 0)

    @staticmethod
    def _replay_credit_operation(session: Session, key: str | None, fingerprint: str) -> int | None:
        if key is None:
            return None
        existing = session.scalar(
            select(SupplierCreditOperation).where(SupplierCreditOperation.idempotency_key == key)
        )
        if existing is None:
            return None
        if existing.request_fingerprint != fingerprint:
            raise ConflictError(
                "مفتاح منع التكرار مرتبط بعملية رصيد دائن ببيانات مختلفة. "
                "لم تُكتب أي حركة جديدة؛ استخدم مفتاحًا جديدًا."
            )
        return existing.id

    def _build_credit_invoice_allocations(
        self,
        session: Session,
        supplier: Supplier,
        amount: Money,
        manual_allocations: list[tuple[int, Money]] | None,
        auto_allocate: bool,
    ) -> list[tuple[PurchaseInvoice, Money]]:
        allocations: list[tuple[PurchaseInvoice, Money]] = []
        seen: set[int] = set()
        remaining = amount
        if manual_allocations:
            for invoice_id, value in manual_allocations:
                if value <= Money.zero():
                    raise ValidationError(
                        "توزيع الرصيد الدائن على الفاتورة يجب أن يكون أكبر من صفر"
                    )
                if invoice_id in seen:
                    raise ValidationError(
                        "لا يمكن توزيع الرصيد الدائن على نفس الفاتورة أكثر من مرة"
                    )
                invoice = session.get(PurchaseInvoice, invoice_id)
                if (
                    invoice is None
                    or invoice.supplier_id != supplier.id
                    or invoice.status != "posted"
                ):
                    raise ValidationError("فاتورة التسوية غير صالحة أو لا تتبع هذا المورد")
                due = self._invoice_due_in_session(session, invoice)
                if value > due:
                    raise ValidationError(
                        f"مبلغ التسوية أكبر من المتبقي على الفاتورة {invoice.doc_no}؛ المتاح {due}"
                    )
                if value > remaining:
                    raise ValidationError("إجمالي توزيع الرصيد الدائن أكبر من مبلغ التسوية")
                allocations.append((invoice, value))
                seen.add(invoice.id)
                remaining = remaining - value
        if auto_allocate and remaining > Money.zero():
            open_invoices = session.scalars(
                select(PurchaseInvoice)
                .where(
                    PurchaseInvoice.supplier_id == supplier.id,
                    PurchaseInvoice.status == "posted",
                    PurchaseInvoice.paid_total < PurchaseInvoice.total,
                )
                .order_by(PurchaseInvoice.invoice_date, PurchaseInvoice.id)
            ).all()
            for invoice in open_invoices:
                if remaining <= Money.zero():
                    break
                if invoice.id in seen:
                    continue
                due = self._invoice_due_in_session(session, invoice)
                if due <= Money.zero():
                    continue
                applied = due if due <= remaining else remaining
                allocations.append((invoice, applied))
                remaining = remaining - applied
        if not allocations and not auto_allocate:
            raise ValidationError("حدد فاتورة أو اختر التوزيع التلقائي FIFO لتسوية الرصيد الدائن")
        if remaining > Money.zero():
            raise ValidationError(
                "المتبقي من مبلغ التسوية أكبر من إجمالي المتبقي على الفواتير المفتوحة؛ "
                f"غير الموزع {remaining}"
            )
        return allocations

    def _consume_credit_entries(
        self, entries: list[SupplierCreditEntry], amount: Money
    ) -> list[tuple[SupplierCreditEntry, Money]]:
        takes, remainder = consume_credit_fifo(
            [entry.remaining_amount for entry in entries], amount
        )
        if remainder > Money.zero():
            available = Money.zero()
            for entry in entries:
                available = available + entry.remaining_amount
            raise ValidationError(f"الرصيد الدائن المتاح غير كافٍ؛ المتاح {available}")
        consumed: list[tuple[SupplierCreditEntry, Money]] = []
        for entry, taken in zip(entries, takes, strict=True):
            if taken <= Money.zero():
                continue
            entry.remaining_amount = entry.remaining_amount - taken
            if entry.remaining_amount <= Money.zero():
                entry.remaining_amount = Money.zero()
                entry.status = "used"
            consumed.append((entry, taken))
        return consumed

    def apply_supplier_credit(
        self,
        actor: Actor,
        *,
        supplier_id: int,
        amount: Money,
        manual_allocations: list[tuple[int, Money]] | None = None,
        auto_allocate: bool = False,
        business_date: str | None = None,
        notes: str = "",
        idempotency_key: str | None = None,
    ) -> int:
        """Apply supplier credit to open invoices without cash or ledger movement."""
        require(actor, SUPPLIER_PAYMENT_CREATE)
        if amount <= Money.zero():
            raise ValidationError("مبلغ تسوية الرصيد الدائن يجب أن يكون أكبر من صفر")
        try:
            business_day = parse_date_text(business_date) if business_date else self._clock.today()
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc
        key = idempotency_key.strip() if idempotency_key else None
        fingerprint = credit_operation_fingerprint(
            operation_type="apply",
            supplier_id=supplier_id,
            amount=amount,
            business_date=business_day,
            manual_allocations=manual_allocations,
            auto_allocate=auto_allocate,
            notes=notes,
        )
        with self._db.write_transaction() as session:
            self._check_clock(session, actor, "supplier.credit.apply")
            replayed = self._replay_credit_operation(session, key, fingerprint)
            if replayed is not None:
                return replayed
            supplier = session.get(Supplier, supplier_id)
            if supplier is None:
                raise NotFoundError("المورد غير موجود")
            available_before = self._available_credit_in_session(session, supplier_id)
            if available_before < amount:
                raise ValidationError(f"الرصيد الدائن المتاح غير كافٍ؛ المتاح {available_before}")
            allocations = self._build_credit_invoice_allocations(
                session, supplier, amount, manual_allocations, auto_allocate
            )
            entries = self._active_credit_entries(session, supplier_id)
            consumed = self._consume_credit_entries(entries, amount)
            operation = SupplierCreditOperation(
                uid=new_uid(),
                supplier_id=supplier_id,
                operation_type="apply",
                amount=amount,
                business_date=business_day.isoformat(),
                ts=utc_now_iso(),
                user_id=actor.user_id,
                invoice_id=allocations[0][0].id if len(allocations) == 1 else None,
                cash_movement_id=None,
                idempotency_key=key,
                request_fingerprint=fingerprint,
                reference="",
                notes=notes.strip(),
            )
            session.add(operation)
            session.flush()
            credit_slices: list[dict[str, object]] = []
            entry_cursor = 0
            entry_left = consumed[0][1] if consumed else Money.zero()
            for invoice, applied in allocations:
                invoice_left = applied
                while invoice_left > Money.zero():
                    entry, _total_taken = consumed[entry_cursor]
                    part = entry_left if entry_left <= invoice_left else invoice_left
                    session.add(
                        SupplierCreditAllocation(
                            operation_id=operation.id,
                            entry_id=entry.id,
                            invoice_id=invoice.id,
                            amount=part,
                        )
                    )
                    if entry.source_type == "payment" and entry.source_id is not None:
                        session.add(
                            SupplierPaymentAllocation(
                                payment_id=entry.source_id,
                                invoice_id=invoice.id,
                                amount=part,
                            )
                        )
                    credit_slices.append(
                        {
                            "entry_id": entry.id,
                            "source_type": entry.source_type,
                            "invoice_id": invoice.id,
                            "amount": str(part),
                        }
                    )
                    invoice_left = invoice_left - part
                    entry_left = entry_left - part
                    if entry_left <= Money.zero():
                        entry_cursor += 1
                        if entry_cursor < len(consumed):
                            entry_left = consumed[entry_cursor][1]
                invoice.paid_total = invoice.paid_total + applied
            write_audit(
                session,
                actor=actor,
                action="supplier.credit.apply",
                entity_type="supplier_credit_operation",
                entity_uid=operation.uid,
                before={"available_credit": str(available_before)},
                after={
                    "operation_id": operation.id,
                    "operation_type": "apply",
                    "amount": str(amount),
                    "invoice_allocations": [
                        {
                            "invoice_id": invoice.id,
                            "doc_no": invoice.doc_no,
                            "amount": str(applied),
                        }
                        for invoice, applied in allocations
                    ],
                    "credit_slices": credit_slices,
                    "available_after": str(available_before - amount),
                },
                reason=notes.strip() or "تسوية رصيد دائن على الفواتير",
            )
            return operation.id

    def refund_supplier_credit(
        self,
        actor: Actor,
        *,
        supplier_id: int,
        amount: Money,
        reference: str = "",
        notes: str = "",
        business_date: str | None = None,
        idempotency_key: str | None = None,
    ) -> int:
        """Refund available supplier credit in cash during an open shift."""
        require(actor, SUPPLIER_PAYMENT_CREATE)
        require(actor, CASH_MOVEMENT)
        if amount <= Money.zero():
            raise ValidationError("مبلغ استرداد الرصيد الدائن يجب أن يكون أكبر من صفر")
        try:
            business_day = parse_date_text(business_date) if business_date else self._clock.today()
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc
        key = idempotency_key.strip() if idempotency_key else None
        fingerprint = credit_operation_fingerprint(
            operation_type="refund",
            supplier_id=supplier_id,
            amount=amount,
            business_date=business_day,
            reference=reference,
            notes=notes,
        )
        with self._db.write_transaction() as session:
            self._check_clock(session, actor, "supplier.credit.refund")
            replayed = self._replay_credit_operation(session, key, fingerprint)
            if replayed is not None:
                return replayed
            supplier = session.get(Supplier, supplier_id)
            if supplier is None:
                raise NotFoundError("المورد غير موجود")
            shift = open_shift(session)
            if shift is None:
                raise ValidationError("افتح وردية أولًا لاسترداد رصيد دائن نقدي")
            available_before = self._available_credit_in_session(session, supplier_id)
            if available_before < amount:
                raise ValidationError(f"الرصيد الدائن المتاح غير كافٍ؛ المتاح {available_before}")
            entries = self._active_credit_entries(session, supplier_id)
            consumed = self._consume_credit_entries(entries, amount)
            operation = SupplierCreditOperation(
                uid=new_uid(),
                supplier_id=supplier_id,
                operation_type="refund",
                amount=amount,
                business_date=business_day.isoformat(),
                ts=utc_now_iso(),
                user_id=actor.user_id,
                invoice_id=None,
                cash_movement_id=None,
                idempotency_key=key,
                request_fingerprint=fingerprint,
                reference=reference.strip(),
                notes=notes.strip(),
            )
            session.add(operation)
            session.flush()
            for entry, taken in consumed:
                session.add(
                    SupplierCreditAllocation(
                        operation_id=operation.id,
                        entry_id=entry.id,
                        invoice_id=None,
                        amount=taken,
                    )
                )
            ledger_notes = (
                " — ".join(part for part in (reference.strip(), notes.strip()) if part)
                or f"استرداد رصيد دائن رقم {operation.id}"
            )
            session.add(
                SupplierLedger(
                    uid=new_uid(),
                    supplier_id=supplier.id,
                    ts=utc_now_iso(),
                    business_date=business_day.isoformat(),
                    entry_type="credit_refund",
                    debit=amount,
                    credit=Money.zero(),
                    ref_type="supplier_credit_operation",
                    ref_id=operation.id,
                    user_id=actor.user_id,
                    notes=ledger_notes,
                )
            )
            supplier.balance = supplier.balance + amount
            movement = record_cash_movement(
                session,
                actor=actor,
                shift_id=shift.id,
                direction="in",
                amount=amount,
                category="supplier_credit_refund",
                ref_type="supplier_credit_operation",
                ref_id=operation.id,
                notes=ledger_notes,
            )
            operation.cash_movement_id = movement.id
            write_audit(
                session,
                actor=actor,
                action="supplier.credit.refund",
                entity_type="supplier_credit_operation",
                entity_uid=operation.uid,
                before={"available_credit": str(available_before)},
                after={
                    "operation_id": operation.id,
                    "operation_type": "refund",
                    "amount": str(amount),
                    "cash_movement_id": movement.id,
                    "shift_id": shift.id,
                    "available_after": str(available_before - amount),
                },
                reason=notes.strip() or reference.strip() or "استرداد رصيد دائن",
            )
            return operation.id

    # ---------------------------------------------------------- statements
    def _statement(
        self,
        supplier_id: int,
        *,
        date_from: str | None = None,
        date_to: str | None = None,
        entry_type: str | None = None,
    ) -> SupplierStatement:
        try:
            start = parse_date_text(date_from) if date_from else None
            end = parse_date_text(date_to) if date_to else None
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc
        if start and end and start > end:
            raise ValidationError("بداية الفترة بعد نهايتها")
        with self._db.read() as session:
            supplier = session.get(Supplier, supplier_id)
            if supplier is None:
                raise NotFoundError("المورد غير موجود")
            opening = Money.zero()
            if start is not None:
                opening_query = select(
                    func.coalesce(func.sum(SupplierLedger.debit - SupplierLedger.credit), 0)
                ).where(
                    SupplierLedger.supplier_id == supplier_id,
                    SupplierLedger.business_date < start.isoformat(),
                )
                opening = money_from_sum(session.scalar(opening_query) or 0)
            query = select(SupplierLedger).where(SupplierLedger.supplier_id == supplier_id)
            if start is not None:
                query = query.where(SupplierLedger.business_date >= start.isoformat())
            if end is not None:
                query = query.where(SupplierLedger.business_date <= end.isoformat())
            if entry_type and entry_type != "all":
                query = query.where(SupplierLedger.entry_type == entry_type)
            entries = session.scalars(
                query.order_by(SupplierLedger.business_date, SupplierLedger.ts, SupplierLedger.id)
            ).all()
            running = opening
            total_debit = Money.zero()
            total_credit = Money.zero()
            rows: list[LedgerRow] = []
            for entry in entries:
                running = running + entry.debit - entry.credit
                total_debit = total_debit + entry.debit
                total_credit = total_credit + entry.credit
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
            return SupplierStatement(
                supplier_id=supplier.id,
                supplier_name=supplier.name,
                opening_balance=opening,
                closing_balance=running,
                total_debit=total_debit,
                total_credit=total_credit,
                rows=tuple(rows),
            )

    def statement(
        self,
        actor: Actor,
        supplier_id: int,
        *,
        date_from: str | None = None,
        date_to: str | None = None,
        entry_type: str | None = None,
    ) -> SupplierStatement:
        _require_purchase_read(actor)
        return self._statement(
            supplier_id, date_from=date_from, date_to=date_to, entry_type=entry_type
        )

    def statement_for_export(
        self,
        actor: Actor,
        supplier_id: int,
        *,
        date_from: str | None = None,
        date_to: str | None = None,
        entry_type: str | None = None,
    ) -> SupplierStatement:
        require(actor, SUPPLIER_STATEMENT_EXPORT)
        _require_purchase_read(actor)
        return self._statement(
            supplier_id, date_from=date_from, date_to=date_to, entry_type=entry_type
        )

    def supplier_statement(
        self, supplier_id: int, *, actor: Actor | None = None
    ) -> list[LedgerRow]:
        _require_purchase_read(actor)
        return list(self._statement(supplier_id).rows)

    # ------------------------------------------------------- account & aging
    def supplier_account(self, supplier_id: int, *, actor: Actor) -> SupplierAccount:
        _require_purchase_read(actor)
        with self._db.read() as session:
            supplier = session.get(Supplier, supplier_id)
            if supplier is None:
                raise NotFoundError("المورد غير موجود")
            purchases = money_from_sum(
                session.scalar(
                    select(func.coalesce(func.sum(PurchaseInvoice.total), 0)).where(
                        PurchaseInvoice.supplier_id == supplier_id,
                        PurchaseInvoice.status == "posted",
                    )
                )
                or 0
            )
            returns = money_from_sum(
                session.scalar(
                    select(func.coalesce(func.sum(PurchaseReturn.total), 0)).where(
                        PurchaseReturn.supplier_id == supplier_id,
                        PurchaseReturn.status == "posted",
                    )
                )
                or 0
            )
            paid = money_from_sum(
                session.scalar(
                    select(func.coalesce(func.sum(SupplierPayment.amount), 0)).where(
                        SupplierPayment.supplier_id == supplier_id,
                        SupplierPayment.status == "posted",
                    )
                )
                or 0
            )
            invoices = session.scalars(
                select(PurchaseInvoice).where(
                    PurchaseInvoice.supplier_id == supplier_id,
                    PurchaseInvoice.status == "posted",
                )
            ).all()
            returned_map = self._returned_totals(session, [invoice.id for invoice in invoices])
            open_count = 0
            overdue = Money.zero()
            today = self._clock.today()
            for invoice in invoices:
                due = self._invoice_due(invoice, returned_map.get(invoice.id, Money.zero()))
                if due <= Money.zero():
                    continue
                open_count += 1
                base = invoice.due_date or invoice.invoice_date
                try:
                    base_day = date.fromisoformat(base)
                except ValueError:
                    base_day = today
                if base_day < today:
                    overdue = overdue + due
            last_activity = (
                session.scalar(
                    select(func.max(SupplierLedger.business_date)).where(
                        SupplierLedger.supplier_id == supplier_id
                    )
                )
                or supplier.created_at[:10]
            )
            credit = -supplier.balance if supplier.balance < Money.zero() else Money.zero()
            available_credit = self._available_credit_in_session(session, supplier_id)
            return SupplierAccount(
                id=supplier.id,
                name=supplier.name,
                phone=supplier.phone,
                address=supplier.address,
                tax_id=supplier.tax_id or "",
                notes=supplier.notes,
                is_active=supplier.is_active,
                balance=supplier.balance,
                opening_balance=supplier.opening_balance,
                total_purchases=purchases,
                total_paid=paid,
                total_returns=returns,
                credit_balance=credit,
                open_invoices=open_count,
                overdue_total=overdue,
                last_activity=last_activity,
                lead_time_days=supplier.lead_time_days,
                available_credit=available_credit,
            )

    def list_open_invoices(self, supplier_id: int, *, actor: Actor) -> list[PurchaseRow]:
        _require_purchase_read(actor)
        with self._db.read() as session:
            supplier = session.get(Supplier, supplier_id)
            if supplier is None:
                raise NotFoundError("المورد غير موجود")
            invoices = session.scalars(
                select(PurchaseInvoice)
                .where(
                    PurchaseInvoice.supplier_id == supplier_id,
                    PurchaseInvoice.status == "posted",
                    PurchaseInvoice.paid_total < PurchaseInvoice.total,
                )
                .order_by(PurchaseInvoice.invoice_date, PurchaseInvoice.id)
            ).all()
            returned_map = self._returned_totals(session, [invoice.id for invoice in invoices])
            rows = [
                self._invoice_row(invoice, supplier, returned_map.get(invoice.id, Money.zero()))
                for invoice in invoices
            ]
            return [row for row in rows if row.due_total > Money.zero()]

    def list_supplier_payments(
        self,
        supplier_id: int,
        *,
        actor: Actor,
        date_from: str | None = None,
        date_to: str | None = None,
    ) -> list[SupplierPaymentRow]:
        _require_purchase_read(actor)
        with self._db.read() as session:
            supplier = session.get(Supplier, supplier_id)
            if supplier is None:
                raise NotFoundError("المورد غير موجود")
            query = (
                select(SupplierPayment, User)
                .join(User, User.id == SupplierPayment.user_id)
                .where(SupplierPayment.supplier_id == supplier_id)
            )
            if date_from:
                query = query.where(SupplierPayment.business_date >= date_from[:10])
            if date_to:
                query = query.where(SupplierPayment.business_date <= date_to[:10])
            rows = session.execute(
                query.order_by(SupplierPayment.business_date, SupplierPayment.id)
            ).all()
            allocated_rows = session.execute(
                select(
                    SupplierPaymentAllocation.payment_id,
                    func.coalesce(func.sum(SupplierPaymentAllocation.amount), 0),
                )
                .where(
                    SupplierPaymentAllocation.payment_id.in_(
                        [payment.id for payment, _ in rows] or [-1]
                    )
                )
                .group_by(SupplierPaymentAllocation.payment_id)
            ).all()
            allocated = {
                int(payment_id): money_from_sum(total) for payment_id, total in allocated_rows
            }
            return [
                SupplierPaymentRow(
                    id=payment.id,
                    business_date=payment.business_date,
                    ts=payment.ts,
                    amount=payment.amount,
                    allocated_total=allocated.get(payment.id, Money.zero()),
                    unallocated_total=payment.amount - allocated.get(payment.id, Money.zero()),
                    method=payment.method,
                    reference=payment.reference,
                    notes=payment.notes,
                    status=payment.status,
                    user_name=user.full_name or user.username,
                )
                for payment, user in rows
            ]

    def supplier_aging(self, actor: Actor, *, as_of: str | None = None) -> list[SupplierAgingRow]:
        _require_purchase_read(actor)
        try:
            target = parse_date_text(as_of) if as_of else self._clock.today()
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc
        with self._db.read() as session:
            suppliers = session.scalars(select(Supplier).order_by(Supplier.name)).all()
            invoices = session.scalars(
                select(PurchaseInvoice)
                .where(
                    PurchaseInvoice.status == "posted",
                    PurchaseInvoice.total > PurchaseInvoice.paid_total,
                )
                .order_by(PurchaseInvoice.invoice_date, PurchaseInvoice.id)
            ).all()
            returned_map = self._returned_totals(session, [invoice.id for invoice in invoices])
            buckets: dict[int, dict[str, Money]] = {
                supplier.id: {
                    "not_due": Money.zero(),
                    "d1_30": Money.zero(),
                    "d31_60": Money.zero(),
                    "d61_90": Money.zero(),
                    "over_90": Money.zero(),
                }
                for supplier in suppliers
            }
            counts: dict[int, int] = {supplier.id: 0 for supplier in suppliers}
            bases: dict[int, set[str]] = {supplier.id: set() for supplier in suppliers}
            for invoice in invoices:
                due = self._invoice_due(invoice, returned_map.get(invoice.id, Money.zero()))
                if due <= Money.zero() or invoice.supplier_id not in buckets:
                    continue
                base_text = invoice.due_date or invoice.invoice_date
                basis = "due_date" if invoice.due_date else "invoice_date"
                try:
                    base_day = date.fromisoformat(base_text)
                except ValueError:
                    base_day = target
                    basis = "invoice_date"
                days = (target - base_day).days
                row = buckets[invoice.supplier_id]
                bases[invoice.supplier_id].add(basis)
                counts[invoice.supplier_id] += 1
                if days <= 0:
                    row["not_due"] = row["not_due"] + due
                elif days <= 30:
                    row["d1_30"] = row["d1_30"] + due
                elif days <= 60:
                    row["d31_60"] = row["d31_60"] + due
                elif days <= 90:
                    row["d61_90"] = row["d61_90"] + due
                else:
                    row["over_90"] = row["over_90"] + due
            result: list[SupplierAgingRow] = []
            for supplier in suppliers:
                row = buckets[supplier.id]
                if supplier.balance.is_zero() and counts[supplier.id] == 0:
                    continue
                supplier_bases = bases[supplier.id]
                if not supplier_bases:
                    basis_text = "invoice_date"
                elif len(supplier_bases) == 1:
                    basis_text = next(iter(supplier_bases))
                else:
                    basis_text = "mixed"
                result.append(
                    SupplierAgingRow(
                        supplier_id=supplier.id,
                        supplier_name=supplier.name,
                        balance=supplier.balance,
                        not_due=row["not_due"],
                        days_1_30=row["d1_30"],
                        days_31_60=row["d31_60"],
                        days_61_90=row["d61_90"],
                        over_90=row["over_90"],
                        basis=basis_text,
                        invoice_count=counts[supplier.id],
                    )
                )
            result.sort(key=lambda item: (-item.over_90.amount, item.supplier_name))
            return result

    def supplier_balance_equals_ledger(self, supplier_id: int, *, actor: Actor) -> tuple[bool, str]:
        require(actor, PURCHASES_READ)
        with self._db.read() as session:
            supplier = session.get(Supplier, supplier_id)
            if supplier is None:
                return False, "المورد غير موجود"
            debit = session.scalar(
                select(func.coalesce(func.sum(SupplierLedger.debit), 0)).where(
                    SupplierLedger.supplier_id == supplier_id
                )
            )
            credit = session.scalar(
                select(func.coalesce(func.sum(SupplierLedger.credit), 0)).where(
                    SupplierLedger.supplier_id == supplier_id
                )
            )
            ledger_balance = money_from_sum(debit) - money_from_sum(credit)
            if ledger_balance != supplier.balance:
                return (
                    False,
                    f"رصيد المورد {supplier.balance} لا يساوي دفتر الحساب {ledger_balance}",
                )
            return True, "رصيد المورد مطابق لدفتر الحساب"
