"""Smart purchasing and replenishment planning.

The service is deliberately a read-only planning engine plus one explicit
"create draft" use case.  It never guesses a lead time, never forecasts sales
and never writes stock.  The suggested quantity starts from a deterministic
identity::

    suggested = registered_min_stock
                - (sellable stock + quantities already sitting in open drafts)

When — and only when — the last supplier has an explicitly entered lead time and
the recent average sale is known, the suggestion is raised to cover expected
demand during that lead time.  Average sales and days of cover are otherwise
shown as supporting evidence only.  A supplier lead time of 0 means "unknown"
and is never assumed.

Cost fields are ``None`` unless the actor holds ``REPORTS_COST``.  The service
still knows the stored cost internally because a draft needs a cost value, but
the planning read model never exposes it without the permission.
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import ROUND_CEILING, Decimal

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.orm import Session

from pharmadesk.application.dto import (
    PurchaseLineInput,
    ReplenishmentDraftLine,
    ReplenishmentDraftResult,
    ReplenishmentPlan,
    ReplenishmentSuggestion,
    SupplierChoice,
)
from pharmadesk.application.errors import NotFoundError, ValidationError
from pharmadesk.application.permissions import (
    PURCHASES_POST,
    PURCHASES_READ,
    REPORTS_COST,
    Actor,
    require,
)
from pharmadesk.application.purchasing_service import PurchasingService
from pharmadesk.application.search import contains as folded_contains
from pharmadesk.application.sql_utils import quantity_from_sum
from pharmadesk.application.stock_queries import sellable_condition
from pharmadesk.domain.clock import Clock, SystemClock
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.domain.text import search_tokens
from pharmadesk.infrastructure.persistence.models import (
    Batch,
    Category,
    Product,
    ProductUnit,
    PurchaseInvoice,
    PurchaseItem,
    Sale,
    SaleItem,
    SaleReturn,
    SaleReturnItem,
    Supplier,
    SupplierProductOffer,
)
from pharmadesk.infrastructure.persistence.session import Database, get_setting

_PRIORITIES = frozenset({"out", "low", "review"})
_PRIORITY_ORDER = {"out": 0, "low": 1, "review": 2}


def _qty_text(value: Quantity) -> str:
    text = f"{value.amount:.3f}".rstrip("0").rstrip(".")
    return text or "0"


def _last_purchase_rows(
    session: Session, product_ids: list[int]
) -> dict[int, tuple[int, str, str, Money]]:
    """Return the latest posted purchase line per product.

    The value is ``(supplier_id, supplier_name, invoice_date, unit_cost_base)``.
    Drafts are excluded because they have not been received or priced finally.
    """
    if not product_ids:
        return {}
    ranked = (
        select(
            PurchaseItem.product_id.label("product_id"),
            PurchaseItem.unit_cost_base.label("unit_cost_base"),
            PurchaseInvoice.invoice_date.label("invoice_date"),
            Supplier.id.label("supplier_id"),
            Supplier.name.label("supplier_name"),
            func.row_number()
            .over(
                partition_by=PurchaseItem.product_id,
                order_by=(
                    PurchaseInvoice.invoice_date.desc(),
                    PurchaseInvoice.id.desc(),
                    PurchaseItem.id.desc(),
                ),
            )
            .label("row_rank"),
        )
        .join(PurchaseInvoice, PurchaseInvoice.id == PurchaseItem.invoice_id)
        .join(Supplier, Supplier.id == PurchaseInvoice.supplier_id)
        .where(
            PurchaseInvoice.status == "posted",
            PurchaseItem.product_id.in_(product_ids),
        )
        .subquery()
    )
    rows = session.execute(select(ranked).where(ranked.c.row_rank == 1)).all()
    latest: dict[int, tuple[int, str, str, Money]] = {}
    for row in rows:
        latest[int(str(row.product_id))] = (
            int(str(row.supplier_id)),
            str(row.supplier_name),
            str(row.invoice_date),
            row.unit_cost_base,
        )
    return latest


def _offer_rank(offer: SupplierProductOffer) -> tuple[object, ...]:
    """Primary offer rank: highest discount, then lowest known cost.

    ``_best_offers_by_product`` pre-sorts by newest ``updated_at`` then
    supplier name so equal ranks keep that documented tie-break order.
    """
    cost = offer.lowest_unit_cost_base
    return (
        -int(offer.best_discount_bp or 0),
        0 if cost is not None else 1,
        cost.amount if cost is not None else Decimal(0),
    )


def _best_offers_by_product(
    session: Session, product_ids: list[int]
) -> dict[int, tuple[SupplierProductOffer, str, int]]:
    """Return best offer, supplier name and offer count per product."""
    if not product_ids:
        return {}
    rows = list(
        session.execute(
            select(SupplierProductOffer, Supplier.name)
            .join(Supplier, Supplier.id == SupplierProductOffer.supplier_id)
            .where(SupplierProductOffer.product_id.in_(product_ids))
        ).all()
    )
    grouped: dict[int, list[tuple[SupplierProductOffer, str]]] = {}
    for offer, supplier_name in rows:
        grouped.setdefault(int(offer.product_id), []).append((offer, str(supplier_name)))
    best: dict[int, tuple[SupplierProductOffer, str, int]] = {}
    for product_id, offers in grouped.items():
        ordered = sorted(offers, key=lambda pair: str(pair[1]))
        ordered.sort(key=lambda pair: pair[0].updated_at, reverse=True)
        ordered.sort(key=lambda pair: _offer_rank(pair[0]))
        offer, supplier_name = ordered[0]
        best[product_id] = (offer, supplier_name, len(ordered))
    return best


class ReplenishmentService:
    """Application-layer decision engine for purchase planning."""

    def __init__(
        self,
        db: Database,
        clock: Clock | None = None,
        *,
        purchasing: PurchasingService | None = None,
    ) -> None:
        self._db = db
        self._clock = clock or SystemClock()
        self._purchasing = purchasing or PurchasingService(db, self._clock)

    # ------------------------------------------------------------- read model
    def plan(
        self,
        actor: Actor,
        *,
        text: str = "",
        supplier_id: int | None = None,
        category_id: int | None = None,
        priority: str | None = None,
        limit: int = 300,
    ) -> ReplenishmentPlan:
        """Build the current replenishment plan without writing anything."""
        require(actor, PURCHASES_READ)
        if priority is not None and priority not in _PRIORITIES:
            raise ValidationError("أولوية تصفية غير معروفة")
        limit = max(1, min(limit, 1000))
        today = self._clock.today()
        today_iso = today.isoformat()
        show_cost = actor.can(REPORTS_COST)

        with self._db.read() as session:
            warning_days = max(0, int(str(get_setting(session, "expiry.warning_days", 90))))
            lookback_days = max(
                1, int(str(get_setting(session, "dashboard.sales_lookback_days", 30)))
            )
            start = (today - timedelta(days=lookback_days - 1)).isoformat()
            history_start_raw = session.scalar(
                select(func.min(Sale.business_date)).where(Sale.status == "posted")
            )
            history_start = str(history_start_raw) if history_start_raw is not None else None
            history_complete = history_start is not None and history_start <= start

            batch_rows = self._batch_aggregates(session, today_iso)
            products = self._candidate_products(session, text=text, category_id=category_id)
            candidates = self._candidate_products_with_shortfall(products, batch_rows)

            product_ids = [int(product.id) for product, _category in candidates]
            units = self._purchase_units(session, product_ids)
            open_drafts = self._open_draft_quantities(session, product_ids)
            sold, returned = self._sales_history(
                session, product_ids, start=start, today_iso=today_iso
            )
            last_purchases = _last_purchase_rows(session, product_ids)
            best_offers = _best_offers_by_product(session, product_ids)
            lead_times = self._supplier_lead_times(
                session, [row[0] for row in last_purchases.values()]
            )

            rows: list[ReplenishmentSuggestion] = []
            for product, category_name in candidates:
                product_id = int(product.id)
                batch_data = batch_rows.get(product_id)
                sellable = batch_data[0] if batch_data else Quantity.zero()
                expired = batch_data[1] if batch_data else Quantity.zero()
                quarantined = batch_data[2] if batch_data else Quantity.zero()
                nearest_expiry = batch_data[3] if batch_data else None
                open_qty, open_docs = open_drafts.get(product_id, (Quantity.zero(), ()))
                min_stock = product.min_stock_base
                open_covered = sellable + open_qty
                shortfall = min_stock - open_covered
                if shortfall.amount < 0:
                    shortfall = Quantity.zero()

                if min_stock <= Quantity.zero():
                    priority_code = "review"
                elif sellable <= Quantity.zero():
                    priority_code = "out"
                else:
                    priority_code = "low"

                unit = units.get(product_id)
                if unit is not None:
                    factor = unit.factor_to_base
                    purchase_unit_id = int(unit.id)
                    purchase_unit_name = unit.name_ar
                else:
                    factor = Quantity("1")
                    purchase_unit_id = 0
                    purchase_unit_name = ""

                net_sold: Quantity | None
                average: Quantity | None
                days_cover: float | None
                if history_start is None:
                    net_sold = None
                    average = None
                    days_cover = None
                else:
                    gross_sold = sold.get(product_id, Quantity.zero())
                    returned_qty = returned.get(product_id, Quantity.zero())
                    net_sold = gross_sold - returned_qty
                    if net_sold.amount < 0:
                        net_sold = Quantity.zero()
                    average = Quantity.rounded(net_sold.amount / Decimal(lookback_days), places=3)
                    days_cover = (
                        round(float(sellable.amount / average.amount), 2)
                        if average > Quantity.zero()
                        else None
                    )

                last = last_purchases.get(product_id)
                last_supplier_id = last[0] if last else None
                last_supplier_name = last[1] if last else ""
                last_purchase_date = last[2] if last else None
                if last is not None:
                    cost_base: Money | None = last[3]
                    cost_source = "last_purchase"
                elif product.cost_wac > Money.zero():
                    cost_base = product.cost_wac
                    cost_source = "wac"
                else:
                    cost_base = None
                    cost_source = "none"

                lead_time_days = (
                    lead_times.get(last_supplier_id, 0) if last_supplier_id is not None else 0
                )
                demand_target: Quantity | None = None
                recommended_base = shortfall
                if lead_time_days > 0 and average is not None and average > Quantity.zero():
                    demand_target = Quantity.rounded(
                        average.amount * Decimal(lead_time_days), places=3
                    )
                    required_for_lead_time = demand_target - open_covered
                    if required_for_lead_time > recommended_base:
                        recommended_base = required_for_lead_time

                suggested_units = Quantity.zero()
                if (
                    purchase_unit_id
                    and recommended_base > Quantity.zero()
                    and factor > Quantity.zero()
                ):
                    raw_units = (recommended_base.amount / factor.amount).to_integral_value(
                        rounding=ROUND_CEILING
                    )
                    suggested_units = Quantity(raw_units)

                estimated_cost: Money | None = None
                visible_unit_cost: Money | None = None
                if show_cost:
                    visible_unit_cost = cost_base
                    if cost_base is not None and suggested_units > Quantity.zero():
                        order_qty_base = suggested_units.amount * factor.amount
                        estimated_cost = Money.rounded(order_qty_base * cost_base.amount, places=2)
                else:
                    cost_source = ""

                days_to_expiry: int | None = None
                expiry_soon = False
                if nearest_expiry:
                    days_to_expiry = (date.fromisoformat(nearest_expiry) - today).days
                    expiry_soon = days_to_expiry <= warning_days

                if min_stock > Quantity.zero() and recommended_base <= Quantity.zero():
                    # The registered level is fully covered by stock plus open
                    # drafts, so there is nothing to order and no row to show.
                    continue
                if supplier_id is not None and last_supplier_id != supplier_id:
                    continue
                if priority is not None and priority_code != priority:
                    continue

                best_offer = best_offers.get(product_id)
                best_offer_cost: Money | None = None
                if best_offer is not None and show_cost:
                    best_offer_cost = best_offer[0].lowest_unit_cost_base
                rows.append(
                    ReplenishmentSuggestion(
                        product_id=product_id,
                        name=product.name_ar,
                        scientific_name=product.scientific_name,
                        category_id=product.category_id,
                        category_name=category_name,
                        base_unit_name=product.base_unit_name,
                        min_stock_base=min_stock,
                        sellable_base=sellable,
                        expired_base=expired,
                        quarantined_base=quarantined,
                        open_draft_base=open_qty,
                        shortfall_base=shortfall,
                        suggested_qty_base=recommended_base,
                        purchase_unit_id=purchase_unit_id,
                        purchase_unit_name=purchase_unit_name,
                        factor_to_base=factor,
                        suggested_qty_units=suggested_units,
                        net_sold_base=net_sold,
                        avg_daily_sales=average,
                        days_cover=days_cover,
                        last_supplier_id=last_supplier_id,
                        last_supplier_name=last_supplier_name,
                        last_purchase_date=last_purchase_date,
                        unit_cost_base=visible_unit_cost,
                        estimated_cost=estimated_cost,
                        cost_source=cost_source,
                        nearest_expiry=nearest_expiry,
                        days_to_expiry=days_to_expiry,
                        expiry_soon=expiry_soon,
                        history_complete=history_complete,
                        priority=priority_code,
                        reason=self._reason(
                            priority_code,
                            min_stock=min_stock,
                            sellable=sellable,
                            open_qty=open_qty,
                            shortfall=shortfall,
                            recommended=recommended_base,
                            lead_time_days=lead_time_days,
                            demand_target=demand_target,
                            has_unit=bool(purchase_unit_id),
                            nearest_expiry=nearest_expiry,
                            days_to_expiry=days_to_expiry,
                            expiry_soon=expiry_soon,
                        ),
                        open_draft_docs=open_docs,
                        lead_time_days=lead_time_days,
                        reorder_target_base=demand_target,
                        best_offer_supplier_id=(
                            best_offer[0].supplier_id if best_offer is not None else None
                        ),
                        best_offer_supplier_name=(
                            best_offer[1] if best_offer is not None else ""
                        ),
                        best_offer_discount_bp=(
                            best_offer[0].best_discount_bp if best_offer is not None else None
                        ),
                        best_offer_unit_cost_base=best_offer_cost,
                        best_offer_last_date=(
                            best_offer[0].last_purchase_date if best_offer is not None else ""
                        ),
                        best_offer_source=(
                            best_offer[0].source if best_offer is not None else ""
                        ),
                        offer_count=best_offer[2] if best_offer is not None else 0,
                    )
                )

            rows.sort(
                key=lambda row: (
                    _PRIORITY_ORDER[row.priority],
                    row.days_cover is None,
                    row.days_cover if row.days_cover is not None else 0.0,
                    row.name,
                )
            )
            total_count = len(rows)
            notes = self._notes(
                lookback_days=lookback_days,
                start=start,
                today_iso=today_iso,
                history_start=history_start,
                history_complete=history_complete,
                warning_days=warning_days,
                supplier_filter=supplier_id is not None,
                has_rows=total_count > 0,
            )
            return ReplenishmentPlan(
                today=today_iso,
                lookback_days=lookback_days,
                history_start=history_start,
                history_complete=history_complete,
                warning_days=warning_days,
                rows=tuple(rows[:limit]),
                total_count=total_count,
                notes=notes,
            )

    @staticmethod
    def _batch_aggregates(
        session: Session, today_iso: str
    ) -> dict[int, tuple[Quantity, Quantity, Quantity, str | None]]:
        """One grouped pass over batches: sellable, expired, quarantined, expiry."""
        sellable_expr = func.coalesce(
            func.sum(
                case(
                    (sellable_condition(today_iso), Batch.qty_on_hand_base),
                    else_=0,
                )
            ),
            0,
        )
        expired_expr = func.coalesce(
            func.sum(
                case(
                    (
                        and_(
                            Batch.status == "active",
                            Batch.qty_on_hand_base > Quantity.zero(),
                            Batch.expiry_date.is_not(None),
                            Batch.expiry_date < today_iso,
                        ),
                        Batch.qty_on_hand_base,
                    ),
                    else_=0,
                )
            ),
            0,
        )
        quarantined_expr = func.coalesce(
            func.sum(
                case(
                    (
                        and_(
                            Batch.status.in_({"quarantined", "recalled"}),
                            Batch.qty_on_hand_base > Quantity.zero(),
                        ),
                        Batch.qty_on_hand_base,
                    ),
                    else_=0,
                )
            ),
            0,
        )
        nearest_expr = func.min(
            case(
                (sellable_condition(today_iso), Batch.expiry_date),
                else_=None,
            )
        )
        rows = session.execute(
            select(
                Batch.product_id,
                sellable_expr,
                expired_expr,
                quarantined_expr,
                nearest_expr,
            ).group_by(Batch.product_id)
        ).all()
        result: dict[int, tuple[Quantity, Quantity, Quantity, str | None]] = {}
        for product_id, sellable, expired, quarantined, nearest in rows:
            result[int(str(product_id))] = (
                quantity_from_sum(sellable),
                quantity_from_sum(expired),
                quantity_from_sum(quarantined),
                str(nearest) if nearest else None,
            )
        return result

    @staticmethod
    def _candidate_products(
        session: Session, *, text: str, category_id: int | None
    ) -> list[tuple[Product, str]]:
        query = (
            select(Product, Category.name_ar)
            .outerjoin(Category, Category.id == Product.category_id)
            .where(Product.is_active.is_(True))
        )
        if text.strip():
            token_conditions = [
                or_(
                    folded_contains(Product.search_name_ar, token),
                    folded_contains(Product.search_name_en, token),
                    folded_contains(Product.search_scientific, token),
                    folded_contains(Product.search_code, token),
                )
                for token in search_tokens(text)
            ]
            if token_conditions:
                query = query.where(and_(*token_conditions))
        if category_id is not None:
            query = query.where(Product.category_id == category_id)
        return [
            (product, str(category_name) if category_name else "")
            for product, category_name in session.execute(query.order_by(Product.name_ar)).all()
        ]

    @staticmethod
    def _candidate_products_with_shortfall(
        products: list[tuple[Product, str]],
        batch_rows: dict[int, tuple[Quantity, Quantity, Quantity, str | None]],
    ) -> list[tuple[Product, str]]:
        """Filter to low/out/review before running the richer queries."""
        candidates: list[tuple[Product, str]] = []
        for product, category_name in products:
            batch_data = batch_rows.get(int(product.id))
            sellable = batch_data[0] if batch_data else Quantity.zero()
            min_stock = product.min_stock_base
            if min_stock > Quantity.zero():
                if sellable < min_stock:
                    candidates.append((product, category_name))
            elif sellable <= Quantity.zero():
                candidates.append((product, category_name))
        return candidates

    @staticmethod
    def _supplier_lead_times(session: Session, supplier_ids: list[int]) -> dict[int, int]:
        """Return explicitly entered supplier lead times; missing means unknown (0)."""
        unique_ids = sorted({supplier_id for supplier_id in supplier_ids if supplier_id})
        if not unique_ids:
            return {}
        rows = session.execute(
            select(Supplier.id, Supplier.lead_time_days).where(Supplier.id.in_(unique_ids))
        ).all()
        return {int(str(supplier_id)): max(0, int(days or 0)) for supplier_id, days in rows}

    @staticmethod
    def _purchase_units(session: Session, product_ids: list[int]) -> dict[int, ProductUnit]:
        if not product_ids:
            return {}
        units = session.scalars(
            select(ProductUnit)
            .where(ProductUnit.product_id.in_(product_ids))
            .order_by(ProductUnit.id)
        ).all()
        chosen: dict[int, ProductUnit] = {}
        for unit in units:
            current = chosen.get(int(unit.product_id))
            if (
                current is None
                or (unit.is_default_purchase and not current.is_default_purchase)
                or (
                    not current.is_default_purchase
                    and not current.is_default_sale
                    and unit.is_default_sale
                )
            ):
                chosen[int(unit.product_id)] = unit
        return chosen

    @staticmethod
    def _open_draft_quantities(
        session: Session, product_ids: list[int]
    ) -> dict[int, tuple[Quantity, tuple[str, ...]]]:
        """Quantities already ordered but not received, per product and draft."""
        if not product_ids:
            return {}
        rows = session.execute(
            select(
                PurchaseItem.product_id,
                PurchaseInvoice.doc_no,
                func.coalesce(func.sum(PurchaseItem.qty_base), 0),
            )
            .join(PurchaseInvoice, PurchaseInvoice.id == PurchaseItem.invoice_id)
            .where(
                PurchaseInvoice.status == "draft",
                PurchaseItem.product_id.in_(product_ids),
            )
            .group_by(PurchaseItem.product_id, PurchaseInvoice.doc_no)
        ).all()
        quantities: dict[int, Quantity] = {}
        docs: dict[int, set[str]] = {}
        for product_id, doc_no, qty in rows:
            key = int(str(product_id))
            quantities[key] = quantities.get(key, Quantity.zero()) + quantity_from_sum(qty)
            docs.setdefault(key, set()).add(str(doc_no))
        return {
            product_id: (quantity, tuple(sorted(docs.get(product_id, set()))))
            for product_id, quantity in quantities.items()
        }

    @staticmethod
    def _sales_history(
        session: Session, product_ids: list[int], *, start: str, today_iso: str
    ) -> tuple[dict[int, Quantity], dict[int, Quantity]]:
        if not product_ids:
            return {}, {}
        sold_rows = session.execute(
            select(
                SaleItem.product_id,
                func.coalesce(func.sum(SaleItem.qty_base), 0),
            )
            .join(Sale, Sale.id == SaleItem.sale_id)
            .where(
                Sale.status == "posted",
                Sale.business_date >= start,
                Sale.business_date <= today_iso,
                SaleItem.product_id.in_(product_ids),
            )
            .group_by(SaleItem.product_id)
        ).all()
        returned_rows = session.execute(
            select(
                SaleReturnItem.product_id,
                func.coalesce(func.sum(SaleReturnItem.qty_base), 0),
            )
            .join(SaleReturn, SaleReturn.id == SaleReturnItem.return_id)
            .where(
                SaleReturn.status == "posted",
                SaleReturn.business_date >= start,
                SaleReturn.business_date <= today_iso,
                SaleReturnItem.product_id.in_(product_ids),
            )
            .group_by(SaleReturnItem.product_id)
        ).all()
        sold = {int(str(product_id)): quantity_from_sum(total) for product_id, total in sold_rows}
        returned = {
            int(str(product_id)): quantity_from_sum(total) for product_id, total in returned_rows
        }
        return sold, returned

    @staticmethod
    def _reason(
        priority: str,
        *,
        min_stock: Quantity,
        sellable: Quantity,
        open_qty: Quantity,
        shortfall: Quantity,
        recommended: Quantity,
        lead_time_days: int,
        demand_target: Quantity | None,
        has_unit: bool,
        nearest_expiry: str | None,
        days_to_expiry: int | None,
        expiry_soon: bool,
    ) -> str:
        if priority == "review":
            text = (
                "لا يوجد حد إعادة طلب مسجل (0)؛ لا يمكن اقتراح كمية موثوقة. "
                "راجع حركة الصنف وحدد حدًا مسجلًا قبل الاعتماد على التخطيط."
            )
        elif priority == "out":
            text = (
                "نفد المخزون القابل للبيع. "
                f"الاحتياج = الحد {_qty_text(min_stock)} - "
                f"(المتاح 0 + المفتوح {_qty_text(open_qty)}) = {_qty_text(shortfall)}."
            )
        else:
            text = (
                f"المتاح القابل للبيع {_qty_text(sellable)} أقل من الحد "
                f"{_qty_text(min_stock)}. الاحتياج = {_qty_text(min_stock)} - "
                f"({_qty_text(sellable)} + {_qty_text(open_qty)}) = "
                f"{_qty_text(shortfall)}."
            )
        if lead_time_days > 0 and demand_target is not None and recommended > shortfall:
            text += (
                f" مدة التوريد المسجلة {lead_time_days} يومًا، والطلب المتوقع خلالها "
                f"{_qty_text(demand_target)}، لذا رُفع الاقتراح إلى "
                f"{_qty_text(recommended)}."
            )
        if expiry_soon and nearest_expiry and days_to_expiry is not None:
            text += f" أقرب تشغيلة قابلة للبيع تنتهي خلال {days_to_expiry} يومًا."
        if not has_unit:
            text += " لا توجد وحدة شراء معرفة لهذا الصنف؛ أضف وحدة قبل إنشاء المسودة."
        return text

    @staticmethod
    def _notes(
        *,
        lookback_days: int,
        start: str,
        today_iso: str,
        history_start: str | None,
        history_complete: bool,
        warning_days: int,
        supplier_filter: bool,
        has_rows: bool,
    ) -> tuple[str, ...]:
        notes = [
            (
                "الكمية المقترحة = حد إعادة الطلب المسجل - "
                "(المخزون القابل للبيع + كميات مسودات الشراء المفتوحة). "
                "إذا كانت مدة التوريد مسجلة للمورد الأخير ومتوسط البيع معروفًا، "
                "يُرفع الاقتراح لتغطية الطلب المتوقع خلال مدة التوريد."
            ),
            (
                "مدة التوريد تُقرأ من بيانات المورد (0 = غير مسجلة)؛ "
                "لا يفترض النظام أي مدة من تلقاء نفسه."
            ),
            (f"فترة المبيعات: آخر {lookback_days} يومًا (من {start} إلى {today_iso})."),
        ]
        if history_start is None:
            notes.append(
                "لا يوجد سجل مبيعات مرحّل؛ متوسط الاستهلاك غير متاح ولا يدخل في الكمية المقترحة."
            )
        elif not history_complete:
            notes.append(
                f"سجل المبيعات يبدأ من {history_start}، أي أقصر من فترة الحساب؛ "
                "المتوسط المعروض تقديري لسجل جزئي."
            )
        else:
            notes.append("سجل المبيعات يغطي فترة الحساب بالكامل.")
        notes.append(f"تحذير الصلاحية {warning_days} يومًا؛ المنتهي والمحجور لا يُحتسب كمتاح للبيع.")
        if supplier_filter:
            notes.append("تصفية المورد تعتمد على آخر مورد شراء مرحّل للصنف.")
        if not has_rows:
            notes.append("لا توجد أصناف تحتاج إعادة شراء وفق الحدود المسجلة.")
        return tuple(notes)

    # -------------------------------------------------------------- suppliers
    def supplier_options(self, actor: Actor) -> list[SupplierChoice]:
        """Supplier names for the planner selector, without ledger balances."""
        require(actor, PURCHASES_READ)
        with self._db.read() as session:
            rows = session.execute(
                select(Supplier.id, Supplier.name)
                .where(Supplier.is_active.is_(True))
                .order_by(Supplier.name)
            ).all()
            return [
                SupplierChoice(id=int(str(supplier_id)), name=str(name))
                for supplier_id, name in rows
            ]

    # ------------------------------------------------------------ create draft
    def create_draft(
        self,
        actor: Actor,
        *,
        supplier_id: int,
        lines: list[ReplenishmentDraftLine],
        notes: str = "",
    ) -> ReplenishmentDraftResult:
        """Create a non-posted purchase draft from selected planning lines.

        The draft uses the current clock day, stores an empty batch number and
        never touches stock, batches or the supplier ledger.  Posting is blocked
        until the user reviews the draft and supplies batch numbers.
        """
        require(actor, PURCHASES_POST)
        if not lines:
            raise ValidationError("اختر صنفًا واحدًا على الأقل لإنشاء مسودة الشراء")
        seen: set[int] = set()
        for line in lines:
            if line.qty_units <= Quantity.zero():
                raise ValidationError("كمية كل بند في المسودة يجب أن تكون أكبر من صفر")
            if line.product_id in seen:
                raise ValidationError("لا يمكن تكرار الصنف نفسه في مسودة تخطيط واحدة")
            seen.add(line.product_id)

        product_ids = [line.product_id for line in lines]
        with self._db.read() as session:
            last_purchases = _last_purchase_rows(session, product_ids)
            supplier_offers = (
                {
                    int(offer.product_id): offer
                    for offer in session.scalars(
                        select(SupplierProductOffer).where(
                            SupplierProductOffer.supplier_id == supplier_id,
                            SupplierProductOffer.product_id.in_(product_ids),
                        )
                    ).all()
                }
                if product_ids
                else {}
            )
            items: list[PurchaseLineInput] = []
            missing_cost: list[str] = []
            for line in lines:
                product = session.get(Product, line.product_id)
                unit = session.get(ProductUnit, line.unit_id)
                if product is None or unit is None or unit.product_id != product.id:
                    raise NotFoundError("أحد الأصناف أو الوحدات المختارة غير موجود")
                offer = supplier_offers.get(line.product_id)
                unit_cost_base: Money | None = None
                if offer is not None and offer.lowest_unit_cost_base is not None:
                    unit_cost_base = offer.lowest_unit_cost_base
                else:
                    last = last_purchases.get(line.product_id)
                    if last is not None:
                        unit_cost_base = last[3]
                    elif product.cost_wac > Money.zero():
                        unit_cost_base = product.cost_wac
                if unit_cost_base is None:
                    missing_cost.append(product.name_ar)
                    continue
                unit_cost = Money.rounded(
                    unit_cost_base.amount * unit.factor_to_base.amount, places=4
                )
                items.append(
                    PurchaseLineInput(
                        product_id=line.product_id,
                        unit_id=line.unit_id,
                        qty_units=line.qty_units,
                        unit_cost=unit_cost,
                        batch_no="",
                        expiry_date=None,
                    )
                )
            if missing_cost:
                names = "، ".join(missing_cost)
                raise ValidationError(
                    "لا يوجد سعر شراء سابق ولا تكلفة مسجلة لهذه الأصناف: "
                    f"{names}. أدخل سعر الشراء من شاشة المشتريات أولًا."
                )

        invoice_id = self._purchasing.create_purchase(
            actor,
            supplier_id=supplier_id,
            invoice_date=self._clock.today().isoformat(),
            items=items,
            supplier_invoice_no="",
            notes=notes.strip() or "مسودة تخطيط مشتريات",
            auto_post=False,
            planning_draft=True,
        )
        with self._db.read() as session:
            invoice = session.get(PurchaseInvoice, invoice_id)
            doc_no = invoice.doc_no if invoice is not None else ""
        return ReplenishmentDraftResult(invoice_id=invoice_id, doc_no=doc_no)

    def create_drafts_by_best_supplier(
        self,
        actor: Actor,
        *,
        lines: list[ReplenishmentDraftLine],
        notes: str = "",
    ) -> list[ReplenishmentDraftResult]:
        """Split the selected planning lines into one draft per best supplier.

        Each product is assigned to the supplier with the highest recorded
        discount (ties: lowest cost, then most recent update, then name).  If
        any selected product has no recorded supplier offer, no draft is
        created and the error lists the products that need an offer first.
        """
        require(actor, PURCHASES_POST)
        if not lines:
            raise ValidationError("اختر صنفًا واحدًا على الأقل لإنشاء مسودة الشراء")
        product_ids = [line.product_id for line in lines]
        with self._db.read() as session:
            best_offers = _best_offers_by_product(session, product_ids)
            product_names = {
                int(product_id): str(name)
                for product_id, name in session.execute(
                    select(Product.id, Product.name_ar).where(
                        Product.id.in_(product_ids)
                    )
                ).all()
            }
        missing = [
            product_names.get(line.product_id, str(line.product_id))
            for line in lines
            if line.product_id not in best_offers
        ]
        if missing:
            names = "، ".join(missing)
            raise ValidationError(
                "لا يوجد عرض سعر مورد مسجل لهذه الأصناف: "
                f"{names}. احفظ عرض سعر مورد أولًا أو أنشئ المسودة يدويًا."
            )
        grouped: dict[int, list[ReplenishmentDraftLine]] = {}
        for line in lines:
            offer, _supplier_name, _count = best_offers[line.product_id]
            grouped.setdefault(int(offer.supplier_id), []).append(line)
        results: list[ReplenishmentDraftResult] = []
        for supplier_id in sorted(grouped):
            results.append(
                self.create_draft(
                    actor,
                    supplier_id=supplier_id,
                    lines=grouped[supplier_id],
                    notes=notes.strip() or "مسودة تخطيط مجمعة حسب أفضل مورد",
                )
            )
        return results


__all__ = ["ReplenishmentService"]
