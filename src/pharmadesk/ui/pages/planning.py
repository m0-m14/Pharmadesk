"""Purchase planning screen: smart replenishment suggestions and drafts.

The screen is intentionally a thin view over :class:`ReplenishmentService`.
It never computes a reorder point or a suggested quantity; it only formats the
service result, lets the buyer override a quantity deliberately, and then asks
the service to create a non-posted draft.
"""

from __future__ import annotations

from PySide6.QtCore import QModelIndex
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QTableWidget,
    QWidget,
)

from pharmadesk.application.dto import (
    ReplenishmentDraftLine,
    ReplenishmentDraftResult,
    ReplenishmentPlan,
    ReplenishmentSuggestion,
    SupplierOfferComparison,
)
from pharmadesk.application.permissions import PURCHASES_POST, REPORTS_COST
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.domain.quantity import Quantity
from pharmadesk.ui.formatting import (
    cost_source_text,
    discount_bp_text,
    money_text,
    offer_source_text,
    priority_text,
    qty_text,
    supplier_offer_text,
    unit_money_text,
)
from pharmadesk.ui.pages.base import BasePage
from pharmadesk.ui.responsive import make_flow_bar, set_expanding
from pharmadesk.ui.theme import DANGER, MUTED, WARNING
from pharmadesk.ui.widgets import (
    Card,
    FormDialog,
    PageHeader,
    QuantityEdit,
    StatCard,
    attempt_value,
    configure_table,
    fill_table,
    ghost_button,
    info,
    primary_button,
    warning,
)


