"""Operational and financial reports, always derived from the ledger."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from typing import cast

from sqlalchemy import and_, func, select

from pharmadesk.application.daily_report import (
    DailyClosedShift,
    DailyReport,
    format_daily_report,
    send_telegram_message,
)
from pharmadesk.application.dto import (
    DashboardData,
    ExpiryReportRow,
    FinancialSummary,
    ProductSalesRow,
    SalesReportRow,
    StockReportRow,
)
from pharmadesk.application.errors import ValidationError
from pharmadesk.application.permissions import REPORTS_COST, REPORTS_VIEW, Actor, require
from pharmadesk.application.sql_utils import money_from_sum, quantity_from_sum
from pharmadesk.application.stock_queries import sellable_by_product, sellable_condition
from pharmadesk.domain.clock import Clock, SystemClock, local_now
from pharmadesk.domain.money import Money
from pharmadesk.domain.pricing import allocate_proportionally
from pharmadesk.domain.quantity import Quantity
from pharmadesk.infrastructure.persistence.models import (
    Batch,
    CashMovement,
    Customer,
    CustomerLedger,
    CustomerPayment,
    Expense,
    Payment,
    Product,
    Sale,
    SaleItem,
    SaleItemBatch,
    SaleReturn,
    SaleReturnItem,
    Shift,
    Supplier,
    User,
)
from pharmadesk.infrastructure.persistence.session import (
    Database,
    get_setting,
)


@dataclass(slots=True)
class _ProductTotals:
    name: str
    qty: Quantity = field(default_factory=Quantity.zero)
    returned_qty: Quantity = field(default_factory=Quantity.zero)
    revenue: Money = field(default_factory=Money.zero)
    returns: Money = field(default_factory=Money.zero)
    cost: Money = field(default_factory=Money.zero)
    returns_cost: Money = field(default_factory=Money.zero)


class ReportService:
    def __init__(self, db: Database, clock: Clock | None = None) -> None:
        self._db = db
        self._clock = clock or SystemClock()

    def dashboard(self, actor: Actor) -> DashboardData:
        require(actor, REPORTS_VIEW)
        today = self._clock.today().isoformat()
        with self._db.read() as session:
            sales_total = session.scalar(
                select(func.coalesce(func.sum(Sale.total), 0)).where(
                    Sale.business_date == today, Sale.status == "posted"
                )
            )
            sales_count = int(
                session.scalar(
                    select(func.count())
                    .select_from(Sale)
                    .where(Sale.business_date == today, Sale.status == "posted")
                )
                or 0
            )
            paid_total = session.scalar(
                select(func.coalesce(func.sum(Sale.paid_total), 0)).where(
                    Sale.business_date == today, Sale.status == "posted"
                )
            )
            credit_total = session.scalar(
                select(
                    func.coalesce(func.sum(CustomerLedger.debit - CustomerLedger.credit), 0)
                ).where(
                    CustomerLedger.business_date == today,
                    CustomerLedger.entry_type == "sale",
                )
            )
            expenses_total = session.scalar(
                select(func.coalesce(func.sum(Expense.amount), 0))
                .join(Shift, Shift.id == Expense.shift_id)
                .where(Shift.business_date == today)
            )
            customer_debt = session.scalar(
                select(func.coalesce(func.sum(Customer.balance), 0)).where(
                    Customer.balance > Money.zero()
                )
            )
            supplier_debt = session.scalar(
                select(func.coalesce(func.sum(Supplier.balance), 0)).where(
                    Supplier.balance > Money.zero()
                )
            )
            sellable = (
                select(
                    Batch.product_id.label("product_id"),
                    func.coalesce(func.sum(Batch.qty_on_hand_base), 0).label("sellable"),
                )
                .where(sellable_condition(today))
                .group_by(Batch.product_id)
                .subquery()
            )
            low_stock = session.scalar(
                select(func.count())
                .select_from(Product)
                .outerjoin(sellable, sellable.c.product_id == Product.id)
                .where(
                    Product.is_active.is_(True),
                    Product.min_stock_base > Quantity.zero(),
                    func.coalesce(sellable.c.sellable, 0) <= Product.min_stock_base,
                )
            )
            warning_days = int(str(get_setting(session, "expiry.warning_days", 90)))
            horizon = (date.fromisoformat(today) + timedelta(days=warning_days)).isoformat()
            expiring = session.scalar(
                select(func.count())
                .select_from(Batch)
                .where(
                    Batch.status == "active",
                    Batch.qty_on_hand_base > Quantity.zero(),
                    Batch.expiry_date.is_not(None),
                    Batch.expiry_date >= today,
                    Batch.expiry_date <= horizon,
                )
            )
            expired = session.scalar(
                select(func.count())
                .select_from(Batch)
                .where(
                    Batch.status == "active",
                    Batch.qty_on_hand_base > Quantity.zero(),
                    Batch.expiry_date.is_not(None),
                    Batch.expiry_date < today,
                )
            )
            product_count = session.scalar(
                select(func.count()).select_from(Product).where(Product.is_active.is_(True))
            )
            shift_open = (
                session.scalar(select(Shift.id).where(Shift.status == "open").limit(1)) is not None
            )
            return DashboardData(
                business_date=today,
                sales_total=money_from_sum(sales_total),
                sales_count=sales_count,
                cash_total=money_from_sum(paid_total),
                credit_total=money_from_sum(credit_total),
                expenses_total=money_from_sum(expenses_total),
                customer_debt=money_from_sum(customer_debt),
                supplier_debt=money_from_sum(supplier_debt),
                low_stock_count=int(low_stock or 0),
                expiring_count=int(expiring or 0),
                expired_count=int(expired or 0),
                product_count=int(product_count or 0),
                shift_open=shift_open,
            )

    def daily_report(
        self, actor: Actor, *, business_date: str | None = None
    ) -> DailyReport:
        """Build the shareable daily management report for one business day."""
        require(actor, REPORTS_VIEW)
        day = business_date or self._clock.today().isoformat()
        try:
            date.fromisoformat(day)
        except ValueError as exc:
            raise ValidationError("تاريخ التقرير اليومي غير صالح") from exc
        today = self._clock.today()
        today_iso = today.isoformat()
        with self._db.read() as session:
            branch_name = str(get_setting(session, "daily_report.branch_name", "") or "").strip()
            if not branch_name:
                branch_name = (
                    str(get_setting(session, "pharmacy.name", "صيدلية") or "").strip()
                    or "صيدلية"
                )
            sales_row = session.execute(
                select(
                    func.count(Sale.id),
                    func.coalesce(func.sum(Sale.total), 0),
                ).where(Sale.status == "posted", Sale.business_date == day)
            ).one()
            sales_count = int(sales_row[0] or 0)
            sales_total = money_from_sum(sales_row[1])
            credit_sales = money_from_sum(
                session.scalar(
                    select(func.coalesce(func.sum(Sale.total), 0)).where(
                        Sale.status == "posted",
                        Sale.business_date == day,
                        Sale.type == "credit",
                    )
                )
            )
            cash_invoices_total = money_from_sum(
                session.scalar(
                    select(func.coalesce(func.sum(Sale.total), 0)).where(
                        Sale.status == "posted",
                        Sale.business_date == day,
                        Sale.type != "credit",
                    )
                )
            )
            cash_tenders = money_from_sum(
                session.scalar(
                    select(func.coalesce(func.sum(Payment.amount), 0))
                    .join(Sale, Sale.id == Payment.sale_id)
                    .where(
                        Sale.status == "posted",
                        Sale.business_date == day,
                        Sale.type != "credit",
                        Payment.direction == "in",
                        Payment.sale_return_id.is_(None),
                        Payment.method == "cash",
                    )
                )
            )
            cash_sales = cash_tenders
            visa_sales = cash_invoices_total - cash_tenders
            if visa_sales < Money.zero():
                # Legacy/corrupt rows must never make a non-cash figure negative.
                visa_sales = Money.zero()
            returns_total = money_from_sum(
                session.scalar(
                    select(func.coalesce(func.sum(SaleReturn.total), 0)).where(
                        SaleReturn.status == "posted",
                        SaleReturn.business_date == day,
                    )
                )
            )
            expenses_total = money_from_sum(
                session.scalar(
                    select(func.coalesce(func.sum(Expense.amount), 0))
                    .join(Shift, Shift.id == Expense.shift_id)
                    .where(Shift.business_date == day)
                )
            )
            shift_rows = session.execute(
                select(Shift, User)
                .join(User, User.id == Shift.user_id)
                .where(Shift.business_date == day, Shift.status == "closed")
                .order_by(Shift.id)
            ).all()
            closed_shifts = tuple(
                DailyClosedShift(
                    shift_id=shift.id,
                    user_name=user.full_name if user else "",
                    opening_float=shift.opening_float,
                    expected_cash=shift.expected_cash,
                    counted_cash=shift.counted_cash,
                    variance=shift.variance,
                )
                for shift, user in shift_rows
            )
            sellable = (
                select(
                    Batch.product_id.label("product_id"),
                    func.coalesce(func.sum(Batch.qty_on_hand_base), 0).label("sellable"),
                )
                .where(sellable_condition(today_iso))
                .group_by(Batch.product_id)
                .subquery()
            )
            low_stock = session.scalar(
                select(func.count())
                .select_from(Product)
                .outerjoin(sellable, sellable.c.product_id == Product.id)
                .where(
                    Product.is_active.is_(True),
                    Product.min_stock_base > Quantity.zero(),
                    func.coalesce(sellable.c.sellable, 0) <= Product.min_stock_base,
                )
            )
            warning_days = int(str(get_setting(session, "expiry.warning_days", 90)))
            horizon = (today + timedelta(days=warning_days)).isoformat()
            expiring = session.scalar(
                select(func.count())
                .select_from(Batch)
                .where(
                    Batch.status == "active",
                    Batch.qty_on_hand_base > Quantity.zero(),
                    Batch.expiry_date.is_not(None),
                    Batch.expiry_date >= today_iso,
                    Batch.expiry_date <= horizon,
                )
            )
        return DailyReport(
            branch_name=branch_name,
            business_date=day,
            generated_at=local_now(self._clock).strftime("%Y-%m-%d %H:%M"),
            sales_total=sales_total,
            sales_count=sales_count,
            cash_sales=cash_sales,
            visa_sales=visa_sales,
            credit_sales=credit_sales,
            returns_total=returns_total,
            expenses_total=expenses_total,
            closed_shifts=closed_shifts,
            low_stock_count=int(low_stock or 0),
            expiring_count=int(expiring or 0),
            expiry_warning_days=warning_days,
        )

    def send_daily_report_telegram(self, actor: Actor, report: DailyReport) -> None:
        """Send the formatted daily report through the configured Telegram bot."""
        require(actor, REPORTS_VIEW)
        with self._db.read() as session:
            token = str(get_setting(session, "daily_report.telegram_bot_token", "") or "").strip()
            chat_id = str(get_setting(session, "daily_report.telegram_chat_id", "") or "").strip()
        if not token or not chat_id:
            raise ValidationError(
                "أضف رمز بوت Telegram ومعرّف المحادثة من الإعدادات أولًا"
            )
        send_telegram_message(token, chat_id, format_daily_report(report))

    def sales_report(
        self, actor: Actor, *, date_from: str, date_to: str, include_cost: bool = True
    ) -> list[SalesReportRow]:
        """Daily sales with discounts and returns applied before any profit.

        ``profit`` here is **gross profit after returns**, never net profit:
        operating expenses and other income are not part of this report.
        """
        require(actor, REPORTS_VIEW)
        show_cost = include_cost and actor.can(REPORTS_COST)
        with self._db.read() as session:
            header_rows = session.execute(
                select(
                    Sale.business_date,
                    func.count(Sale.id),
                    func.sum(Sale.subtotal),
                    func.sum(Sale.line_discount_total),
                    func.sum(Sale.invoice_discount),
                    func.sum(Sale.tax_total),
                    func.sum(Sale.total),
                    func.sum(Sale.taxable_total),
                )
                .where(
                    Sale.status == "posted",
                    Sale.business_date >= date_from,
                    Sale.business_date <= date_to,
                )
                .group_by(Sale.business_date)
                .order_by(Sale.business_date)
            ).all()
            cost_rows = session.execute(
                select(
                    Sale.business_date,
                    func.count(SaleItem.id),
                    func.sum(SaleItem.cost_total),
                )
                .join(Sale, Sale.id == SaleItem.sale_id)
                .where(
                    Sale.status == "posted",
                    Sale.business_date >= date_from,
                    Sale.business_date <= date_to,
                )
                .group_by(Sale.business_date)
            ).all()
            costs = {row[0]: row for row in cost_rows}
            returns_by_day: dict[str, Money] = {}
            returns_cost_by_day: dict[str, Money] = {}
            for business_date, _product_id, qty, unit_cost, refund in self._return_rows(
                session, date_from, date_to
            ):
                returns_by_day[business_date] = (
                    returns_by_day.get(business_date, Money.zero()) + refund
                )
                returns_cost_by_day[business_date] = returns_cost_by_day.get(
                    business_date, Money.zero()
                ) + Money.rounded(unit_cost.amount * qty.amount, places=4)

            result: list[SalesReportRow] = []
            for row in header_rows:
                (
                    business_date,
                    invoices,
                    subtotal,
                    line_disc,
                    inv_disc,
                    tax,
                    total,
                    taxable,
                ) = row
                detail = costs.get(business_date)
                items = int(detail[1]) if detail else 0
                cost = money_from_sum(detail[2]) if detail else Money.zero()
                gross = money_from_sum(subtotal)
                discount = money_from_sum(line_disc) + money_from_sum(inv_disc)
                net_sales = money_from_sum(taxable) - money_from_sum(inv_disc)
                returns = returns_by_day.get(business_date, Money.zero())
                returned_cost = returns_cost_by_day.get(business_date, Money.zero())
                net_cost = cost - returned_cost
                profit = (net_sales - returns) - net_cost
                result.append(
                    SalesReportRow(
                        business_date=business_date,
                        invoices=int(invoices),
                        items=items,
                        subtotal=gross,
                        discount=discount,
                        tax=money_from_sum(tax),
                        total=money_from_sum(total),
                        returns=returns,
                        net_sales=net_sales - returns,
                        cost=cost if show_cost else Money.zero(),
                        returns_cost=returned_cost if show_cost else Money.zero(),
                        net_cost=net_cost if show_cost else Money.zero(),
                        profit=profit if show_cost else Money.zero(),
                    )
                )
            return result

    def product_sales_report(
        self, actor: Actor, *, date_from: str, date_to: str
    ) -> list[ProductSalesRow]:
        """Product revenue net of line and invoice discounts and of returns."""
        require(actor, REPORTS_VIEW)
        show_cost = actor.can(REPORTS_COST)
        with self._db.read() as session:
            item_rows = session.execute(
                select(
                    SaleItem.sale_id,
                    SaleItem.product_id,
                    Product.name_ar,
                    SaleItem.qty_base,
                    SaleItem.line_total,
                    SaleItem.cost_total,
                )
                .join(Sale, Sale.id == SaleItem.sale_id)
                .join(Product, Product.id == SaleItem.product_id)
                .where(
                    Sale.status == "posted",
                    Sale.business_date >= date_from,
                    Sale.business_date <= date_to,
                )
                .order_by(SaleItem.sale_id, SaleItem.id)
            ).all()
            discount_by_sale = {
                sale_id: invoice_discount
                for sale_id, invoice_discount in session.execute(
                    select(Sale.id, Sale.invoice_discount).where(
                        Sale.status == "posted",
                        Sale.business_date >= date_from,
                        Sale.business_date <= date_to,
                    )
                ).all()
            }
            returns = self._return_rows(session, date_from, date_to)

            by_sale: dict[int, list[tuple[int, str, Quantity, Money, Money]]] = {}
            for sale_id, product_id, name, qty, revenue, cost in item_rows:
                by_sale.setdefault(sale_id, []).append((product_id, name, qty, revenue, cost))

            totals: dict[int, _ProductTotals] = {}
            for sale_id, rows in by_sale.items():
                shares = allocate_proportionally(
                    discount_by_sale.get(sale_id, Money.zero()),
                    [row[3] for row in rows],
                    places=4,
                )
                for (product_id, name, qty, revenue, cost), share in zip(rows, shares, strict=True):
                    entry = totals.get(product_id)
                    if entry is None:
                        entry = _ProductTotals(name=name)
                        totals[product_id] = entry
                    entry.qty = entry.qty + qty
                    entry.revenue = entry.revenue + revenue - share
                    entry.cost = entry.cost + cost

            for _business_date, product_id, qty, unit_cost, refund in returns:
                entry = totals.get(product_id)
                if entry is None:
                    continue
                entry.returned_qty = entry.returned_qty + qty
                entry.returns = entry.returns + refund
                entry.returns_cost = entry.returns_cost + Money.rounded(
                    unit_cost.amount * qty.amount, places=4
                )

            result: list[ProductSalesRow] = []
            for product_id, entry in totals.items():
                result.append(
                    ProductSalesRow(
                        product_id=product_id,
                        name=entry.name,
                        qty_base=entry.qty,
                        returned_qty=entry.returned_qty,
                        revenue=entry.revenue - entry.returns,
                        returns=entry.returns,
                        cost=entry.cost if show_cost else Money.zero(),
                        returns_cost=entry.returns_cost if show_cost else Money.zero(),
                        profit=(
                            (entry.revenue - entry.returns) - (entry.cost - entry.returns_cost)
                            if show_cost
                            else Money.zero()
                        ),
                    )
                )
            result.sort(key=lambda row: row.revenue.amount, reverse=True)
            return result

    def financial_summary(self, actor: Actor, *, date_from: str, date_to: str) -> FinancialSummary:
        """Explicit gross/net sales, COGS, gross profit, expenses and net profit."""
        require(actor, REPORTS_VIEW)
        show_cost = actor.can(REPORTS_COST)
        with self._db.read() as session:
            header = session.execute(
                select(
                    func.coalesce(func.sum(Sale.subtotal), 0),
                    func.coalesce(func.sum(Sale.line_discount_total), 0),
                    func.coalesce(func.sum(Sale.invoice_discount), 0),
                    func.coalesce(func.sum(Sale.tax_total), 0),
                    func.coalesce(func.sum(Sale.total), 0),
                    func.coalesce(func.sum(Sale.taxable_total), 0),
                ).where(
                    Sale.status == "posted",
                    Sale.business_date >= date_from,
                    Sale.business_date <= date_to,
                )
            ).one()
            gross_sales = money_from_sum(header[0])
            line_discounts = money_from_sum(header[1])
            invoice_discounts = money_from_sum(header[2])
            tax_total = money_from_sum(header[3])
            invoice_total = money_from_sum(header[4])
            taxable_total = money_from_sum(header[5])
            net_sales = taxable_total - invoice_discounts

            cogs_sales = money_from_sum(
                session.scalar(
                    select(func.coalesce(func.sum(SaleItem.cost_total), 0))
                    .join(Sale, Sale.id == SaleItem.sale_id)
                    .where(
                        Sale.status == "posted",
                        Sale.business_date >= date_from,
                        Sale.business_date <= date_to,
                    )
                )
            )
            returns = self._return_rows(session, date_from, date_to)
            returns_net = Money.sum([row[4] for row in returns])
            returns_cost = Money.sum(
                [Money.rounded(row[3].amount * row[2].amount, places=4) for row in returns]
            )
            returns_cash = money_from_sum(
                session.scalar(
                    select(func.coalesce(func.sum(SaleReturn.total), 0)).where(
                        SaleReturn.status == "posted",
                        SaleReturn.refund_mode != "credit_note",
                        SaleReturn.business_date >= date_from,
                        SaleReturn.business_date <= date_to,
                    )
                )
            )
            returns_credit = money_from_sum(
                session.scalar(
                    select(func.coalesce(func.sum(SaleReturn.total), 0)).where(
                        SaleReturn.status == "posted",
                        SaleReturn.refund_mode == "credit_note",
                        SaleReturn.business_date >= date_from,
                        SaleReturn.business_date <= date_to,
                    )
                )
            )
            expenses = money_from_sum(
                session.scalar(
                    select(func.coalesce(func.sum(Expense.amount), 0))
                    .join(Shift, Shift.id == Expense.shift_id)
                    .where(
                        Shift.business_date >= date_from,
                        Shift.business_date <= date_to,
                    )
                )
            )
            collections = money_from_sum(
                session.scalar(
                    select(func.coalesce(func.sum(CustomerPayment.amount), 0))
                    .join(Shift, Shift.id == CustomerPayment.shift_id)
                    .where(
                        Shift.business_date >= date_from,
                        Shift.business_date <= date_to,
                    )
                )
            )
            legacy_missing_cost = int(
                session.scalar(
                    select(func.count())
                    .select_from(SaleItem)
                    .join(Sale, Sale.id == SaleItem.sale_id)
                    .where(
                        Sale.status == "posted",
                        Sale.business_date >= date_from,
                        Sale.business_date <= date_to,
                        SaleItem.line_total > Money.zero(),
                        SaleItem.cost_total == Money.zero(),
                    )
                )
                or 0
            )

        net_sales_after_returns = net_sales - returns_net
        cogs_net = cogs_sales - returns_cost
        gross_profit = net_sales_after_returns - cogs_net
        net_profit: Money | None = None
        notes: list[str] = []
        if show_cost:
            if legacy_missing_cost:
                notes.append(
                    f"{legacy_missing_cost} بند بيع قديم بلا تكلفة مسجلة؛ "
                    "صافي الربح غير مكتمل ولم يُعرض."
                )
            else:
                net_profit = gross_profit - expenses
        else:
            notes.append("التكلفة ومجمل الربح وصافي الربح مخفية: تحتاج صلاحية عرض تكلفة التقارير.")
        notes.append(
            "المرتجعات مسجلة بصافي قيمتها بعد توزيع خصم الفاتورة، "
            "وتكلفتها معكوسة بالتكلفة الأصلية المسجلة للتشغيلة."
        )
        notes.append("الضريبة معروضة منفصلة ولم تُدخل في صافي المبيعات.")
        notes.append(
            "صافي الربح يخصم المصروفات المسجلة فقط؛ المشتريات تظهر ضمن تكلفة المبيعات عند بيعها."
        )
        return FinancialSummary(
            date_from=date_from,
            date_to=date_to,
            gross_sales=gross_sales,
            line_discounts=line_discounts,
            invoice_discounts=invoice_discounts,
            net_sales=net_sales,
            tax_total=tax_total,
            invoice_total=invoice_total,
            returns_cash=returns_cash,
            returns_credit=returns_credit,
            returns_net=returns_net,
            net_sales_after_returns=net_sales_after_returns,
            cogs_sales=cogs_sales if show_cost else Money.zero(),
            cogs_returned=returns_cost if show_cost else Money.zero(),
            cogs_net=cogs_net if show_cost else Money.zero(),
            gross_profit=gross_profit if show_cost else Money.zero(),
            expenses=expenses,
            net_profit=net_profit,
            collections=collections,
            cost_available=show_cost,
            notes=tuple(notes),
        )

    @staticmethod
    def _return_rows(
        session: object, date_from: str, date_to: str
    ) -> list[tuple[str, int, Quantity, Money, Money]]:
        """Returned lines with the original batch cost used when they were sold."""
        from sqlalchemy.orm import Session

        assert isinstance(session, Session)
        return_cost = (
            select(
                SaleItemBatch.sale_item_id.label("sale_item_id"),
                SaleItemBatch.batch_id.label("batch_id"),
                func.max(SaleItemBatch.unit_cost_base).label("unit_cost_base"),
            )
            .group_by(SaleItemBatch.sale_item_id, SaleItemBatch.batch_id)
            .subquery()
        )
        rows = session.execute(
            select(
                SaleReturn.business_date,
                SaleReturnItem.product_id,
                SaleReturnItem.qty_base,
                return_cost.c.unit_cost_base,
                SaleReturnItem.refund_amount,
                SaleReturnItem.tax_amount,
            )
            .join(SaleReturn, SaleReturn.id == SaleReturnItem.return_id)
            .join(
                return_cost,
                and_(
                    return_cost.c.sale_item_id == SaleReturnItem.sale_item_id,
                    return_cost.c.batch_id == SaleReturnItem.batch_id,
                ),
            )
            .where(
                SaleReturn.status == "posted",
                SaleReturn.business_date >= date_from,
                SaleReturn.business_date <= date_to,
            )
        ).all()
        results: list[tuple[str, int, Quantity, Money, Money]] = []
        for business_date, product_id, qty, unit_cost, refund, tax_amount in rows:
            results.append(
                (
                    str(business_date),
                    cast(int, product_id),
                    quantity_from_sum(qty),
                    money_from_sum(unit_cost),
                    money_from_sum(refund) - money_from_sum(tax_amount),
                )
            )
        return results

    def stock_report(self, actor: Actor, *, include_zero: bool = False) -> list[StockReportRow]:
        """Physical stock with an explicit sellable breakdown.

        ``on_hand``/``stock_value`` remain the physical valuation and never move
        merely because a date passed.  ``sellable_on_hand``/``sellable_value``
        exclude expired, quarantined and recalled batches for the current day.
        """
        require(actor, REPORTS_VIEW)
        show_cost = actor.can(REPORTS_COST)
        today = self._clock.today().isoformat()
        with self._db.read() as session:
            query = select(
                Product.id,
                Product.name_ar,
                Product.on_hand_base,
                Product.min_stock_base,
                Product.cost_wac,
                Product.retail_price,
            ).where(Product.is_active.is_(True))
            if not include_zero:
                query = query.where(Product.on_hand_base != Quantity.zero())
            # Selecting columns instead of mapped entities keeps the report fast:
            # the ORM otherwise hydrates thousands of Product objects whose only
            # use is these six fields.
            product_rows = session.execute(query.order_by(Product.name_ar)).all()
            sellable = sellable_by_product(session, today)
            rows: list[StockReportRow] = []
            for product_id, name, on_hand, min_stock, cost_wac, retail_price in product_rows:
                if not show_cost:
                    stock_value = Money.zero()
                else:
                    stock_value = Money.rounded(on_hand.amount * cost_wac.amount, places=4)
                sellable_qty = sellable.get(product_id, Quantity.zero())
                rows.append(
                    StockReportRow(
                        product_id=product_id,
                        name=name,
                        on_hand=on_hand,
                        min_stock=min_stock,
                        cost_wac=cost_wac if show_cost else Money.zero(),
                        retail_price=retail_price,
                        stock_value=stock_value,
                        retail_value=Money.rounded(on_hand.amount * retail_price.amount, places=4),
                        sellable_on_hand=sellable_qty,
                        sellable_value=(
                            Money.rounded(sellable_qty.amount * cost_wac.amount, places=4)
                            if show_cost
                            else Money.zero()
                        ),
                    )
                )
            return rows

    def low_stock_report(self, actor: Actor) -> list[StockReportRow]:
        """Reorder list based on sellable stock, never on expired physical units."""
        require(actor, REPORTS_VIEW)
        show_cost = actor.can(REPORTS_COST)
        today = self._clock.today().isoformat()
        with self._db.read() as session:
            product_rows = session.execute(
                select(
                    Product.id,
                    Product.name_ar,
                    Product.on_hand_base,
                    Product.min_stock_base,
                    Product.cost_wac,
                    Product.retail_price,
                ).where(
                    Product.is_active.is_(True),
                    Product.min_stock_base > Quantity.zero(),
                )
            ).all()
            sellable = sellable_by_product(session, today)
            rows: list[StockReportRow] = []
            for product_id, name, _on_hand, min_stock, cost_wac, retail_price in product_rows:
                sellable_qty = sellable.get(product_id, Quantity.zero())
                if sellable_qty > min_stock:
                    continue
                rows.append(
                    StockReportRow(
                        product_id=product_id,
                        name=name,
                        on_hand=sellable_qty,
                        min_stock=min_stock,
                        cost_wac=cost_wac if show_cost else Money.zero(),
                        retail_price=retail_price,
                        stock_value=(
                            Money.rounded(sellable_qty.amount * cost_wac.amount, places=4)
                            if show_cost
                            else Money.zero()
                        ),
                        retail_value=Money.rounded(
                            sellable_qty.amount * retail_price.amount, places=4
                        ),
                        sellable_on_hand=sellable_qty,
                        sellable_value=(
                            Money.rounded(sellable_qty.amount * cost_wac.amount, places=4)
                            if show_cost
                            else Money.zero()
                        ),
                    )
                )
            rows.sort(key=lambda row: (row.on_hand - row.min_stock).amount)
            return rows

    def expiry_report(
        self, actor: Actor, *, days: int = 90, include_expired: bool = True
    ) -> list[ExpiryReportRow]:
        """Independent expiry worklist, including quarantined/recalled units."""
        require(actor, REPORTS_VIEW)
        show_cost = actor.can(REPORTS_COST)
        today = self._clock.today()
        today_text = today.isoformat()
        horizon = (today + timedelta(days=days)).isoformat()
        with self._db.read() as session:
            conditions = [
                Batch.qty_on_hand_base > Quantity.zero(),
                Batch.expiry_date.is_not(None),
                Batch.status.notin_({"writeoff", "depleted", "shortage"}),
                Batch.expiry_date <= horizon,
            ]
            if not include_expired:
                conditions.append(Batch.expiry_date >= today_text)
            rows = session.execute(
                select(
                    Batch.product_id,
                    Product.name_ar,
                    Batch.batch_no,
                    Batch.expiry_date,
                    Batch.qty_on_hand_base,
                    Batch.unit_cost_base,
                    Batch.status,
                )
                .join(Product, Product.id == Batch.product_id)
                .where(*conditions)
                .order_by(Batch.expiry_date, Product.name_ar)
            ).all()
            result: list[ExpiryReportRow] = []
            for (
                product_id,
                product_name,
                batch_no,
                expiry_date,
                qty,
                unit_cost,
                status,
            ) in rows:
                if expiry_date is None:
                    continue
                days_left = (date.fromisoformat(expiry_date) - today).days
                result.append(
                    ExpiryReportRow(
                        product_id=product_id,
                        product_name=product_name,
                        batch_no=batch_no,
                        expiry_date=expiry_date,
                        qty=qty,
                        days_left=days_left,
                        unit_cost=unit_cost if show_cost else Money.zero(),
                        status=status,
                        expired=days_left < 0,
                    )
                )
            return result

    def expenses_report(
        self, actor: Actor, *, date_from: str, date_to: str
    ) -> list[tuple[str, str, Money]]:
        require(actor, REPORTS_VIEW)
        with self._db.read() as session:
            rows = session.execute(
                select(Shift.business_date, Expense.category, func.sum(Expense.amount))
                .join(Shift, Shift.id == Expense.shift_id)
                .where(Shift.business_date >= date_from, Shift.business_date <= date_to)
                .group_by(Shift.business_date, Expense.category)
                .order_by(Shift.business_date, Expense.category)
            ).all()
            return [
                (business_date, category, money_from_sum(amount))
                for business_date, category, amount in rows
            ]

    def cash_report(
        self, actor: Actor, *, date_from: str, date_to: str
    ) -> list[tuple[str, str, str, Money]]:
        require(actor, REPORTS_VIEW)
        with self._db.read() as session:
            rows = session.execute(
                select(
                    Shift.business_date,
                    CashMovement.direction,
                    CashMovement.category,
                    func.sum(CashMovement.amount),
                )
                .join(Shift, Shift.id == CashMovement.shift_id)
                .where(Shift.business_date >= date_from, Shift.business_date <= date_to)
                .group_by(Shift.business_date, CashMovement.direction, CashMovement.category)
                .order_by(Shift.business_date, CashMovement.category)
            ).all()
            return [
                (business_date, direction, category, money_from_sum(amount))
                for business_date, direction, category, amount in rows
            ]

    def total_stock_value(self, actor: Actor) -> Money:
        require(actor, REPORTS_COST)
        with self._db.read() as session:
            total = Decimal(0)
            for product in session.scalars(select(Product)).all():
                total += product.on_hand_base.amount * product.cost_wac.amount
            return Money.rounded(total, places=4)

    def total_quantity(self, *, actor: Actor) -> Quantity:
        require(actor, REPORTS_VIEW)
        with self._db.read() as session:
            total = session.scalar(select(func.coalesce(func.sum(Product.on_hand_base), 0)))
            return quantity_from_sum(total)


def date_range_default() -> tuple[str, str]:
    today = SystemClock().today()
    return (today - timedelta(days=30)).isoformat(), today.isoformat()
