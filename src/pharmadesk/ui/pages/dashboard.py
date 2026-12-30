"""Smart daily operations dashboard.

Every figure comes from :class:`DashboardService`; this module only formats and
arranges data.  Clickable cards emit ``navigate_requested`` so the main window
can open the owning screen with a concrete filter instead of duplicating
accounting logic here.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import timedelta

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QMouseEvent, QResizeEvent
from PySide6.QtWidgets import (
    QComboBox,
    QFormLayout,
    QFrame,
    QGridLayout,
    QLabel,
    QTableWidget,
    QVBoxLayout,
    QWidget,
)

from pharmadesk.application.dto import OperationsDashboard
from pharmadesk.application.permissions import REPORTS_COST, SALES_READ, SHIFT_OPEN
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.domain.money import Money
from pharmadesk.ui.formatting import (
    cash_category_text,
    direction_text,
    money_text,
    payment_text,
    percent_text,
    qty_text,
    receipt_method_text,
    receipt_source_text,
    status_text,
)
from pharmadesk.ui.pages.base import BasePage
from pharmadesk.ui.responsive import make_flow_bar
from pharmadesk.ui.theme import DANGER, MUTED, SUCCESS, WARNING
from pharmadesk.ui.widgets import (
    Card,
    FormDialog,
    MoneyEdit,
    PageHeader,
    SectionTitle,
    StatCard,
    attempt,
    attempt_value,
    configure_table,
    fill_table,
    ghost_button,
    primary_button,
)


class OpenShiftDialog(FormDialog):
    def __init__(self, container: AppContainer, parent: QWidget | None = None) -> None:
        super().__init__("فتح وردية", parent)
        self.container = container
        form = QFormLayout()
        self.opening = MoneyEdit()
        form.addRow("النقدية الافتتاحية", self.opening)
        self.form_host.addLayout(form)

    def on_accept(self) -> None:
        from PySide6.QtWidgets import QMessageBox

        if not attempt(
            self,
            lambda: self.container.cash.open_shift(
                self.container.require_actor(), opening_float=self.opening.money()
            ),
        ):
            return
        QMessageBox.information(self, "الوردية", "تم فتح الوردية بنجاح")
        self.accept()


class AlertCard(QFrame):
    """Compact, keyboard-visible card that opens the owning screen when clicked."""

    clicked = Signal()

    def __init__(self, title: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("Card")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._clickable = True
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(4)
        self.title = QLabel(title)
        self.title.setObjectName("StatTitle")
        self.title.setWordWrap(True)
        self.value = QLabel("—")
        self.value.setObjectName("StatValue")
        self.hint = QLabel("")
        self.hint.setObjectName("Muted")
        self.hint.setWordWrap(True)
        layout.addWidget(self.title)
        layout.addWidget(self.value)
        layout.addWidget(self.hint)
        self.setToolTip("اضغط لفتح الشاشة المرتبطة")

    def set_value(self, value: str, hint: str = "", color: str = "") -> None:
        self.value.setText(value)
        self.value.setStyleSheet(f"color: {color};" if color else "")
        self.hint.setText(hint)

    def set_clickable(self, clickable: bool) -> None:
        self._clickable = clickable
        self.setCursor(
            Qt.CursorShape.PointingHandCursor if clickable else Qt.CursorShape.ArrowCursor
        )
        self.setToolTip("اضغط لفتح الشاشة المرتبطة" if clickable else "")

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if self._clickable and event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
        super().mouseReleaseEvent(event)


class DashboardPage(BasePage):
    def __init__(self, container: AppContainer, parent: QWidget | None = None) -> None:
        super().__init__(container, parent)
        self._show_cost = self.actor.can(REPORTS_COST)
        self._warning_days = container.settings.get_int("expiry.warning_days", 90)
        self._stat_columns = 4
        self._alert_columns = 3
        self._account_columns = 3
        self._top_side_by_side = True
        self._dashboard: OperationsDashboard | None = None

        header = PageHeader(
            "لوحة التشغيل اليومية",
            "ما حدث اليوم، وما يحتاج إلى تدخل، وأين تذهب مباشرة",
        )
        self.period = QComboBox()
        self.period.addItem("اليوم", 0)
        self.period.addItem("آخر 7 أيام", 7)
        self.period.addItem("آخر 30 يومًا", 30)
        self.period.currentIndexChanged.connect(lambda _index: self.refresh())
        self.refresh_button = primary_button("تحديث")
        self.refresh_button.clicked.connect(self.refresh)
        self.open_shift_button = primary_button("فتح وردية")
        self.open_shift_button.clicked.connect(self._open_shift)
        header.add_action(self.period)
        header.add_action(self.refresh_button)
        header.add_action(self.open_shift_button)
        self.root.addWidget(header)

        self.action_label = QLabel("")
        self.action_label.setObjectName("ActionSummary")
        self.action_label.setWordWrap(True)
        self.action_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.root.addWidget(self.action_label)

        toolbar = make_flow_bar()
        self.updated_label = QLabel("لم يتم التحديث بعد")
        self.updated_label.setObjectName("Muted")
        self.updated_label.setWordWrap(True)
        self.period_label = QLabel("")
        self.period_label.setObjectName("Muted")
        self.period_label.setWordWrap(True)
        toolbar.addWidget(self.updated_label)
        toolbar.addStretch(1)
        toolbar.addWidget(self.period_label)
        self.root.addWidget(toolbar)

        self.shift_banner = QLabel("")
        self.shift_banner.setObjectName("WarningText")
        self.shift_banner.setWordWrap(True)
        self.root.addWidget(self.shift_banner)

        # ------------------------------------------------------------ today
        self.root.addWidget(SectionTitle("ملخص اليوم — المبيعات والتحصيل منفصلان"))
        self.sales_total = StatCard("مبيعات اليوم")
        self.sales_count = StatCard("عدد الفواتير")
        self.average_invoice = StatCard("متوسط الفاتورة")
        self.credit_sales = StatCard("مبيعات آجلة")
        self.credit_total = StatCard("متبقي الآجل")
        self.collected_total = StatCard("المقبوضات اليوم")
        self.expenses_total = StatCard("المصروفات المسجلة")
        self.net_cash = StatCard("صافي حركة الخزينة")
        self._stat_cards = [
            self.sales_total,
            self.sales_count,
            self.average_invoice,
            self.credit_sales,
            self.credit_total,
            self.collected_total,
            self.expenses_total,
            self.net_cash,
        ]
        for card in self._stat_cards:
            card.title.setWordWrap(True)
        self._stats_layout = QGridLayout()
        self._stats_layout.setSpacing(10)
        self.root.addLayout(self._stats_layout)
        self._place_cards(self._stats_layout, self._stat_cards, self._stat_columns)

        cash_card = Card()
        cash_card.body.addWidget(SectionTitle("حركة الخزينة اليوم"))
        self.cash_flow_label = QLabel("")
        self.cash_flow_label.setWordWrap(True)
        cash_card.body.addWidget(self.cash_flow_label)
        self.cash_table = QTableWidget()
        configure_table(self.cash_table, ["الاتجاه", "البند", "المبلغ"], stretch=(1,))
        self.cash_table.setMinimumHeight(150)
        self.cash_table.setMaximumHeight(220)
        cash_card.body.addWidget(self.cash_table)
        self.receipts_label = QLabel("")
        self.receipts_label.setObjectName("Muted")
        self.receipts_label.setWordWrap(True)
        cash_card.body.addWidget(self.receipts_label)
        self.receipts_table = QTableWidget()
        configure_table(self.receipts_table, ["المصدر", "الطريقة", "العدد", "المبلغ"], stretch=(0,))
        self.receipts_table.setMinimumHeight(120)
        self.receipts_table.setMaximumHeight(190)
        cash_card.body.addWidget(self.receipts_table)
        self.root.addWidget(cash_card)

        # ------------------------------------------------------------ stock
        self.root.addWidget(SectionTitle("تنبيهات المخزون — اضغط البطاقة لعرض القائمة المفلترة"))
        self.low_stock_alert = AlertCard("وصلت إلى حد إعادة الطلب")
        self.out_of_stock_alert = AlertCard("الرصيد القابل للبيع صفر")
        self.expiring_alert = AlertCard("تشغيلات قاربت على الانتهاء")
        self.expired_alert = AlertCard("تشغيلات منتهية")
        self.dormant_alert = AlertCard("أصناف راكدة بمخزون موجب")
        self._alert_cards = [
            self.low_stock_alert,
            self.out_of_stock_alert,
            self.expiring_alert,
            self.expired_alert,
            self.dormant_alert,
        ]
        self._alerts_layout = QGridLayout()
        self._alerts_layout.setSpacing(10)
        self.root.addLayout(self._alerts_layout)
        self._place_cards(self._alerts_layout, self._alert_cards, self._alert_columns)
        self.stock_note = QLabel("")
        self.stock_note.setObjectName("Muted")
        self.stock_note.setWordWrap(True)
        self.root.addWidget(self.stock_note)
        self.low_stock_alert.clicked.connect(
            lambda: self._navigate("products", {"stock_filter": "low"})
        )
        self.out_of_stock_alert.clicked.connect(
            lambda: self._navigate("products", {"stock_filter": "out"})
        )
        self.expiring_alert.clicked.connect(
            lambda: self._navigate("reports", {"tab": "expiry", "days": self._warning_days})
        )
        self.expired_alert.clicked.connect(lambda: self._navigate("reports", {"tab": "expiry"}))
        self.dormant_alert.clicked.connect(
            lambda: self._navigate("products", {"stock_filter": "dormant"})
        )

        reorder_card = Card()
        reorder_card.body.addWidget(SectionTitle("اقتراحات إعادة الطلب — مراجعة فقط"))
        self.reorder_table = QTableWidget()
        configure_table(
            self.reorder_table,
            [
                "الصنف",
                "المتاح للبيع",
                "حد الطلب",
                "متوسط البيع اليومي",
                "أيام التغطية",
                "الكمية المقترحة",
            ],
            stretch=(0,),
        )
        self.reorder_table.setMinimumHeight(170)
        self.reorder_table.setMaximumHeight(250)
        self.reorder_table.doubleClicked.connect(lambda _index: self._open_reorder_product())
        reorder_card.body.addWidget(self.reorder_table)
        self.reorder_note = QLabel("")
        self.reorder_note.setObjectName("Muted")
        self.reorder_note.setWordWrap(True)
        reorder_card.body.addWidget(self.reorder_note)
        reorder_row = make_flow_bar()
        self.purchases_button = ghost_button("فتح شاشة المشتريات")
        self.purchases_button.clicked.connect(lambda: self._navigate("purchases", None))
        self.planning_button = ghost_button("فتح تخطيط المشتريات")
        self.planning_button.clicked.connect(lambda: self._navigate("planning", None))
        reorder_row.addWidget(self.purchases_button)
        reorder_row.addWidget(self.planning_button)
        reorder_row.addStretch(1)
        reorder_card.body.addWidget(reorder_row)
        self.root.addWidget(reorder_card)

        # ------------------------------------------------------ top products
        self.root.addWidget(SectionTitle("أفضل الأصناف مبيعًا"))
        self.top_qty_card = Card()
        self.top_qty_card.body.addWidget(SectionTitle("بالكمية (صافي المرتجعات)"))
        self.top_qty_table = QTableWidget()
        configure_table(self.top_qty_table, ["الصنف", "الكمية"], stretch=(0,))
        self.top_qty_table.setMinimumHeight(180)
        self.top_qty_table.setMaximumHeight(260)
        self.top_qty_table.doubleClicked.connect(lambda _index: self._open_top_product("qty"))
        self.top_qty_card.body.addWidget(self.top_qty_table)

        self.top_value_card = Card()
        self.top_value_card.body.addWidget(SectionTitle("بالقيمة (صافي الإيراد)"))
        self.top_value_table = QTableWidget()
        value_headers = ["الصنف", "صافي الإيراد"]
        if self._show_cost:
            value_headers.append("مجمل الربح")
        configure_table(self.top_value_table, value_headers, stretch=(0,))
        self.top_value_table.setMinimumHeight(180)
        self.top_value_table.setMaximumHeight(260)
        self.top_value_table.doubleClicked.connect(lambda _index: self._open_top_product("value"))
        self.top_value_card.body.addWidget(self.top_value_table)
        self.top_layout = QGridLayout()
        self.top_layout.setSpacing(10)
        self.root.addLayout(self.top_layout)
        self._place_top_cards(True)

        # ----------------------------------------------------------- margin
        margin_card = Card()
        margin_card.body.addWidget(SectionTitle("هامش الربح للفترة المختارة"))
        self.margin_table = QTableWidget()
        configure_table(self.margin_table, ["البند", "القيمة"], stretch=(0,))
        self.margin_table.setMinimumHeight(190)
        self.margin_table.setMaximumHeight(280)
        margin_card.body.addWidget(self.margin_table)
        self.margin_note = QLabel("")
        self.margin_note.setObjectName("Muted")
        self.margin_note.setWordWrap(True)
        margin_card.body.addWidget(self.margin_note)
        self.root.addWidget(margin_card)

        # --------------------------------------------------------- accounts
        self.root.addWidget(SectionTitle("حسابات تحتاج متابعة"))
        self.customer_debt = AlertCard("مديونية العملاء")
        self.overdue = AlertCard("فواتير آجلة متأخرة")
        self.supplier_debt = AlertCard("مستحقات الموردين")
        self.draft_purchases = AlertCard("فواتير شراء مسودة")
        self.open_credit = AlertCard("فواتير آجلة مفتوحة")
        self.shift_card = AlertCard("حالة الوردية")
        self._account_cards = [
            self.customer_debt,
            self.overdue,
            self.supplier_debt,
            self.draft_purchases,
            self.open_credit,
            self.shift_card,
        ]
        self._accounts_layout = QGridLayout()
        self._accounts_layout.setSpacing(10)
        self.root.addLayout(self._accounts_layout)
        self._place_cards(self._accounts_layout, self._account_cards, self._account_columns)
        self.customer_debt.clicked.connect(lambda: self._navigate("customers", None))
        self.overdue.clicked.connect(lambda: self._navigate("customers", "aging"))
        self.open_credit.clicked.connect(lambda: self._navigate("customers", None))
        self.supplier_debt.clicked.connect(lambda: self._navigate("suppliers", None))
        self.draft_purchases.clicked.connect(lambda: self._navigate("purchases", None))
        self.shift_card.clicked.connect(lambda: self._navigate("cash", None))

        overdue_card = Card()
        overdue_card.body.addWidget(SectionTitle("أقدم الفواتير الآجلة غير المسددة"))
        self.overdue_table = QTableWidget()
        configure_table(
            self.overdue_table,
            ["العميل", "المستحق", "عمر أقدم فاتورة (يوم)"],
            stretch=(0,),
        )
        self.overdue_table.setMinimumHeight(140)
        self.overdue_table.setMaximumHeight(220)
        self.overdue_table.doubleClicked.connect(lambda _index: self._open_overdue_customer())
        overdue_card.body.addWidget(self.overdue_table)
        self.root.addWidget(overdue_card)

        # ---------------------------------------------------------- recent
        recent_card = Card()
        recent_card.body.addWidget(SectionTitle("أحدث الفواتير"))
        self.recent = QTableWidget()
        configure_table(
            self.recent,
            [
                "رقم الفاتورة",
                "التاريخ",
                "العميل",
                "الكاشير",
                "النوع",
                "الإجمالي",
                "المتبقي",
                "الحالة",
            ],
            stretch=(2,),
        )
        self.recent.setMinimumHeight(180)
        self.recent.setMaximumHeight(280)
        recent_card.body.addWidget(self.recent)
        self.root.addWidget(recent_card)

        self.notes_label = QLabel("")
        self.notes_label.setObjectName("Muted")
        self.notes_label.setWordWrap(True)
        self.root.addWidget(self.notes_label)

    # --------------------------------------------------------------- refresh
    def refresh(self) -> None:
        date_from, date_to = self._period_dates()
        ok, data = attempt_value(
            self,
            lambda: self.container.dashboard.operations(
                self.actor, date_from=date_from, date_to=date_to
            ),
        )
        if ok and isinstance(data, OperationsDashboard):
            self._apply(data)
        self._load_recent()
        self.open_shift_button.setVisible(self.actor.can(SHIFT_OPEN))

    def _period_dates(self) -> tuple[str, str]:
        days = int(self.period.currentData() or 0)
        today = self.container.clock.today()
        start = today if days <= 0 else today - timedelta(days=days - 1)
        return start.isoformat(), today.isoformat()

    def _apply(self, data: OperationsDashboard) -> None:
        self._dashboard = data
        self._warning_days = data.stock.warning_days
        self.period_label.setText(f"الفترة: {data.period_from} إلى {data.period_to}")
        self.updated_label.setText(
            f"آخر تحديث: {data.generated_at} — تاريخ العمل: {data.business_date}"
        )
        self._apply_daily(data)
        self._apply_stock(data)
        self._apply_reorder(data)
        self._apply_top(data)
        self._apply_margin(data)
        self._apply_accounts(data)
        self._apply_action_summary(data)
        self.notes_label.setText(" • ".join(data.notes))

    def _apply_action_summary(self, data: OperationsDashboard) -> None:
        """One ordered line that answers: what needs a human action now?"""
        stock = data.stock
        accounts = data.accounts
        parts: list[str] = []
        if stock.expired_count:
            parts.append(f"{stock.expired_count} تشغيلة منتهية تحتاج عزلاً أو إعدامًا")
        if stock.out_of_stock_count:
            parts.append(f"{stock.out_of_stock_count} صنفًا نفد مخزونه")
        if stock.low_stock_count:
            parts.append(f"{stock.low_stock_count} صنفًا وصل حد الطلب")
        if stock.expiring_count:
            parts.append(f"{stock.expiring_count} تشغيلة قاربت الانتهاء")
        if stock.dormant_count:
            parts.append(f"{stock.dormant_count} صنفًا راكدًا")
        if accounts.overdue_count:
            parts.append(f"{accounts.overdue_count} فاتورة آجلة متأخرة")
        if accounts.draft_purchase_count:
            parts.append(f"{accounts.draft_purchase_count} مسودة شراء مفتوحة")
        if data.reorder:
            parts.append(f"{len(data.reorder)} اقتراح إعادة طلب")
        if parts:
            self.action_label.setText("يتطلب إجراء: " + " • ".join(parts))
            urgent = bool(stock.expired_count or stock.out_of_stock_count)
            self.action_label.setStyleSheet(
                f"color: {DANGER if urgent else WARNING}; "
                "background: #fff7ed; border: 1px solid #fed7aa; "
                "border-radius: 8px; padding: 8px 12px; font-weight: 700;"
            )
        else:
            self.action_label.setText("لا توجد تنبيهات تشغيلية عاجلة الآن.")
            self.action_label.setStyleSheet(f"color: {SUCCESS}; font-weight: 600;")

    def _apply_daily(self, data: OperationsDashboard) -> None:
        daily = data.daily
        self.sales_total.set_value(money_text(daily.sales_total), SUCCESS)
        self.sales_count.set_value(str(daily.sales_count))
        self.average_invoice.set_value(money_text(daily.average_invoice))
        self.credit_sales.set_value(
            money_text(daily.credit_sales_total),
            WARNING if daily.credit_sales_total.amount else "",
        )
        self.credit_total.set_value(
            money_text(daily.credit_due_total),
            WARNING if daily.credit_due_total.amount else "",
        )
        self.collected_total.set_value(money_text(daily.collected_total))
        self.expenses_total.set_value(
            money_text(daily.expenses_total),
            DANGER if daily.expenses_total.amount else "",
        )
        self.net_cash.set_value(
            money_text(daily.net_cash_total),
            SUCCESS if daily.net_cash_total.amount >= 0 else DANGER,
        )
        self.cash_flow_label.setText(
            f"داخل الخزينة: {money_text(daily.cash_in_total)}  |  "
            f"خارج الخزينة: {money_text(daily.cash_out_total)}  |  "
            f"الصافي: {money_text(daily.net_cash_total)}  |  "
            f"المصروفات: {money_text(daily.expenses_total)}  |  "
            f"المرتجعات: {money_text(daily.returns_total)}  |  "
            f"التحصيل: {money_text(daily.collected_total)}"
        )
        cash_rows = [
            [
                direction_text(row.direction),
                cash_category_text(row.category),
                money_text(row.amount),
            ]
            for row in daily.cash_categories
            if row.amount.amount
        ]
        fill_table(self.cash_table, cash_rows)
        receipts_rows = [
            [
                receipt_source_text(row.source),
                receipt_method_text(row.method),
                str(row.count),
                money_text(row.amount),
            ]
            for row in daily.receipts
            if row.amount.amount
        ]
        fill_table(self.receipts_table, receipts_rows)
        self.receipts_label.setText(
            "طرق التحصيل المسجلة: "
            + (
                "، ".join(sorted({receipt_method_text(row.method) for row in daily.receipts}))
                or "لا يوجد تحصيل اليوم"
            )
        )
        if daily.shift_id is not None:
            self.shift_banner.setObjectName("SuccessText")
            self.shift_banner.setText(
                f"الوردية مفتوحة — {daily.shift_user} — المتوقع في الخزينة: "
                f"{money_text(daily.shift_expected_cash or daily.cash_in_total)}"
            )
            self.shift_banner.setStyleSheet(f"color: {SUCCESS}; font-weight: 600;")
            self.open_shift_button.setVisible(False)
        else:
            self.shift_banner.setObjectName("WarningText")
            self.shift_banner.setText("لا توجد وردية مفتوحة. افتح وردية قبل البيع أو التحصيل.")
            self.shift_banner.setStyleSheet(f"color: {WARNING}; font-weight: 600;")
            self.open_shift_button.setVisible(self.actor.can(SHIFT_OPEN))
        self.shift_banner.setVisible(True)

    def _apply_stock(self, data: OperationsDashboard) -> None:
        stock = data.stock
        self.low_stock_alert.set_value(
            str(stock.low_stock_count),
            f"تعريف: رصيد قابل للبيع ≤ حد الطلب المسجل ({stock.warning_days} يوم للصلاحية)",
            WARNING if stock.low_stock_count else "",
        )
        self.out_of_stock_alert.set_value(
            str(stock.out_of_stock_count),
            "تعريف: لا توجد أي تشغيلة نشطة صالحة برصيد موجب",
            WARNING if stock.out_of_stock_count else "",
        )
        self.expiring_alert.set_value(
            str(stock.expiring_count),
            f"تعريف: تنتهي خلال {stock.warning_days} يومًا مع رصيد موجب وغير مشطوبة",
            WARNING if stock.expiring_count else "",
        )
        self.expired_alert.set_value(
            str(stock.expired_count),
            "تعريف: تاريخ الصلاحية قبل اليوم مع رصيد موجب وغير مشطوبة",
            DANGER if stock.expired_count else "",
        )
        if stock.dormant_available:
            self.dormant_alert.set_value(
                str(stock.dormant_count),
                f"تعريف: بلا بيع مرحّل خلال {stock.dormant_days} يومًا مع مخزون موجب",
                WARNING if stock.dormant_count else "",
            )
            self.dormant_alert.set_clickable(True)
        else:
            self.dormant_alert.set_value("—", stock.dormant_note)
            self.dormant_alert.set_clickable(False)
        self.stock_note.setText(
            "حد إعادة الطلب يُقرأ من بيانات الصنف فقط؛ الأصناف بلا حد مسجل لا تُدرج "
            "في قائمة النواقص. الأصناف يمكن أن تظهر في أكثر من تنبيه إذا تحققت أكثر من حالة."
        )
        self.low_stock_alert.setToolTip("يفتح شاشة الأصناف مفلترة على: رصيد قابل للبيع ≤ حد الطلب")
        self.out_of_stock_alert.setToolTip("يفتح شاشة الأصناف مفلترة على: الرصيد القابل للبيع صفر")
        self.expiring_alert.setToolTip("يفتح تقرير الصلاحية بنفس أفق التنبيه")
        self.expired_alert.setToolTip("يفتح تقرير الصلاحية بما فيه التشغيلات المنتهية")
        self.dormant_alert.setToolTip("يفتح شاشة الأصناف مفلترة على الأصناف الراكدة")

    def _apply_reorder(self, data: OperationsDashboard) -> None:
        rows = [
            [
                item.name,
                qty_text(item.sellable),
                qty_text(item.min_stock),
                qty_text(item.avg_daily_sales),
                "—" if item.days_cover is None else f"{item.days_cover:.1f}",
                qty_text(item.suggested_qty),
            ]
            for item in data.reorder
        ]
        if not rows:
            rows = [["لا توجد أصناف عند حد إعادة الطلب المسجل", "", "", "", "", ""]]
        fill_table(self.reorder_table, rows)
        self.reorder_note.setText(data.reorder_note)
        self.purchases_button.setVisible(self._can_open("purchases"))
        self.planning_button.setVisible(self._can_open("planning"))

    def _apply_top(self, data: OperationsDashboard) -> None:
        qty_rows = [[item.name, qty_text(item.qty_base)] for item in data.top_by_qty]
        if not qty_rows:
            qty_rows = [["لا توجد مبيعات في الفترة المختارة", ""]]
        fill_table(self.top_qty_table, qty_rows)
        value_rows = [
            [item.name, money_text(item.revenue)]
            + ([money_text(item.profit)] if self._show_cost and item.profit is not None else [])
            for item in data.top_by_value
        ]
        if not value_rows:
            value_rows = [["لا توجد مبيعات في الفترة المختارة", ""]]
        fill_table(self.top_value_table, value_rows)

    def _apply_margin(self, data: OperationsDashboard) -> None:
        margin = data.margin
        rows: list[list[str]] = [
            ["صافي المبيعات بعد المرتجعات", money_text(margin.net_sales_after_returns)],
        ]
        if margin.cost_available:
            cogs = margin.cogs_net if margin.cogs_net is not None else Money.zero()
            gross = margin.gross_profit if margin.gross_profit is not None else Money.zero()
            rows += [
                ["تكلفة المبيعات الصافية", money_text(cogs)],
                ["مجمل الربح (وليس صافي ربح)", money_text(gross)],
                [
                    "نسبة مجمل الربح",
                    percent_text(margin.margin_percent)
                    if margin.margin_percent is not None
                    else "—",
                ],
                ["المصروفات المسجلة", money_text(margin.expenses)],
                [
                    "صافي الربح",
                    money_text(margin.net_profit)
                    if margin.net_profit is not None
                    else "غير متاح — بيانات تكلفة ناقصة",
                ],
            ]
            self.margin_note.setText(
                "الهامش محسوب بعد الخصومات والمرتجعات وبتكلفة البضاعة المسجلة تاريخيًا. "
                "المصروفات تُخصم في صافي الربح فقط."
            )
        else:
            rows.append(["هامش الربح والتكلفة", "غير متاح — تحتاج صلاحية عرض تكلفة التقارير"])
            self.margin_note.setText(
                "لا تُعرض التكلفة أو مجمل الربح أو نسبته لهذا المستخدم. "
                "الحماية مطبقة في طبقة الخدمة، وليست إخفاءً بصريًا فقط."
            )
        for note in margin.notes:
            rows.append(["ملاحظة", note])
        fill_table(self.margin_table, rows)

    def _apply_accounts(self, data: OperationsDashboard) -> None:
        accounts = data.accounts
        if accounts.customer_debt_total is None:
            self.customer_debt.set_value("غير متاح", "تحتاج صلاحية عرض العملاء", MUTED)
            self.customer_debt.set_clickable(False)
        else:
            self.customer_debt.set_value(
                money_text(accounts.customer_debt_total),
                f"{accounts.customer_debt_count or 0} عميل برصيد مدين",
                WARNING if accounts.customer_debt_total.amount else "",
            )
            self.customer_debt.set_clickable(True)
        if accounts.overdue_total is None:
            self.overdue.set_value("غير متاح", "تحتاج صلاحية عرض العملاء", MUTED)
            self.overdue.set_clickable(False)
        else:
            self.overdue.set_value(
                money_text(accounts.overdue_total),
                f"{accounts.overdue_count or 0} فاتورة أقدم من 30 يومًا",
                DANGER if accounts.overdue_total.amount else "",
            )
            self.overdue.set_clickable(True)
        if accounts.supplier_debt_total is None:
            self.supplier_debt.set_value("غير متاح", "تحتاج صلاحية عرض المشتريات", MUTED)
            self.supplier_debt.set_clickable(False)
        else:
            self.supplier_debt.set_value(
                money_text(accounts.supplier_debt_total),
                f"{accounts.supplier_debt_count or 0} مورد برصيد مستحق",
            )
            self.supplier_debt.set_clickable(True)
        if accounts.draft_purchase_count is None:
            self.draft_purchases.set_value("غير متاح", "تحتاج صلاحية عرض المشتريات", MUTED)
            self.draft_purchases.set_clickable(False)
        else:
            self.draft_purchases.set_value(
                str(accounts.draft_purchase_count),
                "فاتورة شراء مسودة تحتاج ترحيلًا أو مراجعة",
                WARNING if accounts.draft_purchase_count else "",
            )
            self.draft_purchases.set_clickable(True)
        if accounts.open_credit_total is None:
            self.open_credit.set_value("غير متاح", "تحتاج صلاحية عرض العملاء", MUTED)
            self.open_credit.set_clickable(False)
        else:
            self.open_credit.set_value(
                money_text(accounts.open_credit_total),
                f"{accounts.open_credit_count or 0} فاتورة آجلة مفتوحة",
                WARNING if accounts.open_credit_total.amount else "",
            )
            self.open_credit.set_clickable(True)
        if accounts.shift_open:
            self.shift_card.set_value(
                "مفتوحة",
                f"المتوقع: {money_text(accounts.shift_expected_cash or data.daily.cash_in_total)}",
                SUCCESS,
            )
        else:
            self.shift_card.set_value("مغلقة", "افتح وردية قبل البيع أو التحصيل", WARNING)
        self.shift_card.set_clickable(True)

        overdue_rows = [
            [
                row.customer_name,
                money_text(row.due_total),
                str(row.days_overdue),
            ]
            for row in accounts.overdue_customers
        ]
        if not overdue_rows:
            overdue_rows = [["لا توجد فواتير آجلة أقدم من 30 يومًا", "", ""]]
        fill_table(self.overdue_table, overdue_rows)

    def _load_recent(self) -> None:
        if not self.actor.can(SALES_READ):
            fill_table(self.recent, [])
            return
        ok, sales = attempt_value(
            self, lambda: self.container.sales.list_sales(actor=self.actor, limit=8)
        )
        if not ok or sales is None:
            return
        rows = [
            [
                sale.doc_no,
                sale.business_date,
                sale.customer_name or "عميل نقدي",
                sale.cashier_name,
                payment_text(sale.type),
                money_text(sale.total),
                money_text(sale.due_total),
                status_text(sale.status),
            ]
            for sale in sales
        ]
        fill_table(self.recent, rows)

    # ----------------------------------------------------------- navigation
    def _can_open(self, key: str) -> bool:
        window = self.window()
        available = getattr(window, "available_pages", None)
        if callable(available):
            return key in available()
        return True

    def _navigate(self, key: str, payload: object) -> None:
        if not self._can_open(key):
            self.notify("هذه الشاشة غير متاحة لصلاحيات المستخدم الحالي.")
            return
        self.navigate_requested.emit(key, payload)

    def _open_reorder_product(self) -> None:
        row = self.reorder_table.currentRow()
        if row < 0:
            return
        item = self.reorder_table.item(row, 0)
        if item is not None and item.text() and not item.text().startswith("لا توجد"):
            self._navigate("products", {"text": item.text()})

    def _open_top_product(self, table_key: str) -> None:
        table = self.top_qty_table if table_key == "qty" else self.top_value_table
        row = table.currentRow()
        if row < 0:
            return
        item = table.item(row, 0)
        if item is not None and item.text() and not item.text().startswith("لا توجد"):
            self._navigate("products", {"text": item.text()})

    def _open_overdue_customer(self) -> None:
        row = self.overdue_table.currentRow()
        if row < 0:
            return
        item = self.overdue_table.item(row, 0)
        if item is not None and item.text() and not item.text().startswith("لا توجد"):
            self._navigate("customers", {"text": item.text()})

    def _open_shift(self) -> None:
        dialog = OpenShiftDialog(self.container, self)
        if dialog.exec():
            self.refresh()

    def handle_scan(self, code: str) -> bool:
        return False

    # ------------------------------------------------------------ responsive
    @staticmethod
    def _columns_for_width(width: int) -> int:
        if width >= 1080:
            return 4
        if width >= 820:
            return 3
        if width >= 560:
            return 2
        return 1

    @staticmethod
    def _place_cards(layout: QGridLayout, cards: Sequence[QWidget], columns: int) -> None:
        while layout.count():
            layout.takeAt(0)
        for index, card in enumerate(cards):
            layout.addWidget(card, index // columns, index % columns)

    def _reflow(self, layout: QGridLayout, cards: Sequence[QWidget], columns: int) -> None:
        self._place_cards(layout, cards, columns)

    def _place_top_cards(self, side_by_side: bool) -> None:
        while self.top_layout.count():
            self.top_layout.takeAt(0)
        if side_by_side:
            self.top_layout.addWidget(self.top_qty_card, 0, 0)
            self.top_layout.addWidget(self.top_value_card, 0, 1)
        else:
            self.top_layout.addWidget(self.top_qty_card, 0, 0)
            self.top_layout.addWidget(self.top_value_card, 1, 0)

    def _reflow_top(self, side_by_side: bool) -> None:
        if side_by_side == self._top_side_by_side:
            return
        self._top_side_by_side = side_by_side
        self._place_top_cards(side_by_side)

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        if not hasattr(self, "_stat_cards"):
            return
        width = self.width()
        columns = self._columns_for_width(width)
        if columns != self._stat_columns:
            self._stat_columns = columns
            self._reflow(self._stats_layout, self._stat_cards, columns)
        alert_columns = max(1, min(columns, 3))
        if alert_columns != self._alert_columns:
            self._alert_columns = alert_columns
            self._reflow(self._alerts_layout, self._alert_cards, alert_columns)
        account_columns = max(1, min(columns, 3))
        if account_columns != self._account_columns:
            self._account_columns = account_columns
            self._reflow(self._accounts_layout, self._account_cards, account_columns)
        self._reflow_top(width >= 900)


__all__ = ["DashboardPage", "OpenShiftDialog"]
