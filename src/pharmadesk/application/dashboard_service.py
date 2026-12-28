"""Daily operations dashboard built from aggregated, permission-aware queries.

The dashboard is intentionally a *read-only composition* of data the pharmacy
already records.  It never creates orders, never rewrites stock and never
guesses a reorder level: products without a registered ``min_stock_base`` are
excluded from reorder suggestions.  Cost, profit and margin fields are ``None``
unless the actor holds ``REPORTS_COST``; the UI can therefore not leak them by
forgetting to hide a widget.
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import and_, case, func, select
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement

from pharmadesk.application.dto import (
    AccountsWatch,
    CashCategoryRow,
    DailyOperationsSummary,
    DormantStockRow,
    ExpiryAlertRow,
    MarginSummary,
    OperationsDashboard,
    OverdueCustomerRow,
    ReceiptBreakdown,
    ReorderSuggestion,
    StockAlertRow,
    StockAlerts,
    TopProductRow,
)
from pharmadesk.application.permissions import (
    CUSTOMERS_READ,
    PURCHASES_READ,
    REPORTS_COST,
    REPORTS_VIEW,
    Actor,
    require,
)
from pharmadesk.application.report_service import ReportService
from pharmadesk.application.sql_utils import money_from_sum, quantity_from_sum
from pharmadesk.application.stock_queries import sellable_condition
from pharmadesk.domain.clock import Clock, SystemClock, local_now
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.infrastructure.persistence.models import (
    Batch,
    CashMovement,
    Customer,
    CustomerPayment,
    Expense,
    Payment,
    Product,
    PurchaseInvoice,
    Sale,
    SaleItem,
    SaleReturn,
    SaleReturnItem,
    Shift,
    Supplier,
    User,
)
from pharmadesk.infrastructure.persistence.session import Database, get_setting

_ALERT_LIMIT = 8
_REORDER_LIMIT = 10
_TOP_LIMIT = 8
_OVERDUE_DAYS = 30


class DashboardService:
    """Aggregate read model for the main operations screen."""

    def __init__(self, db: Database, clock: Clock | None = None) -> None:
        self._db = db
        self._clock = clock or SystemClock()
        self._reports = ReportService(db, clock)

    def operations(
        self,
        actor: Actor,
        *,
        date_from: str,
        date_to: str,
    ) -> OperationsDashboard:
        """Build the dashboard for *today* plus a selected period for rankings.

        ``date_from``/``date_to`` only drive "top products" and "margin"; the
        daily summary always describes the clock's current business day so the
        owner cannot mistake a 30-day figure for today's cash.
        """
        require(actor, REPORTS_VIEW)
        today = self._clock.today()
        today_iso = today.isoformat()
        with self._db.read() as session:
            daily = self._daily(session, today)
            stock = self._stock(session, today)
            reorder = self._reorder(session, actor, today)
            accounts = self._accounts(session, actor, today, daily)
            history_note = self._history_note(session)
        margin = self._margin(actor, date_from, date_to)
        top_by_qty, top_by_value = self._top_products(actor, date_from, date_to)
        notes = [
            f"ملخص اليوم يخص تاريخ العمل {today_iso}؛ أفضل الأصناف وهامش الربح للفترة المختارة.",
            "المبيعات هي قيمة الفواتير المرحّلة، والتحصيل منفصل عنها ولا يُطرح منه.",
            "حركة الخزينة من دفتر الحركات النقدية ولا تشمل الرصيد الافتتاحي.",
            "المرتجعات معروضة بقيمتها المسجلة وقد تخص فواتير من أيام سابقة.",
            history_note,
        ]
        return OperationsDashboard(
            generated_at=local_now(self._clock).strftime("%Y-%m-%d %H:%M"),
            business_date=today_iso,
            period_from=date_from,
            period_to=date_to,
            daily=daily,
            stock=stock,
            reorder=reorder,
            reorder_note=(
                "اقتراح للمراجعة فقط: الكمية المطلوبة لتصل إلى حد إعادة الطلب المسجل. "
                "لا ينشئ النظام أمر شراء تلقائيًا."
            ),
            top_by_qty=top_by_qty,
            top_by_value=top_by_value,
            margin=margin,
            accounts=accounts,
            notes=tuple(notes),
        )

    # ---------------------------------------------------------------- daily
    def _daily(self, session: Session, today: date) -> DailyOperationsSummary:
        today_iso = today.isoformat()
        posted = and_(Sale.business_date == today_iso, Sale.status == "posted")
        totals = session.execute(
            select(
                func.count(Sale.id),
                func.coalesce(func.sum(Sale.total), 0),
                func.coalesce(func.sum(case((Sale.type == "cash", Sale.total), else_=0)), 0),
                func.coalesce(func.sum(case((Sale.type == "cash", 1), else_=0)), 0),
                func.coalesce(func.sum(case((Sale.type == "credit", Sale.total), else_=0)), 0),
                func.coalesce(func.sum(case((Sale.type == "credit", 1), else_=0)), 0),
                func.coalesce(func.sum(case((Sale.type == "credit", Sale.due_total), else_=0)), 0),
            ).where(posted)
        ).one()
        sales_count = int(totals[0] or 0)
        sales_total = money_from_sum(totals[1])
        cash_sales_total = money_from_sum(totals[2])
        cash_sales_count = int(totals[3] or 0)
        credit_sales_total = money_from_sum(totals[4])
        credit_sales_count = int(totals[5] or 0)
        credit_due_total = money_from_sum(totals[6])
        average_invoice = (
            Money.rounded(sales_total.amount / Decimal(sales_count), places=2)
            if sales_count
            else Money.zero()
        )

        expenses_total = money_from_sum(
            session.scalar(
                select(func.coalesce(func.sum(Expense.amount), 0))
                .join(Shift, Shift.id == Expense.shift_id)
                .where(Shift.business_date == today_iso)
            )
        )
        returns_total = money_from_sum(
            session.scalar(
                select(func.coalesce(func.sum(SaleReturn.total), 0)).where(
                    SaleReturn.status == "posted",
                    SaleReturn.business_date == today_iso,
                )
            )
        )

        movement_rows = session.execute(
            select(
                CashMovement.direction,
                CashMovement.category,
                func.count(CashMovement.id),
                func.coalesce(func.sum(CashMovement.amount), 0),
            )
            .join(Shift, Shift.id == CashMovement.shift_id)
            .where(Shift.business_date == today_iso)
            .group_by(CashMovement.direction, CashMovement.category)
            .order_by(CashMovement.direction, CashMovement.category)
        ).all()
        cash_categories = tuple(
            CashCategoryRow(
                direction=direction,
                category=category,
                amount=money_from_sum(amount),
                count=int(count or 0),
            )
            for direction, category, count, amount in movement_rows
        )
        cash_in_total = Money.sum([row.amount for row in cash_categories if row.direction == "in"])
        cash_out_total = Money.sum(
            [row.amount for row in cash_categories if row.direction == "out"]
        )

        sale_receipts = session.execute(
            select(
                Sale.type,
                Payment.method,
                func.count(Payment.id),
                func.coalesce(func.sum(Payment.amount), 0),
            )
            .join(Shift, Shift.id == Payment.shift_id)
            .outerjoin(Sale, Sale.id == Payment.sale_id)
            .where(
                Shift.business_date == today_iso,
                Payment.direction == "in",
                Payment.sale_return_id.is_(None),
            )
            .group_by(Sale.type, Payment.method)
        ).all()
        collection_receipts = session.execute(
            select(
                CustomerPayment.method,
                func.count(CustomerPayment.id),
                func.coalesce(func.sum(CustomerPayment.amount), 0),
            )
            .join(Shift, Shift.id == CustomerPayment.shift_id)
            .where(Shift.business_date == today_iso)
            .group_by(CustomerPayment.method)
        ).all()
        receipts: list[ReceiptBreakdown] = [
            ReceiptBreakdown(
                source=("credit_down_payment" if sale_type == "credit" else "sale"),
                method=method,
                amount=money_from_sum(amount),
                count=int(count or 0),
            )
            for sale_type, method, count, amount in sale_receipts
        ]
        receipts.extend(
            ReceiptBreakdown(
                source="collection",
                method=method,
                amount=money_from_sum(amount),
                count=int(count or 0),
            )
            for method, count, amount in collection_receipts
        )
        collected_total = Money.sum([row.amount for row in receipts])

        shift_row = session.execute(
            select(Shift, User)
            .join(User, User.id == Shift.user_id)
            .where(Shift.status == "open")
            .order_by(Shift.id.desc())
            .limit(1)
        ).first()
        shift_id: int | None = None
        shift_user = ""
        shift_opened_at = ""
        shift_expected_cash: Money | None = None
        if shift_row is not None:
            shift, user = shift_row
            shift_id = shift.id
            shift_user = user.full_name if user else ""
            shift_opened_at = shift.opened_at
            shift_movements = session.execute(
                select(
                    func.coalesce(
                        func.sum(
                            case(
                                (CashMovement.direction == "in", CashMovement.amount),
                                else_=0,
                            )
                        ),
                        0,
                    ),
                    func.coalesce(
                        func.sum(
                            case(
                                (CashMovement.direction == "out", CashMovement.amount),
                                else_=0,
                            )
                        ),
                        0,
                    ),
                ).where(CashMovement.shift_id == shift.id)
            ).one()
            shift_expected_cash = (
                shift.opening_float
                + money_from_sum(shift_movements[0])
                - money_from_sum(shift_movements[1])
            )

        return DailyOperationsSummary(
            business_date=today_iso,
            sales_total=sales_total,
            sales_count=sales_count,
            average_invoice=average_invoice,
            cash_sales_total=cash_sales_total,
            cash_sales_count=cash_sales_count,
            credit_sales_total=credit_sales_total,
            credit_sales_count=credit_sales_count,
            credit_due_total=credit_due_total,
            collected_total=collected_total,
            expenses_total=expenses_total,
            returns_total=returns_total,
            cash_in_total=cash_in_total,
            cash_out_total=cash_out_total,
            net_cash_total=cash_in_total - cash_out_total,
            receipts=tuple(receipts),
            cash_categories=cash_categories,
            shift_id=shift_id,
            shift_user=shift_user,
            shift_opened_at=shift_opened_at,
            shift_expected_cash=shift_expected_cash,
        )

    # ---------------------------------------------------------------- stock
    def _stock(self, session: Session, today: date) -> StockAlerts:
        today_iso = today.isoformat()
        warning_days = int(str(get_setting(session, "expiry.warning_days", 90)))
        dormant_days = int(str(get_setting(session, "dashboard.dormant_days", 60)))
        horizon = (today + timedelta(days=warning_days)).isoformat()

        sellable = (
            select(
                Batch.product_id.label("product_id"),
                func.coalesce(func.sum(Batch.qty_on_hand_base), 0).label("qty"),
            )
            .where(sellable_condition(today_iso))
            .group_by(Batch.product_id)
            .subquery()
        )
        sellable_qty = func.coalesce(sellable.c.qty, 0)

        low_conditions: list[ColumnElement[bool]] = [
            Product.is_active.is_(True),
            Product.min_stock_base > Quantity.zero(),
            sellable_qty <= Product.min_stock_base,
        ]
        out_conditions: list[ColumnElement[bool]] = [
            Product.is_active.is_(True),
            sellable_qty <= Quantity.zero(),
        ]

        low_count = int(
            session.scalar(
                select(func.count())
                .select_from(Product)
                .outerjoin(sellable, sellable.c.product_id == Product.id)
                .where(*low_conditions)
            )
            or 0
        )
        out_count = int(
            session.scalar(
                select(func.count())
                .select_from(Product)
                .outerjoin(sellable, sellable.c.product_id == Product.id)
                .where(*out_conditions)
            )
            or 0
        )
        low_rows = session.execute(
            select(
                Product.id,
                Product.name_ar,
                Product.min_stock_base,
                sellable_qty.label("sellable"),
            )
            .outerjoin(sellable, sellable.c.product_id == Product.id)
            .where(*low_conditions)
            .order_by((sellable_qty - Product.min_stock_base).asc(), Product.name_ar)
            .limit(_ALERT_LIMIT)
        ).all()
        out_rows = session.execute(
            select(
                Product.id,
                Product.name_ar,
                Product.min_stock_base,
                sellable_qty.label("sellable"),
            )
            .outerjoin(sellable, sellable.c.product_id == Product.id)
            .where(*out_conditions)
            .order_by(Product.name_ar)
            .limit(_ALERT_LIMIT)
        ).all()

        expiring_conditions: list[ColumnElement[bool]] = [
            Batch.qty_on_hand_base > Quantity.zero(),
            Batch.expiry_date.is_not(None),
            Batch.status.notin_({"writeoff", "depleted", "shortage"}),
            Batch.expiry_date >= today_iso,
            Batch.expiry_date <= horizon,
        ]
        expired_conditions: list[ColumnElement[bool]] = [
            Batch.qty_on_hand_base > Quantity.zero(),
            Batch.expiry_date.is_not(None),
            Batch.status.notin_({"writeoff", "depleted", "shortage"}),
            Batch.expiry_date < today_iso,
        ]
        expiring_count = int(
            session.scalar(select(func.count()).select_from(Batch).where(*expiring_conditions)) or 0
        )
        expired_count = int(
            session.scalar(select(func.count()).select_from(Batch).where(*expired_conditions)) or 0
        )
        expiring_rows = session.execute(
            select(
                Batch.product_id,
                Product.name_ar,
                Batch.batch_no,
                Batch.expiry_date,
                Batch.qty_on_hand_base,
            )
            .join(Product, Product.id == Batch.product_id)
            .where(*expiring_conditions)
            .order_by(Batch.expiry_date, Product.name_ar)
            .limit(_ALERT_LIMIT)
        ).all()
        expired_rows = session.execute(
            select(
                Batch.product_id,
                Product.name_ar,
                Batch.batch_no,
                Batch.expiry_date,
                Batch.qty_on_hand_base,
            )
            .join(Product, Product.id == Batch.product_id)
            .where(*expired_conditions)
            .order_by(Batch.expiry_date, Product.name_ar)
            .limit(_ALERT_LIMIT)
        ).all()

        dormant_start = (today - timedelta(days=dormant_days)).isoformat()
        history_start = session.scalar(
            select(func.min(Sale.business_date)).where(Sale.status == "posted")
        )
        dormant_available = history_start is not None and str(history_start) <= dormant_start
        dormant_rows: tuple[DormantStockRow, ...] = ()
        dormant_count = 0
        if dormant_available:
            recent_sales = (
                select(SaleItem.product_id.label("product_id"))
                .join(Sale, Sale.id == SaleItem.sale_id)
                .where(Sale.status == "posted", Sale.business_date >= dormant_start)
                .group_by(SaleItem.product_id)
                .subquery()
            )
            dormant_conditions = [
                Product.is_active.is_(True),
                sellable_qty > Quantity.zero(),
                recent_sales.c.product_id.is_(None),
            ]
            dormant_count = int(
                session.scalar(
                    select(func.count())
                    .select_from(Product)
                    .outerjoin(sellable, sellable.c.product_id == Product.id)
                    .outerjoin(recent_sales, recent_sales.c.product_id == Product.id)
                    .where(*dormant_conditions)
                )
                or 0
            )
            dormant_rows = tuple(
                DormantStockRow(
                    product_id=int(str(product_id)),
                    name=str(name),
                    sellable=quantity_from_sum(qty),
                )
                for product_id, name, qty in session.execute(
                    select(Product.id, Product.name_ar, sellable_qty)
                    .outerjoin(sellable, sellable.c.product_id == Product.id)
                    .outerjoin(recent_sales, recent_sales.c.product_id == Product.id)
                    .where(*dormant_conditions)
                    .order_by(Product.name_ar)
                    .limit(_ALERT_LIMIT)
                ).all()
            )
        dormant_note = (
            f"الركود يعني عدم وجود بيع مرحّل خلال آخر {dormant_days} يومًا مع رصيد قابل للبيع."
            if dormant_available
            else (
                f"لا يكفي سجل المبيعات لتحديد الركود بدقة: المطلوب {dormant_days} يومًا "
                f"من السجل، والمتاح يبدأ من {history_start or 'لا توجد مبيعات'}."
            )
        )

        return StockAlerts(
            low_stock_count=low_count,
            out_of_stock_count=out_count,
            expiring_count=expiring_count,
            expired_count=expired_count,
            dormant_count=dormant_count,
            dormant_available=dormant_available,
            dormant_note=dormant_note,
            warning_days=warning_days,
            dormant_days=dormant_days,
            low_stock=tuple(
                StockAlertRow(
                    product_id=int(str(product_id)),
                    name=str(name),
                    sellable=quantity_from_sum(qty),
                    min_stock=quantity_from_sum(min_stock),
                )
                for product_id, name, min_stock, qty in low_rows
            ),
            out_of_stock=tuple(
                StockAlertRow(
                    product_id=int(str(product_id)),
                    name=str(name),
                    sellable=quantity_from_sum(qty),
                    min_stock=quantity_from_sum(min_stock),
                )
                for product_id, name, min_stock, qty in out_rows
            ),
            expiring=tuple(
                ExpiryAlertRow(
                    product_id=int(str(product_id)),
                    product_name=str(name),
                    batch_no=str(batch_no),
                    expiry_date=str(expiry_date),
                    qty=quantity_from_sum(qty),
                    days_left=(date.fromisoformat(str(expiry_date)) - today).days,
                )
                for product_id, name, batch_no, expiry_date, qty in expiring_rows
            ),
            expired=tuple(
                ExpiryAlertRow(
                    product_id=int(str(product_id)),
                    product_name=str(name),
                    batch_no=str(batch_no),
                    expiry_date=str(expiry_date),
                    qty=quantity_from_sum(qty),
                    days_left=(date.fromisoformat(str(expiry_date)) - today).days,
                )
                for product_id, name, batch_no, expiry_date, qty in expired_rows
            ),
            dormant=dormant_rows,
        )

    # --------------------------------------------------------------- reorder
    def _reorder(
        self, session: Session, actor: Actor, today: date
    ) -> tuple[ReorderSuggestion, ...]:
        lookback_days = int(str(get_setting(session, "dashboard.sales_lookback_days", 30)))
        lookback_days = max(1, lookback_days)
        start = (today - timedelta(days=lookback_days - 1)).isoformat()
        today_iso = today.isoformat()
        sold_rows = session.execute(
            select(SaleItem.product_id, func.coalesce(func.sum(SaleItem.qty_base), 0))
            .join(Sale, Sale.id == SaleItem.sale_id)
            .where(
                Sale.status == "posted",
                Sale.business_date >= start,
                Sale.business_date <= today_iso,
            )
            .group_by(SaleItem.product_id)
        ).all()
        sold = {int(str(product_id)): quantity_from_sum(total) for product_id, total in sold_rows}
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
            )
            .group_by(SaleReturnItem.product_id)
        ).all()
        returned = {
            int(str(product_id)): quantity_from_sum(total) for product_id, total in returned_rows
        }

        sellable = (
            select(
                Batch.product_id.label("product_id"),
                func.coalesce(func.sum(Batch.qty_on_hand_base), 0).label("qty"),
            )
            .where(sellable_condition(today_iso))
            .group_by(Batch.product_id)
            .subquery()
        )
        sellable_qty = func.coalesce(sellable.c.qty, 0)
        rows = session.execute(
            select(Product.id, Product.name_ar, Product.min_stock_base, sellable_qty)
            .outerjoin(sellable, sellable.c.product_id == Product.id)
            .where(
                Product.is_active.is_(True),
                Product.min_stock_base > Quantity.zero(),
                sellable_qty <= Product.min_stock_base,
            )
            .order_by(Product.name_ar)
            .limit(200)
        ).all()

        suggestions: list[ReorderSuggestion] = []
        for product_id, name, min_stock, qty in rows:
            sellable_qty_value = quantity_from_sum(qty)
            net_sold = sold.get(int(str(product_id)), Quantity.zero()) - returned.get(
                int(str(product_id)), Quantity.zero()
            )
            if net_sold.amount < 0:
                net_sold = Quantity.zero()
            average = Quantity.rounded(net_sold.amount / Decimal(lookback_days), places=3)
            days_cover = (
                float(sellable_qty_value.amount / average.amount) if average.amount > 0 else None
            )
            shortage = quantity_from_sum(min_stock) - sellable_qty_value
            if shortage.amount <= 0:
                continue
            suggestions.append(
                ReorderSuggestion(
                    product_id=int(str(product_id)),
                    name=str(name),
                    sellable=sellable_qty_value,
                    min_stock=quantity_from_sum(min_stock),
                    avg_daily_sales=average,
                    days_cover=days_cover,
                    suggested_qty=shortage,
                )
            )
        suggestions.sort(
            key=lambda row: (
                row.days_cover is None,
                row.days_cover if row.days_cover is not None else float("inf"),
                -row.suggested_qty.amount,
            )
        )
        return tuple(suggestions[:_REORDER_LIMIT])

    # ---------------------------------------------------------- top & margin
    def _top_products(
        self, actor: Actor, date_from: str, date_to: str
    ) -> tuple[tuple[TopProductRow, ...], tuple[TopProductRow, ...]]:
        rows = self._reports.product_sales_report(actor, date_from=date_from, date_to=date_to)
        show_cost = actor.can(REPORTS_COST)

        converted: list[TopProductRow] = []
        for row in rows:
            net_qty = row.qty_base - row.returned_qty
            converted.append(
                TopProductRow(
                    product_id=row.product_id,
                    name=row.name,
                    qty_base=net_qty,
                    revenue=row.revenue,
                    profit=row.profit if show_cost else None,
                )
            )
        by_qty = tuple(
            sorted(converted, key=lambda item: item.qty_base.amount, reverse=True)[:_TOP_LIMIT]
        )
        by_value = tuple(
            sorted(converted, key=lambda item: item.revenue.amount, reverse=True)[:_TOP_LIMIT]
        )
        return by_qty, by_value

    def _margin(self, actor: Actor, date_from: str, date_to: str) -> MarginSummary:
        summary = self._reports.financial_summary(actor, date_from=date_from, date_to=date_to)
        margin_percent: Decimal | None = None
        if (
            summary.cost_available
            and not summary.net_sales_after_returns.is_zero()
            and summary.gross_profit is not None
        ):
            margin_percent = (
                summary.gross_profit.amount / summary.net_sales_after_returns.amount * Decimal(100)
            ).quantize(Decimal("0.01"))
        return MarginSummary(
            date_from=date_from,
            date_to=date_to,
            net_sales_after_returns=summary.net_sales_after_returns,
            cogs_net=summary.cogs_net if summary.cost_available else None,
            gross_profit=summary.gross_profit if summary.cost_available else None,
            margin_percent=margin_percent,
            expenses=summary.expenses,
            net_profit=summary.net_profit,
            cost_available=summary.cost_available,
            notes=summary.notes,
        )

    # -------------------------------------------------------------- accounts
    def _accounts(
        self,
        session: Session,
        actor: Actor,
        today: date,
        daily: DailyOperationsSummary,
    ) -> AccountsWatch:
        customer_debt_total: Money | None = None
        customer_debt_count: int | None = None
        overdue_total: Money | None = None
        overdue_count: int | None = None
        overdue_customers: tuple[OverdueCustomerRow, ...] = ()
        open_credit_count: int | None = None
        open_credit_total: Money | None = None

        if actor.can(CUSTOMERS_READ):
            customer_debt_count = int(
                session.scalar(
                    select(func.count())
                    .select_from(Customer)
                    .where(Customer.balance > Money.zero())
                )
                or 0
            )
            customer_debt_total = money_from_sum(
                session.scalar(
                    select(func.coalesce(func.sum(Customer.balance), 0)).where(
                        Customer.balance > Money.zero()
                    )
                )
            )
            cutoff = (today - timedelta(days=_OVERDUE_DAYS)).isoformat()
            overdue_conditions = [
                Sale.status == "posted",
                Sale.type == "credit",
                Sale.due_total > Money.zero(),
                Sale.business_date < cutoff,
            ]
            overdue_count = int(
                session.scalar(select(func.count()).select_from(Sale).where(*overdue_conditions))
                or 0
            )
            overdue_total = money_from_sum(
                session.scalar(
                    select(func.coalesce(func.sum(Sale.due_total), 0)).where(*overdue_conditions)
                )
            )
            overdue_rows = session.execute(
                select(
                    Sale.customer_id,
                    Customer.name_ar,
                    func.coalesce(func.sum(Sale.due_total), 0),
                    func.min(Sale.business_date),
                )
                .join(Customer, Customer.id == Sale.customer_id)
                .where(*overdue_conditions)
                .group_by(Sale.customer_id, Customer.name_ar)
                .order_by(func.sum(Sale.due_total).desc())
                .limit(6)
            ).all()
            overdue_customers = tuple(
                OverdueCustomerRow(
                    customer_id=int(str(customer_id)),
                    customer_name=str(name),
                    due_total=money_from_sum(due),
                    days_overdue=(today - date.fromisoformat(str(oldest))).days,
                )
                for customer_id, name, due, oldest in overdue_rows
            )
            open_conditions = [
                Sale.status == "posted",
                Sale.type == "credit",
                Sale.due_total > Money.zero(),
            ]
            open_credit_count = int(
                session.scalar(select(func.count()).select_from(Sale).where(*open_conditions)) or 0
            )
            open_credit_total = money_from_sum(
                session.scalar(
                    select(func.coalesce(func.sum(Sale.due_total), 0)).where(*open_conditions)
                )
            )

        supplier_debt_total: Money | None = None
        supplier_debt_count: int | None = None
        draft_purchase_count: int | None = None
        if actor.can(PURCHASES_READ):
            supplier_debt_count = int(
                session.scalar(
                    select(func.count())
                    .select_from(Supplier)
                    .where(Supplier.balance > Money.zero())
                )
                or 0
            )
            supplier_debt_total = money_from_sum(
                session.scalar(
                    select(func.coalesce(func.sum(Supplier.balance), 0)).where(
                        Supplier.balance > Money.zero()
                    )
                )
            )
            draft_purchase_count = int(
                session.scalar(
                    select(func.count())
                    .select_from(PurchaseInvoice)
                    .where(PurchaseInvoice.status == "draft")
                )
                or 0
            )

        return AccountsWatch(
            customer_debt_total=customer_debt_total,
            customer_debt_count=customer_debt_count,
            overdue_total=overdue_total,
            overdue_count=overdue_count,
            overdue_customers=overdue_customers,
            supplier_debt_total=supplier_debt_total,
            supplier_debt_count=supplier_debt_count,
            draft_purchase_count=draft_purchase_count,
            open_credit_count=open_credit_count,
            open_credit_total=open_credit_total,
            shift_open=daily.shift_id is not None,
            shift_expected_cash=daily.shift_expected_cash,
        )

    @staticmethod
    def _history_note(session: Session) -> str:
        earliest = session.scalar(
            select(func.min(Sale.business_date)).where(Sale.status == "posted")
        )
        if earliest is None:
            return "لا يوجد سجل مبيعات مرحّل بعد؛ مؤشرات الركود والمتوسطات غير متاحة."
        return f"أقدم فاتورة مرحّلة في السجل: {earliest}."


__all__ = ["DashboardService"]
