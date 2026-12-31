"""Reports: sales, products, stock, shortages, expiry, expenses and cash."""

from __future__ import annotations

import csv
from pathlib import Path

from PySide6.QtCore import QDate
from PySide6.QtWidgets import (
    QFileDialog,
    QLabel,
    QSpinBox,
    QTableWidget,
    QTabWidget,
    QWidget,
)

from pharmadesk.application.daily_report import export_branch_summary_file
from pharmadesk.application.dto import (
    ExpiryReportRow,
    FinancialSummary,
    ProductSalesRow,
    SalesReportRow,
    StockReportRow,
)
from pharmadesk.application.permissions import REPORTS_COST, REPORTS_VIEW
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.domain.quantity import Quantity
from pharmadesk.ui.daily_report_dialog import (
    DailyReportDialog,
    MergeBranchReportsDialog,
)
from pharmadesk.ui.formatting import direction_text, money_text, qty_text, status_text
from pharmadesk.ui.pages.base import BasePage
from pharmadesk.ui.responsive import make_flow_bar
from pharmadesk.ui.widgets import (
    Card,
    IsoDateEdit,
    PageHeader,
    SectionTitle,
    attempt,
    attempt_value,
    configure_table,
    fill_table,
    ghost_button,
    info,
    primary_button,
    warning,
)


class _ReportTable:
    """Table plus its headers so it can be exported to CSV."""

    def __init__(self, headers: list[str], table: QTableWidget) -> None:
        self.headers = headers
        self.table = table