class PlanningQuantityDialog(FormDialog):
    """Deliberate manual override of the suggested purchase quantity."""

    def __init__(
        self,
        row: ReplenishmentSuggestion,
        current: Quantity,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(f"تعديل كمية — {row.name}", parent)
        self.quantity: Quantity | None = None
        form = QFormLayout()
        form.addRow(
            "المتاح القابل للبيع",
            QLabel(f"{qty_text(row.sellable_base)} {row.base_unit_name}"),
        )
        form.addRow(
            "حد إعادة الطلب",
            QLabel(f"{qty_text(row.min_stock_base)} {row.base_unit_name}"),
        )
        form.addRow(
            "مسودات الشراء المفتوحة",
            QLabel(f"{qty_text(row.open_draft_base)} {row.base_unit_name}"),
        )
        form.addRow(
            "الاقتراح المحسوب",
            QLabel(f"{qty_text(row.suggested_qty_units)} {row.purchase_unit_name or 'وحدة'}"),
        )
        form.addRow(
            "وحدة الشراء",
            QLabel(f"{row.purchase_unit_name or '—'} (معامل {qty_text(row.factor_to_base)})"),
        )
        self.qty = QuantityEdit()
        self.qty.set_quantity(current)
        form.addRow("الكمية المطلوبة بوحدة الشراء", self.qty)
        self.form_host.addLayout(form)
        self.qty.setFocus()

    def on_accept(self) -> None:
        try:
            quantity = self.qty.quantity()
        except Exception as exc:
            warning(self, "كمية الشراء", str(exc))
            return
        if quantity <= Quantity.zero():
            warning(self, "كمية الشراء", "الكمية يجب أن تكون أكبر من صفر")
            return
        self.quantity = quantity
        self.accept()


class CreatePlanningDraftDialog(FormDialog):
    """Select a supplier and create one draft from the selected plan rows."""

    def __init__(
        self,
        container: AppContainer,
        rows: list[ReplenishmentSuggestion],
        quantities: dict[int, Quantity],
        default_supplier_id: int | None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__("إنشاء مسودة شراء", parent)
        self.container = container
        self.rows = rows
        self.quantities = quantities
        self.draft_result: ReplenishmentDraftResult | None = None
        self.setMinimumWidth(520)
        self.resize(820, 560)

        form = QFormLayout()
        self.supplier = QComboBox()
        ok, options = attempt_value(
            self,
            lambda: container.replenishment.supplier_options(container.require_actor()),
        )
        if ok and options is not None:
            for option in options:
                self.supplier.addItem(option.name, option.id)
        if default_supplier_id is not None:
            index = self.supplier.findData(default_supplier_id)
            if index >= 0:
                self.supplier.setCurrentIndex(index)
        self.notes = QLineEdit()
        self.notes.setPlaceholderText("ملاحظات اختيارية تظهر في مسودة الشراء")
        form.addRow("المورد *", self.supplier)
        form.addRow("ملاحظات", self.notes)
        self.form_host.addLayout(form)

        self.table = QTableWidget()
        configure_table(
            self.table,
            ["الصنف", "الكمية", "وحدة الشراء", "المتاح", "حد الطلب", "سبب الاقتراح"],
            stretch=(0, 5),
        )
        self.form_host.addWidget(self.table, 1)
        self._render()

    def _render(self) -> None:
        rows = []
        for row in self.rows:
            quantity = self.quantities.get(row.product_id, row.suggested_qty_units)
            rows.append(
                [
                    row.name,
                    qty_text(quantity),
                    row.purchase_unit_name or "—",
                    f"{qty_text(row.sellable_base)} {row.base_unit_name}",
                    f"{qty_text(row.min_stock_base)} {row.base_unit_name}",
                    row.reason,
                ]
            )
        fill_table(self.table, rows)

    def on_accept(self) -> None:
        if self.supplier.currentData() is None:
            warning(self, "مسودة الشراء", "اختر المورد")
            return
        lines: list[ReplenishmentDraftLine] = []
        for row in self.rows:
            quantity = self.quantities.get(row.product_id, row.suggested_qty_units)
            if quantity <= Quantity.zero():
                warning(
                    self,
                    "مسودة الشراء",
                    f"حدد كمية يدويًا للصنف «{row.name}» قبل إنشاء المسودة",
                )
                return
            if row.purchase_unit_id <= 0:
                warning(
                    self,
                    "مسودة الشراء",
                    f"الصنف «{row.name}» لا يملك وحدة شراء معرفة",
                )
                return
            lines.append(
                ReplenishmentDraftLine(
                    product_id=row.product_id,
                    unit_id=row.purchase_unit_id,
                    qty_units=quantity,
                )
            )
        ok, result = attempt_value(
            self,
            lambda: self.container.replenishment.create_draft(
                self.container.require_actor(),
                supplier_id=int(self.supplier.currentData()),
                lines=lines,
                notes=self.notes.text(),
            ),
        )
        if ok and result is not None:
            self.draft_result = result
            self.accept()


class SupplierComparisonDialog(FormDialog):
    """Read-only comparison of all recorded supplier offers for one product.

    Offers are listed highest discount first.  The acquisition-cost column is
    shown only to actors holding ``REPORTS_COST`` (the service already masks
    the cost fields for everyone else).  The first row is highlighted as the
    recommended supplier.
    """

    def __init__(
        self,
        container: AppContainer,
        product_id: int,
        product_name: str = "",
        parent: QWidget | None = None,
    ) -> None:
        title = (
            f"مقارنة عروض الموردين — {product_name}"
            if product_name
            else "مقارنة عروض الموردين"
        )
        super().__init__(title, parent)
        self.container = container
        self.product_id = product_id
        self.product_name = product_name
        self.comparison: SupplierOfferComparison | None = None
        self.show_cost = container.require_actor().can(REPORTS_COST)
        self.resize(940, 540)

        self.summary = QLabel("")
        self.summary.setObjectName("Muted")
        self.summary.setWordWrap(True)
        self.form_host.addWidget(self.summary)

        self._headers = ["الترتيب", "المورد", "أفضل خصم", "آخر خصم"]
        if self.show_cost:
            self._headers.append("أقل تكلفة شراء")
        self._headers.extend(["آخر شراء", "المصدر", "ملاحظات"])
        self.table = QTableWidget()
        configure_table(
            self.table,
            self._headers,
            stretch=(self._headers.index("المورد"), len(self._headers) - 1),
        )
        self.form_host.addWidget(self.table, 1)
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setText("إغلاق")
        self.buttons.button(QDialogButtonBox.StandardButton.Cancel).setVisible(False)
        self._load()

    def _load(self) -> None:
        ok, comparison = attempt_value(
            self,
            lambda: self.container.purchasing.compare_product_offers(
                self.container.require_actor(),
                self.product_id,
            ),
        )
        if ok and isinstance(comparison, SupplierOfferComparison):
            self.comparison = comparison
            self.product_name = comparison.product_name
        self._render()

    def _render(self) -> None:
        comparison = self.comparison
        if comparison is None:
            self.summary.setText("تعذر تحميل عروض الموردين لهذا الصنف.")
            self.table.setRowCount(0)
            return
        if not comparison.offers:
            self.summary.setText(
                f"{comparison.product_name}: لا توجد عروض أسعار مسجلة من الموردين بعد."
            )
            self.table.setRowCount(0)
            return
        best = comparison.offers[0]
        self.summary.setText(
            f"{comparison.product_name} ({comparison.base_unit_name}) — "
            f"عدد الموردين: {len(comparison.offers)} | "
            f"الأفضل: {supplier_offer_text(best.supplier_name, best.best_discount_bp)}"
        )
        rows: list[list[str]] = []
        for rank, offer in enumerate(comparison.offers, start=1):
            values = [
                str(rank),
                offer.supplier_name,
                discount_bp_text(offer.best_discount_bp),
                discount_bp_text(offer.last_discount_bp),
            ]
            if self.show_cost:
                cost_text = (
                    f"{unit_money_text(offer.lowest_unit_cost_base)} "
                    f"لكل {comparison.base_unit_name}"
                    if offer.lowest_unit_cost_base is not None
                    else "—"
                )
                values.append(cost_text)
            values.extend(
                [
                    offer.last_purchase_date or "—",
                    offer_source_text(offer.source),
                    offer.notes or "—",
                ]
            )
            rows.append(values)
        fill_table(self.table, rows)
        for column in range(self.table.columnCount()):
            item = self.table.item(0, column)
            if item is not None:
                item.setForeground(QColor("#15803d"))
                font = item.font()
                font.setBold(True)
                item.setFont(font)


class PlanningPage(BasePage):
    def __init__(self, container: AppContainer, parent: QWidget | None = None) -> None:
        super().__init__(container, parent)
        self._plan: ReplenishmentPlan | None = None
        self._rows: list[ReplenishmentSuggestion] = []
        self._overrides: dict[int, Quantity] = {}
        self._filters_loaded = False
        self._last_comparison_dialog: SupplierComparisonDialog | None = None
        self.show_cost = self.actor.can(REPORTS_COST)

        header = PageHeader(
            "تخطيط المشتريات",
            "اقتراحات إعادة الطلب من المخزون القابل للبيع والحدود المسجلة",
        )
        self.create_button = primary_button("إنشاء مسودة شراء")
        self.create_button.clicked.connect(self._create_draft)
        self.edit_button = ghost_button("تعديل الكمية")
        self.edit_button.clicked.connect(self._edit_quantity)
        self.group_button = ghost_button("تجميع حسب المورد الأفضل")
        self.group_button.clicked.connect(self._group_by_best_supplier)
        refresh_button = ghost_button("تحديث")
        refresh_button.clicked.connect(self.refresh)
        for button in (
            self.create_button,
            self.edit_button,
            self.group_button,
            refresh_button,
        ):
            header.add_action(button)
        self.root.addWidget(header)

        toolbar = make_flow_bar()
        self.search = QLineEdit()
        self.search.setProperty("scanner_passthrough", True)
        self.search.setPlaceholderText("ابحث باسم الصنف أو المادة العلمية أو الكود")
        self.search.setMinimumWidth(220)
        set_expanding(self.search)
        self.search.returnPressed.connect(self.refresh)
        self.supplier_filter = QComboBox()
        self.supplier_filter.currentIndexChanged.connect(self._filter_changed)
        self.category_filter = QComboBox()
        self.category_filter.currentIndexChanged.connect(self._filter_changed)
        self.priority_filter = QComboBox()
        self.priority_filter.addItem("كل الأولويات", None)
        self.priority_filter.addItem("نافد", "out")
        self.priority_filter.addItem("تحت الحد", "low")
        self.priority_filter.addItem("يحتاج مراجعة", "review")
        self.priority_filter.currentIndexChanged.connect(self._filter_changed)
        search_button = primary_button("بحث")
        search_button.clicked.connect(self.refresh)
        toolbar.addWidget(self.search, 1)
        toolbar.addWidget(QLabel("المورد (آخر شراء)"))
        toolbar.addWidget(self.supplier_filter)
        toolbar.addWidget(QLabel("الفئة"))
        toolbar.addWidget(self.category_filter)
        toolbar.addWidget(QLabel("الأولوية"))
        toolbar.addWidget(self.priority_filter)
        toolbar.addWidget(search_button)
        self.root.addWidget(toolbar)

        cards = QHBoxLayout()
        self.total_card = StatCard("أصناف تحتاج شراء")
        self.out_card = StatCard("نافد")
        self.low_card = StatCard("تحت الحد")
        self.review_card = StatCard("تحتاج مراجعة")
        for card in (self.total_card, self.out_card, self.low_card, self.review_card):
            cards.addWidget(card)
        self.root.addLayout(cards)

        self.note = QLabel("")
        self.note.setObjectName("Muted")
        self.note.setWordWrap(True)
        self.root.addWidget(self.note)

        table_card = Card()
        self._headers = [
            "الأولوية",
            "الصنف",
            "الفئة",
            "المتاح",
            "مسودات مفتوحة",
            "حد الطلب",
            "الاقتراح",
            "متوسط البيع/يوم",
            "تغطية (يوم)",
            "مدة التوريد",
            "أقرب صلاحية",
            "آخر مورد",
            "أفضل مورد (الخصم)",
        ]
        self._offer_column = self._headers.index("أفضل مورد (الخصم)")
        if self.show_cost:
            self._headers.append("التكلفة التقديرية")
        self._headers.append("سبب الاقتراح")
        self.table = QTableWidget()
        configure_table(
            self.table,
            self._headers,
            stretch=(1, len(self._headers) - 1),
        )
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setMinimumHeight(330)
        self.table.cellClicked.connect(self._cell_clicked)
        self.table.cellDoubleClicked.connect(self._cell_double_clicked)
        table_card.body.addWidget(self.table)
        self.root.addWidget(table_card, 1)

        can_post = self.actor.can(PURCHASES_POST)
        self.create_button.setVisible(can_post)
        self.create_button.setEnabled(False)
        self.edit_button.setEnabled(False)
        self.group_button.setVisible(can_post)
        self.group_button.setEnabled(False)

    # ---------------------------------------------------------------- filters
    def _filter_changed(self) -> None:
        if not self._filters_loaded:
            return
        self.refresh()

    def _load_filters(self) -> None:
        if self._filters_loaded:
            return
        self._filters_loaded = True
        ok, suppliers = attempt_value(
            self,
            lambda: self.container.replenishment.supplier_options(self.actor),
        )
        self.supplier_filter.blockSignals(True)
        self.supplier_filter.addItem("كل الموردين", None)
        if ok and suppliers is not None:
            for supplier in suppliers:
                self.supplier_filter.addItem(supplier.name, supplier.id)
        self.supplier_filter.blockSignals(False)

        ok, categories = attempt_value(
            self,
            lambda: self.container.catalog.list_categories(self.actor),
        )
        self.category_filter.blockSignals(True)
        self.category_filter.addItem("كل الفئات", None)
        if ok and categories is not None:
            for category_id, name in categories:
                self.category_filter.addItem(name, category_id)
        self.category_filter.blockSignals(False)

    # ---------------------------------------------------------------- refresh
    def refresh(self) -> None:
        self._load_filters()
        self._overrides.clear()
        ok, plan = attempt_value(
            self,
            lambda: self.container.replenishment.plan(
                self.actor,
                text=self.search.text(),
                supplier_id=self.supplier_filter.currentData(),
                category_id=self.category_filter.currentData(),
                priority=self.priority_filter.currentData(),
            ),
        )
        if not ok or plan is None:
            return
        self._plan = plan
        self._rows = list(plan.rows)
        self._render()

    def _quantity_for(self, row: ReplenishmentSuggestion) -> Quantity:
        return self._overrides.get(row.product_id, row.suggested_qty_units)

    def _render(self) -> None:
        plan = self._plan
        if plan is None:
            return
        rows: list[list[str]] = []
        for row in self._rows:
            quantity = self._quantity_for(row)
            suggestion_text = (
                f"{qty_text(quantity)} {row.purchase_unit_name}".strip()
                if quantity > Quantity.zero()
                else "—"
            )
            if row.product_id in self._overrides:
                suggestion_text += " (يدوي)"
            expiry_text = row.nearest_expiry or "—"
            if row.days_to_expiry is not None:
                expiry_text += f" ({row.days_to_expiry} يوم)"
            offer_text = (
                supplier_offer_text(
                    row.best_offer_supplier_name, row.best_offer_discount_bp
                )
                if row.best_offer_supplier_id is not None
                and row.best_offer_discount_bp is not None
                else "—"
            )
            values = [
                priority_text(row.priority),
                row.name,
                row.category_name or "—",
                f"{qty_text(row.sellable_base)} {row.base_unit_name}",
                f"{qty_text(row.open_draft_base)} {row.base_unit_name}",
                f"{qty_text(row.min_stock_base)} {row.base_unit_name}",
                suggestion_text,
                qty_text(row.avg_daily_sales) if row.avg_daily_sales is not None else "—",
                f"{row.days_cover:.1f}" if row.days_cover is not None else "—",
                f"{row.lead_time_days} يوم" if row.lead_time_days > 0 else "غير مسجلة",
                expiry_text,
                row.last_supplier_name or "—",
                offer_text,
            ]
            if self.show_cost:
                values.append(
                    money_text(row.estimated_cost) if row.estimated_cost is not None else "—"
                )
            values.append(row.reason)
            rows.append(values)
        fill_table(self.table, rows)
        for index, row in enumerate(self._rows):
            priority_item = self.table.item(index, 0)
            if priority_item is not None:
                color = {
                    "out": DANGER,
                    "low": WARNING,
                    "review": MUTED,
                }.get(row.priority, MUTED)
                priority_item.setForeground(QColor(color))
            suggestion_item = self.table.item(index, 6)
            if suggestion_item is not None:
                suggestion_item.setToolTip(
                    "بالوحدة الأساسية: "
                    f"{qty_text(row.shortfall_base)} {row.base_unit_name} — "
                    f"المفتوح في المسودات: {qty_text(row.open_draft_base)}"
                )
            open_item = self.table.item(index, 4)
            if open_item is not None and row.open_draft_docs:
                open_item.setToolTip("مسودات مفتوحة: " + "، ".join(row.open_draft_docs))
            lead_item = self.table.item(index, 9)
            if lead_item is not None:
                if row.lead_time_days > 0:
                    lead_item.setToolTip(
                        f"مدة توريد مسجلة للمورد الأخير: {row.lead_time_days} يومًا."
                    )
                else:
                    lead_item.setToolTip(
                        "لم تُسجل مدة توريد للمورد الأخير؛ 0 = غير معروفة ولا تُفترض."
                    )
                if row.reorder_target_base is not None:
                    lead_item.setToolTip(
                        lead_item.toolTip() + "\nهدف تغطية مدة التوريد: "  # noqa: RUF001
                        f"{qty_text(row.reorder_target_base)} {row.base_unit_name}"
                    )
            offer_item = self.table.item(index, self._offer_column)
            if offer_item is not None:
                if row.best_offer_supplier_id is not None:
                    tooltip = f"عدد الموردين بعروض: {row.offer_count}"
                    if row.best_offer_last_date:
                        tooltip += f" | آخر تحديث: {row.best_offer_last_date}"
                    if self.show_cost and row.best_offer_unit_cost_base is not None:
                        tooltip += (
                            " | أقل تكلفة: "
                            f"{unit_money_text(row.best_offer_unit_cost_base)}"
                        )
                    tooltip += "\nانقر على الصنف أو الخلية لعرض مقارنة كل الموردين."  # noqa: RUF001
                    offer_item.setToolTip(tooltip)
                else:
                    offer_item.setToolTip(
                        "لا يوجد عرض سعر مسجل لهذا الصنف. أضفه من شاشة الموردين."
                    )
            if self.show_cost:
                cost_index = len(self._headers) - 2
                cost_item = self.table.item(index, cost_index)
                if cost_item is not None:
                    cost_item.setToolTip(cost_source_text(row.cost_source))

        self.total_card.set_value(str(plan.total_count))
        self.out_card.set_value(str(sum(1 for row in self._rows if row.priority == "out")), DANGER)
        self.low_card.set_value(str(sum(1 for row in self._rows if row.priority == "low")), WARNING)
        self.review_card.set_value(
            str(sum(1 for row in self._rows if row.priority == "review")), MUTED
        )
        self.note.setText("\n".join(plan.notes))
        has_rows = bool(self._rows)
        self.create_button.setEnabled(has_rows)
        self.edit_button.setEnabled(has_rows)
        self.group_button.setEnabled(has_rows)

    # --------------------------------------------------------------- selection
    def _selected_rows(self) -> list[ReplenishmentSuggestion]:
        model = self.table.selectionModel()
        indexes = sorted({index.row() for index in model.selectedRows()})
        return [self._rows[index] for index in indexes if 0 <= index < len(self._rows)]

    def _edit_quantity(self) -> None:
        selected = self._selected_rows()
        if len(selected) != 1:
            warning(self, "تعديل الكمية", "اختر صنفًا واحدًا لتعديل كميته")
            return
        row = selected[0]
        if row.purchase_unit_id <= 0:
            warning(self, "تعديل الكمية", "لا توجد وحدة شراء معرفة لهذا الصنف")
            return
        dialog = PlanningQuantityDialog(row, self._quantity_for(row), self)
        if dialog.exec() and dialog.quantity is not None:
            self._overrides[row.product_id] = dialog.quantity
            self._render()
            self.notify(f"تم تعديل كمية {row.name} يدويًا قبل إنشاء المسودة")

    def _cell_clicked(self, index: QModelIndex) -> None:
        if index.column() not in (1, self._offer_column):
            return
        if 0 <= index.row() < len(self._rows):
            self._open_comparison(self._rows[index.row()])

    def _cell_double_clicked(self, index: QModelIndex) -> None:
        if index.column() not in (1, self._offer_column):
            self._edit_quantity()

    def _open_comparison(self, row: ReplenishmentSuggestion) -> None:
        dialog = SupplierComparisonDialog(
            self.container, row.product_id, row.name, self
        )
        self._last_comparison_dialog = dialog
        dialog.exec()

    def _selected_draft_lines(
        self, selected: list[ReplenishmentSuggestion]
    ) -> list[ReplenishmentDraftLine] | None:
        quantities = {row.product_id: self._quantity_for(row) for row in selected}
        if any(quantity <= Quantity.zero() for quantity in quantities.values()):
            warning(
                self,
                "مسودة الشراء",
                "بعض الأصناف المختارة بلا كمية مقترحة؛ عدّل كميتها يدويًا أولًا",
            )
            return None
        lines: list[ReplenishmentDraftLine] = []
        for row in selected:
            if row.purchase_unit_id <= 0:
                warning(
                    self,
                    "مسودة الشراء",
                    f"الصنف «{row.name}» لا يملك وحدة شراء معرفة",
                )
                return None
            lines.append(
                ReplenishmentDraftLine(
                    product_id=row.product_id,
                    unit_id=row.purchase_unit_id,
                    qty_units=quantities[row.product_id],
                )
            )
        return lines

    def _create_draft(self) -> None:
        selected = self._selected_rows()
        if not selected:
            warning(self, "مسودة الشراء", "حدد صنفًا واحدًا على الأقل")
            return
        quantities = {row.product_id: self._quantity_for(row) for row in selected}
        if any(quantity <= Quantity.zero() for quantity in quantities.values()):
            warning(
                self,
                "مسودة الشراء",
                "بعض الأصناف المختارة بلا كمية مقترحة؛ عدّل كميتها يدويًا أولًا",
            )
            return
        default_supplier = self.supplier_filter.currentData()
        if default_supplier is None:
            last_suppliers = {row.last_supplier_id for row in selected}
            if len(last_suppliers) == 1:
                default_supplier = next(iter(last_suppliers))
        dialog = CreatePlanningDraftDialog(
            self.container, selected, quantities, default_supplier, self
        )
        if dialog.exec() and dialog.draft_result is not None:
            result = dialog.draft_result
            info(
                self,
                "مسودة شراء",
                f"أُنشئت المسودة {result.doc_no} كمسودة غير مرحّلة. "
                "لم يتغير المخزون أو رصيد المورد. راجع أرقام التشغيلات قبل الترحيل.",
            )
            self.refresh()
            self.navigate_requested.emit("purchases", result.invoice_id)

    def _group_by_best_supplier(self) -> None:
        selected = self._selected_rows()
        if not selected:
            warning(self, "تجميع حسب المورد الأفضل", "حدد صنفًا واحدًا على الأقل")
            return
        lines = self._selected_draft_lines(selected)
        if lines is None:
            return
        ok, results = attempt_value(
            self,
            lambda: self.container.replenishment.create_drafts_by_best_supplier(
                self.actor,
                lines=lines,
            ),
        )
        if not ok or results is None:
            return
        docs = "، ".join(result.doc_no for result in results)
        info(
            self,
            "تجميع حسب المورد الأفضل",
            f"أُنشئت {len(results)} مسودة شراء غير مرحّلة حسب أعلى خصم مسجل: {docs}. "
            "لم يتغير المخزون أو رصيد المورد. راجع أرقام التشغيلات قبل الترحيل.",
        )
        self.refresh()
        if results:
            self.navigate_requested.emit("purchases", results[0].invoice_id)

    def focus_on(self, payload: object) -> None:
        if isinstance(payload, str):
            index = self.priority_filter.findData(payload)
            if index >= 0:
                self.priority_filter.setCurrentIndex(index)


__all__ = [
    "CreatePlanningDraftDialog",
    "PlanningPage",
    "PlanningQuantityDialog",
    "SupplierComparisonDialog",
]