class ReportsPage(BasePage):
    def __init__(self, container: AppContainer, parent: QWidget | None = None) -> None:
        super().__init__(container, parent)
        self._tables: dict[str, _ReportTable] = {}
        header = PageHeader("التقارير", "تقارير المبيعات والمخزون والصلاحية والنقدية")
        self.export_button = ghost_button("تصدير CSV")
        self.export_button.clicked.connect(self._export)
        self.refresh_button = primary_button("عرض التقارير")
        self.refresh_button.clicked.connect(self.refresh)
        self.daily_button = primary_button("مشاركة تقرير اليوم (واتساب / Telegram)")
        self.daily_button.clicked.connect(self._open_daily_report)
        self.daily_export_button = ghost_button("تصدير ملخص الفرع (JSON)")
        self.daily_export_button.clicked.connect(self._export_daily_json)
        self.merge_button = ghost_button("دمج ملخصات الفروع")
        self.merge_button.clicked.connect(self._open_merge)
        header.add_action(self.daily_button)
        header.add_action(self.daily_export_button)
        header.add_action(self.merge_button)
        header.add_action(self.export_button)
        header.add_action(self.refresh_button)
        self.root.addWidget(header)

        filters = Card()
        row = make_flow_bar()
        self.date_from = IsoDateEdit()
        today = container.clock.today()
        self.date_from.setDate(QDate(today.year, today.month, 1))
        self.date_to = IsoDateEdit()
        self.date_to.setDate(QDate(today.year, today.month, today.day))
        self.expiry_days = QSpinBox()
        self.expiry_days.setRange(1, 730)
        self.expiry_days.setValue(container.settings.get_int("expiry.warning_days", 90))
        row.addWidget(QLabel("من تاريخ"))
        row.addWidget(self.date_from)
        row.addWidget(QLabel("إلى تاريخ"))
        row.addWidget(self.date_to)
        row.addSpacing(16)
        row.addWidget(QLabel("أفق الصلاحية (يوم)"))
        row.addWidget(self.expiry_days)
        row.addStretch(1)
        filters.body.addWidget(row)
        self.root.addWidget(filters)

        self.tabs = QTabWidget()
        self.tabs.addTab(self._build_sales(), "المبيعات")
        self.tabs.addTab(self._build_products(), "الأصناف")
        self.tabs.addTab(self._build_financial(), "الملخص المالي")
        self.tabs.addTab(self._build_stock(), "المخزون")
        self.tabs.addTab(self._build_low_stock(), "النواقص")
        self.tabs.addTab(self._build_expiry(), "الصلاحية")
        self.tabs.addTab(self._build_expenses(), "المصروفات")
        self.tabs.addTab(self._build_cash(), "النقدية")
        self.root.addWidget(self.tabs, 1)

        self.can_view = self.actor.can(REPORTS_VIEW)
        self.export_button.setVisible(self.can_view)
        self.daily_button.setVisible(self.can_view)
        self.daily_export_button.setVisible(self.can_view)
        self.merge_button.setVisible(self.can_view)
        self.show_cost = self.actor.can(REPORTS_COST)
        # Tabs are loaded lazily: filling thousands of QTableWidget rows for
        # hidden tabs on every open is what made the page take over a second.
        self._dirty_tabs: set[str] = set(self._tables)
        self.tabs.currentChanged.connect(self._tab_changed)

    # ------------------------------------------------------------------ tabs
    def _build_sales(self) -> QWidget:
        card = Card()
        card.body.addWidget(SectionTitle("مبيعات حسب اليوم (صافي بعد الخصم والمرتجعات)"))
        table = QTableWidget()
        headers = [
            "التاريخ",
            "فواتير",
            "بنود",
            "الإجمالي قبل الخصم",
            "الخصم",
            "الضريبة",
            "إجمالي الفاتورة",
            "المرتجعات",
            "صافي المبيعات",
        ]
        if self.actor.can(REPORTS_COST):
            headers += ["تكلفة المبيعات", "عكس تكلفة المرتجعات", "التكلفة الصافية", "مجمل الربح"]
        configure_table(table, headers, stretch=(0,))
        card.body.addWidget(table)
        self._tables["sales"] = _ReportTable(headers, table)
        return card

    def _build_products(self) -> QWidget:
        card = Card()
        card.body.addWidget(SectionTitle("مبيعات الأصناف (صافي بعد الخصم والمرتجعات)"))
        table = QTableWidget()
        headers = [
            "الصنف",
            "الكمية الأساسية",
            "الكمية المرتجعة",
            "الإيراد",
            "المرتجعات",
            "صافي الإيراد",
        ]
        if self.actor.can(REPORTS_COST):
            headers += ["التكلفة", "عكس تكلفة المرتجعات", "مجمل الربح"]
        configure_table(table, headers, stretch=(0,))
        card.body.addWidget(table)
        self._tables["products"] = _ReportTable(headers, table)
        return card

    def _build_financial(self) -> QWidget:
        card = Card()
        card.body.addWidget(SectionTitle("الملخص المالي — مجمل الربح ليس صافي ربح"))
        table = QTableWidget()
        headers = ["البند", "القيمة"]
        configure_table(table, headers, stretch=(0,))
        card.body.addWidget(table)
        self._tables["financial"] = _ReportTable(headers, table)
        return card

    def _build_stock(self) -> QWidget:
        card = Card()
        card.body.addWidget(SectionTitle("قيمة المخزون بالتكلفة وسعر البيع"))
        table = QTableWidget()
        headers = ["الصنف", "الرصيد الفعلي", "متاح للبيع", "حد الطلب"]
        if self.actor.can(REPORTS_COST):
            headers += ["متوسط التكلفة", "قيمة التكلفة الفعلية"]
        headers += ["سعر البيع", "قيمة البيع"]
        configure_table(table, headers, stretch=(0,))
        card.body.addWidget(table)
        self._tables["stock"] = _ReportTable(headers, table)
        return card

    def _build_low_stock(self) -> QWidget:
        card = Card()
        card.body.addWidget(SectionTitle("أصناف وصلت إلى حد إعادة الطلب"))
        table = QTableWidget()
        headers = ["الصنف", "المتاح للبيع", "حد الطلب", "النقص", "سعر البيع"]
        configure_table(table, headers, stretch=(0,))
        card.body.addWidget(table)
        self._tables["low"] = _ReportTable(headers, table)
        return card

    def _build_expiry(self) -> QWidget:
        card = Card()
        card.body.addWidget(SectionTitle("تشغيلات قاربت على الانتهاء"))
        table = QTableWidget()
        headers = [
            "الصنف",
            "التشغيلة",
            "الصلاحية",
            "المتبقي يوم",
            "الكمية",
        ]
        if self.actor.can(REPORTS_COST):
            headers.append("تكلفة الوحدة")
        headers.append("الحالة")
        configure_table(table, headers, stretch=(0,))
        card.body.addWidget(table)
        self._tables["expiry"] = _ReportTable(headers, table)
        return card

    def _build_expenses(self) -> QWidget:
        card = Card()
        card.body.addWidget(SectionTitle("المصروفات حسب البند"))
        table = QTableWidget()
        headers = ["التاريخ", "البند", "المبلغ"]
        configure_table(table, headers, stretch=(1,))
        card.body.addWidget(table)
        self._tables["expenses"] = _ReportTable(headers, table)
        return card

    def _build_cash(self) -> QWidget:
        card = Card()
        card.body.addWidget(SectionTitle("حركة النقدية حسب التصنيف"))
        table = QTableWidget()
        headers = ["التاريخ", "الاتجاه", "التصنيف", "المبلغ"]
        configure_table(table, headers, stretch=(2,))
        card.body.addWidget(table)
        self._tables["cash"] = _ReportTable(headers, table)
        return card

    # --------------------------------------------------------------- loading
    def refresh(self) -> None:
        if not self.can_view:
            warning(self, "التقارير", "لا تملك صلاحية عرض التقارير")
            return
        date_from = self.date_from.iso()
        date_to = self.date_to.iso()
        if date_from > date_to:
            warning(self, "التقارير", "تاريخ البداية يجب أن يسبق تاريخ النهاية")
            return
        self._dirty_tabs.update(self._tables)
        self._load_key(self._current_key())

    def _load_key(self, key: str) -> None:
        date_from = self.date_from.iso()
        date_to = self.date_to.iso()
        if key in {"sales", "products", "financial", "expenses", "cash"}:
            loader = getattr(self, f"_load_{key}")
            loader(date_from, date_to)
        elif key == "stock":
            self._load_stock()
        elif key == "low":
            self._load_low_stock()
        elif key == "expiry":
            self._load_expiry()
        self._dirty_tabs.discard(key)

    def _tab_changed(self, index: int) -> None:
        if not hasattr(self, "_dirty_tabs"):
            return
        keys = [
            "sales",
            "products",
            "financial",
            "stock",
            "low",
            "expiry",
            "expenses",
            "cash",
        ]
        if 0 <= index < len(keys) and keys[index] in self._dirty_tabs and self.can_view:
            self._load_key(keys[index])

    def focus_on(self, payload: object) -> None:
        """Open a specific report tab, optionally changing the expiry horizon."""
        if not isinstance(payload, dict):
            return
        days = payload.get("days")
        if isinstance(days, int) and days > 0:
            self.expiry_days.setValue(max(1, min(730, days)))
        tab = payload.get("tab")
        keys = [
            "sales",
            "products",
            "financial",
            "stock",
            "low",
            "expiry",
            "expenses",
            "cash",
        ]
        if isinstance(tab, str) and tab in keys:
            self.tabs.blockSignals(True)
            self.tabs.setCurrentIndex(keys.index(tab))
            self.tabs.blockSignals(False)
        self.refresh()

    def _load_sales(self, date_from: str, date_to: str) -> None:
        ok, rows = attempt_value(
            self,
            lambda: self.container.reports.sales_report(
                self.actor, date_from=date_from, date_to=date_to, include_cost=self.show_cost
            ),
        )
        if not ok or rows is None:
            return
        values: list[list[str]] = []
        for row in rows:
            assert isinstance(row, SalesReportRow)
            line = [
                row.business_date,
                str(row.invoices),
                str(row.items),
                money_text(row.subtotal),
                money_text(row.discount),
                money_text(row.tax),
                money_text(row.total),
                money_text(row.returns),
                money_text(row.net_sales),
            ]
            if self.show_cost:
                line += [
                    money_text(row.cost),
                    money_text(row.returns_cost),
                    money_text(row.net_cost),
                    money_text(row.profit),
                ]
            values.append(line)
        fill_table(self._tables["sales"].table, values)

    def _load_products(self, date_from: str, date_to: str) -> None:
        ok, rows = attempt_value(
            self,
            lambda: self.container.reports.product_sales_report(
                self.actor, date_from=date_from, date_to=date_to
            ),
        )
        if not ok or rows is None:
            return
        values: list[list[str]] = []
        for row in rows:
            assert isinstance(row, ProductSalesRow)
            line = [
                row.name,
                qty_text(row.qty_base),
                qty_text(row.returned_qty),
                money_text(row.revenue + row.returns),
                money_text(row.returns),
                money_text(row.revenue),
            ]
            if self.show_cost:
                line += [
                    money_text(row.cost),
                    money_text(row.returns_cost),
                    money_text(row.profit),
                ]
            values.append(line)
        fill_table(self._tables["products"].table, values)

    def _load_financial(self, date_from: str, date_to: str) -> None:
        ok, summary = attempt_value(
            self,
            lambda: self.container.reports.financial_summary(
                self.actor, date_from=date_from, date_to=date_to
            ),
        )
        if not ok or summary is None:
            return
        assert isinstance(summary, FinancialSummary)
        values: list[list[str]] = [
            ["المبيعات الإجمالية قبل الخصم", money_text(summary.gross_sales)],
            ["خصم البنود", money_text(summary.line_discounts)],
            ["خصم الفاتورة", money_text(summary.invoice_discounts)],
            ["صافي المبيعات قبل المرتجعات", money_text(summary.net_sales)],
            ["الضريبة المسجلة (منفصلة)", money_text(summary.tax_total)],
            ["إجمالي الفواتير شامل الضريبة", money_text(summary.invoice_total)],
            ["مرتجعات نقدية", money_text(summary.returns_cash)],
            ["مرتجعات آجلة / إشعار دائن", money_text(summary.returns_credit)],
            ["صافي المرتجعات", money_text(summary.returns_net)],
            [
                "صافي المبيعات بعد المرتجعات",
                money_text(summary.net_sales_after_returns),
            ],
        ]
        if summary.cost_available:
            values += [
                ["تكلفة المبيعات (COGS)", money_text(summary.cogs_sales)],
                ["عكس تكلفة المرتجعات", money_text(summary.cogs_returned)],
                ["تكلفة المبيعات الصافية", money_text(summary.cogs_net)],
                ["مجمل الربح (وليس صافي ربح)", money_text(summary.gross_profit)],
                ["المصروفات المسجلة", money_text(summary.expenses)],
                [
                    "صافي الربح",
                    money_text(summary.net_profit)
                    if summary.net_profit is not None
                    else "غير متاح — بيانات تكلفة ناقصة",
                ],
            ]
        else:
            values.append(["التكلفة ومجمل الربح وصافي الربح", "مخفية — تحتاج صلاحية عرض التكلفة"])
        values.append(["التحصيلات من العملاء", money_text(summary.collections)])
        for note in summary.notes:
            values.append(["ملاحظة", note])
        fill_table(self._tables["financial"].table, values)

    def _load_stock(self) -> None:
        ok, rows = attempt_value(
            self, lambda: self.container.reports.stock_report(self.actor, include_zero=False)
        )
        if not ok or rows is None:
            return
        fill_table(
            self._tables["stock"].table,
            [
                (
                    [
                        row.name,
                        qty_text(row.on_hand),
                        qty_text(row.sellable_on_hand),
                        qty_text(row.min_stock),
                        money_text(row.cost_wac),
                        money_text(row.stock_value),
                        money_text(row.retail_price),
                        money_text(row.retail_value),
                    ]
                    if self.actor.can(REPORTS_COST)
                    else [
                        row.name,
                        qty_text(row.on_hand),
                        qty_text(row.sellable_on_hand),
                        qty_text(row.min_stock),
                        money_text(row.retail_price),
                        money_text(row.retail_value),
                    ]
                )
                for row in rows
                if isinstance(row, StockReportRow)
            ],
        )

    def _load_low_stock(self) -> None:
        ok, rows = attempt_value(self, lambda: self.container.reports.low_stock_report(self.actor))
        if not ok or rows is None:
            return
        values = []
        for row in rows:
            assert isinstance(row, StockReportRow)
            shortage = row.min_stock - row.on_hand
            if shortage.amount < 0:
                shortage = Quantity.zero()
            values.append(
                [
                    row.name,
                    qty_text(row.on_hand),
                    qty_text(row.min_stock),
                    qty_text(shortage),
                    money_text(row.retail_price),
                ]
            )
        fill_table(self._tables["low"].table, values)

    def _load_expiry(self) -> None:
        ok, rows = attempt_value(
            self,
            lambda: self.container.reports.expiry_report(
                self.actor, days=self.expiry_days.value(), include_expired=True
            ),
        )
        if not ok or rows is None:
            return
        fill_table(
            self._tables["expiry"].table,
            [
                (
                    [
                        row.product_name,
                        row.batch_no,
                        row.expiry_date,
                        str(row.days_left),
                        qty_text(row.qty),
                        money_text(row.unit_cost),
                        status_text(row.status),
                    ]
                    if self.actor.can(REPORTS_COST)
                    else [
                        row.product_name,
                        row.batch_no,
                        row.expiry_date,
                        str(row.days_left),
                        qty_text(row.qty),
                        status_text(row.status),
                    ]
                )
                for row in rows
                if isinstance(row, ExpiryReportRow)
            ],
        )

    def _load_expenses(self, date_from: str, date_to: str) -> None:
        ok, rows = attempt_value(
            self,
            lambda: self.container.reports.expenses_report(
                self.actor, date_from=date_from, date_to=date_to
            ),
        )
        if not ok or rows is None:
            return
        fill_table(
            self._tables["expenses"].table,
            [
                [business_date, category, money_text(amount)]
                for business_date, category, amount in rows
            ],
        )

    def _load_cash(self, date_from: str, date_to: str) -> None:
        ok, rows = attempt_value(
            self,
            lambda: self.container.reports.cash_report(
                self.actor, date_from=date_from, date_to=date_to
            ),
        )
        if not ok or rows is None:
            return
        fill_table(
            self._tables["cash"].table,
            [
                [business_date, direction_text(direction), category, money_text(amount)]
                for business_date, direction, category, amount in rows
            ],
        )

    # ----------------------------------------------------------- daily report
    def _open_daily_report(self) -> None:
        DailyReportDialog(self.container, self).exec()

    def _export_daily_json(self) -> None:
        ok, report = attempt_value(
            self, lambda: self.container.reports.daily_report(self.actor)
        )
        if not ok or report is None:
            return
        suggested = f"branch-summary-{report.business_date}.json"
        target, _filter = QFileDialog.getSaveFileName(
            self, "تصدير ملخص الفرع (JSON)", suggested, "JSON (*.json)"
        )
        if not target:
            return
        path = Path(target)
        if path.suffix.lower() != ".json":
            path = path.with_suffix(".json")
        exported = attempt(self, lambda: export_branch_summary_file(path, report))
        if exported:
            self.notify(f"تم تصدير ملخص الفرع إلى: {path}")

    def _open_merge(self) -> None:
        MergeBranchReportsDialog(self.container, self).exec()

    # ---------------------------------------------------------------- export
    def _export(self) -> None:
        name = self._current_key()
        if name in self._dirty_tabs and self.can_view:
            self._load_key(name)
        report = self._tables.get(name)
        if report is None:
            return
        suggested = f"{name}-{self.date_from.iso()}_{self.date_to.iso()}.csv"
        target, _filter = QFileDialog.getSaveFileName(
            self, "تصدير تقرير CSV", suggested, "CSV (*.csv)"
        )
        if not target:
            return
        path = Path(target)
        if path.suffix.lower() != ".csv":
            path = path.with_suffix(".csv")
        try:
            with path.open("w", encoding="utf-8-sig", newline="") as handle:
                writer = csv.writer(handle)
                writer.writerow(report.headers)
                for row in range(report.table.rowCount()):
                    values: list[str] = []
                    for column in range(report.table.columnCount()):
                        item = report.table.item(row, column)
                        values.append(item.text() if item is not None else "")
                    writer.writerow(values)
        except OSError as exc:
            warning(self, "تصدير CSV", f"تعذر حفظ الملف: {exc}")
            return
        info(self, "تصدير CSV", f"تم تصدير التقرير إلى:\n{path}")

    def _current_key(self) -> str:
        index = self.tabs.currentIndex()
        return [
            "sales",
            "products",
            "financial",
            "stock",
            "low",
            "expiry",
            "expenses",
            "cash",
        ][index]


__all__ = ["ReportsPage"]
