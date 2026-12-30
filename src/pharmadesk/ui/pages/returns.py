"""Sales returns and voiding: find an invoice, return lines, or cancel it."""

from __future__ import annotations

from PySide6.QtCore import QDate
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QComboBox,
    QDialogButtonBox,
    QFormLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QTableWidget,
    QWidget,
)

from pharmadesk.application.dto import (
    ReturnLineInput,
    SaleDetail,
    SaleLineRow,
    SaleReturnRow,
    SaleRow,
)
from pharmadesk.application.permissions import (
    SALES_REPRINT,
    SALES_RETURN,
    SALES_RETURN_REVERSE,
    SALES_VOID,
)
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.printing.preview import ReceiptPreviewDialog
from pharmadesk.printing.service import prepare_reprint_receipt
from pharmadesk.ui.formatting import (
    money_text,
    payment_text,
    qty_text,
    receipt_method_text,
    refund_mode_text,
    status_text,
)
from pharmadesk.ui.pages.base import BasePage
from pharmadesk.ui.responsive import make_flow_bar, set_expanding
from pharmadesk.ui.widgets import (
    Card,
    FormDialog,
    IsoDateEdit,
    PageHeader,
    SectionTitle,
    attempt,
    attempt_value,
    configure_table,
    confirm,
    danger_button,
    fill_table,
    ghost_button,
    primary_button,
    select_table_row,
    selected_id,
    selected_row,
    warning,
)


def _has_posted_returns(sale: SaleDetail) -> bool:
    """A posted return reverses part of the invoice; voiding it would double-count."""
    return any(line.returned_base.to_storage() > 0 for line in sale.lines)


class ReturnReversalDialog(FormDialog):
    """Ask for a documented reason then confirm reversing one sale return."""

    def __init__(
        self,
        container: AppContainer,
        return_row: SaleReturnRow,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(f"عكس مرتجع بيع — {return_row.doc_no}", parent)
        self.container = container
        self.return_row = return_row
        self.saved = False
        form = QFormLayout()
        form.addRow("رقم المرتجع", QLabel(return_row.doc_no))
        form.addRow("الإجمالي", QLabel(money_text(return_row.total)))
        form.addRow("المسترد نقدًا", QLabel(money_text(return_row.refund_amount)))
        self.reason = QLineEdit()
        self.reason.setPlaceholderText("سبب عكس المرتجع مطلوب للتدقيق")
        form.addRow("السبب", self.reason)
        self.form_host.addLayout(form)
        self.reason.setFocus()

    def on_accept(self) -> None:
        reason = self.reason.text().strip()
        if not reason:
            warning(self, "عكس مرتجع بيع", "سبب عكس المرتجع مطلوب")
            return
        if not confirm(
            self,
            "تأكيد عكس مرتجع البيع",
            "ستُعاد الكميات إلى المخزون كما كانت، وتُستعاد المديونية، ويُسجل النقد "
            "المسترد كحركة داخلة في الوردية. لن يُحذف المستند الأصلي. هل تريد المتابعة؟",
        ):
            return
        ok = attempt(
            self,
            lambda: self.container.sales.reverse_sale_return(
                self.container.require_actor(), self.return_row.id, reason=reason
            ),
        )
        if ok:
            self.saved = True
            self.accept()


class SaleDetailDialog(FormDialog):
    def __init__(
        self,
        container: AppContainer,
        sale: SaleDetail,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(f"فاتورة بيع — {sale.doc_no}", parent)
        self.container = container
        self.sale = sale
        self.changed = False
        self.return_rows: list[SaleReturnRow] = []
        self.reversal_buttons: list[QPushButton] = []
        self.resize(820, 560)
        info = QLabel(
            f"العميل: {sale.customer_name or 'عميل نقدي'} | الكاشير: {sale.cashier_name} | "
            f"التاريخ: {sale.business_date} | النوع: {payment_text(sale.type)}\n"
            f"الإجمالي: {money_text(sale.total)} | المدفوع: {money_text(sale.paid_total)} | "
            f"الوعاء الضريبي: {money_text(sale.taxable_total)} | "
            f"الضريبة: {money_text(sale.tax_total)} | "
            f"المتبقي: {money_text(sale.due_total)} | الحالة: {status_text(sale.status)}"
        )
        info.setWordWrap(True)
        self.form_host.addWidget(info)
        self.table = QTableWidget()
        configure_table(
            self.table,
            ["الصنف", "الوحدة", "الكمية", "المُرتجع", "المتبقي", "السعر", "الإجمالي"],
            stretch=(0,),
        )
        fill_table(
            self.table,
            [
                [
                    line.product_name,
                    line.unit_name,
                    qty_text(line.qty_units),
                    qty_text(line.returned_base),
                    qty_text(line.qty_base - line.returned_base),
                    money_text(line.unit_price),
                    money_text(line.line_total),
                ]
                for line in sale.lines
            ],
        )
        self.form_host.addWidget(self.table, 1)
        payments = "، ".join(
            f"{receipt_method_text(method)}: {money_text(amount)}"
            for method, amount in sale.payments
        )
        payments_label = QLabel(f"المدفوعات: {payments or 'لا توجد'}")
        payments_label.setObjectName("Muted")
        payments_label.setWordWrap(True)
        self.form_host.addWidget(payments_label)
        if sale.notes:
            notes = QLabel(f"ملاحظات: {sale.notes}")
            notes.setObjectName("Muted")
            notes.setWordWrap(True)
            self.form_host.addWidget(notes)

        self.form_host.addWidget(SectionTitle("مرتجعات الفاتورة"))
        self.returns_table = QTableWidget()
        configure_table(
            self.returns_table,
            [
                "رقم المرتجع",
                "التاريخ",
                "الإجمالي",
                "طريقة التسوية",
                "المسترد نقدًا",
                "الحالة",
                "السبب / سبب العكس",
                "إجراء",
            ],
            stretch=(6,),
        )
        self.form_host.addWidget(self.returns_table, 1)
        self.returns_tax_label = QLabel("")
        self.returns_tax_label.setObjectName("Muted")
        self.returns_tax_label.setWordWrap(True)
        self.form_host.addWidget(self.returns_tax_label)
        self._load_returns()

        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setText("إغلاق")
        self.buttons.button(QDialogButtonBox.StandardButton.Cancel).setVisible(False)

    def _load_returns(self) -> None:
        actor = self.container.require_actor()
        ok, rows = attempt_value(
            self,
            lambda: self.container.sales.list_sale_returns(actor=actor, sale_id=self.sale.id),
        )
        self.return_rows = list(rows) if ok and rows is not None else []
        fill_table(
            self.returns_table,
            [
                [
                    row.doc_no,
                    row.business_date,
                    money_text(row.total),
                    refund_mode_text(row.refund_mode),
                    money_text(row.refund_amount),
                    status_text(row.status),
                    row.reversal_reason or row.reason,
                    "",
                ]
                for row in self.return_rows
            ],
        )
        if self.return_rows:
            self.returns_tax_label.setText(
                "الضريبة المستردة ضمن المرتجعات: "
                + money_text(Money.sum([row.tax_total for row in self.return_rows]))
            )
        else:
            self.returns_tax_label.setText("")
        self.reversal_buttons = []
        can_reverse = actor.can(SALES_RETURN_REVERSE)
        for index, row in enumerate(self.return_rows):
            item = self.returns_table.item(index, 7)
            if row.status == "posted" and can_reverse:
                button = ghost_button("عكس")
                button.setToolTip("عكس هذا المرتجع مع توثيق السبب")
                button.clicked.connect(lambda _checked=False, ret=row: self._reverse_return(ret))
                self.returns_table.setCellWidget(index, 7, button)
                self.reversal_buttons.append(button)
            elif item is not None:
                item.setText("—")

    def _reverse_return(self, row: SaleReturnRow) -> None:
        dialog = ReturnReversalDialog(self.container, row, self)
        if dialog.exec():
            self.changed = True
            self._load_returns()


class ReturnDialog(FormDialog):
    def __init__(
        self,
        container: AppContainer,
        sale: SaleDetail,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(f"مرتجع بيع — {sale.doc_no}", parent)
        self.container = container
        self.sale = sale
        self.reserved_ids: list[int] = []
        self.resize(760, 470)

        card = Card()
        card.body.addWidget(SectionTitle("البنود القابلة للإرجاع"))
        self.table = QTableWidget()
        configure_table(
            self.table,
            ["الصنف", "الوحدة", "الكمية", "المرتجع سابقًا", "المتبقي", "السعر"],
            stretch=(0,),
        )
        fill_table(
            self.table,
            [
                [
                    line.product_name,
                    line.unit_name,
                    qty_text(line.qty_units),
                    qty_text(line.returned_base),
                    qty_text(line.qty_base - line.returned_base),
                    money_text(line.unit_price),
                ]
                for line in sale.lines
            ],
            row_ids=[line.id for line in sale.lines],
        )
        self.reserved_ids = [line.id for line in sale.lines]
        card.body.addWidget(self.table)
        self.form_host.addWidget(card, 1)

        form = QFormLayout()
        self.quantity = QLineEdit("1")
        self.disposition = QComboBox()
        self.disposition.addItem("حجر للفحص (لا يُباع)", "quarantine")
        self.disposition.addItem("إرجاع للمخزون القابل للبيع بعد الفحص", "restock")
        self.disposition.addItem("إتلاف (لا يعود للمخزون)", "destroy")
        self.refund_mode = QComboBox()
        self.refund_mode.addItem("إرجاع بنفس وسائل الدفع الأصلية (تلقائي)", "original")
        self.refund_mode.addItem("استرداد نقدي", "cash")
        self.refund_mode.addItem("إشعار دائن على الحساب", "credit_note")
        self.reason = QLineEdit()
        self.reason.setPlaceholderText("سبب المرتجع مطلوب للتدقيق")
        self.inspection_reference = QLineEdit()
        self.inspection_reference.setPlaceholderText(
            "مطلوب فقط عند الإرجاع للمخزون القابل للبيع (رقم محضر/تقرير الفحص)"
        )
        form.addRow("الكمية المرتجعة (بوحدة البند)", self.quantity)
        form.addRow("مصير البضاعة", self.disposition)
        form.addRow("مرجع الفحص الموثق", self.inspection_reference)
        form.addRow("طريقة التسوية", self.refund_mode)
        form.addRow("السبب", self.reason)
        self.form_host.addLayout(form)
        select_table_row(self.table, 0)

    def _selected_line(self) -> SaleLineRow | None:
        row = selected_row(self.table)
        if row is None or row >= len(self.sale.lines):
            return None
        return self.sale.lines[row]

    def on_accept(self) -> None:
        line = self._selected_line()
        if line is None:
            warning(self, "مرتجع بيع", "اختر بندًا من الفاتورة")
            return
        if not self.reason.text().strip():
            warning(self, "مرتجع بيع", "سبب المرتجع مطلوب")
            return
        try:
            quantity = Quantity(self.quantity.text().strip() or "0")
        except Exception as exc:
            warning(self, "مرتجع بيع", str(exc))
            return
        ok = attempt(
            self,
            lambda: self.container.sales.return_sale(
                self.container.require_actor(),
                sale_id=self.sale.id,
                lines=[
                    ReturnLineInput(
                        sale_item_id=line.id,
                        qty_units=quantity,
                        disposition=str(self.disposition.currentData()),
                        inspection_reference=self.inspection_reference.text(),
                    )
                ],
                refund_mode=str(self.refund_mode.currentData()),
                reason=self.reason.text(),
            ),
        )
        if ok:
            self.accept()


class VoidDialog(FormDialog):
    def __init__(
        self,
        container: AppContainer,
        sale: SaleDetail,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(f"إلغاء الفاتورة {sale.doc_no}", parent)
        self.container = container
        self.sale = sale
        form = QFormLayout()
        form.addRow("الفاتورة", QLabel(sale.doc_no))
        form.addRow("الإجمالي", QLabel(money_text(sale.total)))
        self.reason = QLineEdit()
        self.reason.setPlaceholderText("سبب الإلغاء مطلوب للتدقيق")
        form.addRow("السبب", self.reason)
        self.form_host.addLayout(form)

    def on_accept(self) -> None:
        if _has_posted_returns(self.sale):
            warning(
                self,
                "إلغاء الفاتورة",
                "لا يمكن إلغاء فاتورة عليها مرتجع مسجّل. "
                "استخدم مرتجع البيع لتعديل الكميات أو المبالغ بدلًا من إلغاء الفاتورة.",
            )
            return
        if not self.reason.text().strip():
            warning(self, "إلغاء الفاتورة", "سبب الإلغاء مطلوب")
            return
        ok = attempt(
            self,
            lambda: self.container.sales.void_sale(
                self.container.require_actor(), self.sale.id, self.reason.text()
            ),
        )
        if ok:
            self.accept()


class ReturnsPage(BasePage):
    def __init__(self, container: AppContainer, parent: QWidget | None = None) -> None:
        super().__init__(container, parent)
        self._rows: list[SaleRow] = []
        self._detail: SaleDetail | None = None
        header = PageHeader("المرتجعات وإلغاء الفواتير", "ابحث عن الفاتورة لعرضها أو إرجاع بنودها")
        self.detail_button = ghost_button("عرض الفاتورة")
        self.detail_button.setToolTip("عرض تفاصيل الفاتورة المحددة (Enter أو نقر مزدوج)")
        self.detail_button.clicked.connect(self._open_detail)
        self.return_button = primary_button("تسجيل مرتجع")
        self.return_button.setToolTip("تسجيل مرتجع لبند من الفاتورة المحددة")
        self.return_button.clicked.connect(self._return)
        self.reprint_button = ghost_button("إعادة طباعة")
        self.reprint_button.setToolTip("إعادة طباعة إيصال الفاتورة المحددة من بياناتها المحفوظة")
        self.reprint_button.clicked.connect(self._reprint)
        self.void_button = danger_button("إلغاء الفاتورة")
        self.void_button.setToolTip("إلغاء الفاتورة المحددة بسبب موثق")
        self.void_button.clicked.connect(self._void)
        self.refresh_button = ghost_button("تحديث (F5)")
        self.refresh_button.clicked.connect(self.refresh)
        for button in (
            self.detail_button,
            self.return_button,
            self.reprint_button,
            self.void_button,
            self.refresh_button,
        ):
            header.add_action(button)
        self.root.addWidget(header)

        toolbar = make_flow_bar()
        self.search = QLineEdit()
        self.search.setProperty("scanner_passthrough", True)
        self.search.setPlaceholderText("رقم الفاتورة أو اسم العميل أو الهاتف")
        self.search.setMinimumWidth(220)
        set_expanding(self.search)
        self.search.returnPressed.connect(self.refresh)
        self.date_from = IsoDateEdit()
        today = container.clock.today()
        self.date_from.setDate(QDate(today.year, today.month, today.day).addDays(-30))
        self.date_to = IsoDateEdit()
        self.date_to.setDate(QDate(today.year, today.month, today.day))
        self.status = QComboBox()
        self.status.addItem("المرحّلة فقط", "posted")
        self.status.addItem("كل الحالات", None)
        search_button = primary_button("بحث")
        search_button.clicked.connect(self.refresh)
        toolbar.addWidget(self.search, 1)
        toolbar.addWidget(QLabel("من"))
        toolbar.addWidget(self.date_from)
        toolbar.addWidget(QLabel("إلى"))
        toolbar.addWidget(self.date_to)
        toolbar.addWidget(self.status)
        toolbar.addWidget(search_button)
        self.root.addWidget(toolbar)

        card = Card()
        card.body.addWidget(SectionTitle("فواتير البيع"))
        self.table = QTableWidget()
        configure_table(
            self.table,
            ["الفاتورة", "التاريخ", "العميل", "النوع", "الإجمالي", "المدفوع", "الحالة"],
            stretch=(0,),
        )
        self.table.doubleClicked.connect(lambda _index: self._open_detail())
        card.body.addWidget(self.table)
        self.root.addWidget(card, 1)

        self.return_button.setVisible(self.actor.can(SALES_RETURN))
        self.reprint_button.setVisible(self.actor.can(SALES_REPRINT))
        self.void_button.setVisible(self.actor.can(SALES_VOID))
        QShortcut(QKeySequence("F2"), self).activated.connect(self._focus_search)
        QShortcut(QKeySequence("F5"), self).activated.connect(self.refresh)

    def _focus_search(self) -> None:
        self.search.setFocus()
        self.search.selectAll()

    def refresh(self) -> None:
        ok, rows = attempt_value(
            self,
            lambda: self.container.sales.list_sales(
                actor=self.actor,
                text=self.search.text(),
                date_from=self.date_from.iso(),
                date_to=self.date_to.iso(),
                status=self.status.currentData(),
            ),
        )
        if not ok or rows is None:
            return
        self._rows = list(rows)
        self._detail = None
        fill_table(
            self.table,
            [
                [
                    sale.doc_no,
                    sale.business_date,
                    sale.customer_name or "عميل نقدي",
                    payment_text(sale.type),
                    money_text(sale.total),
                    money_text(sale.paid_total),
                    status_text(sale.status),
                ]
                for sale in rows
            ],
            row_ids=[sale.id for sale in rows],
        )

    def _load_detail(self) -> SaleDetail | None:
        sale_id = selected_id(self.table)
        if sale_id is None:
            warning(self, "الفواتير", "اختر فاتورة من القائمة")
            return None
        ok, detail = attempt_value(
            self, lambda: self.container.sales.get_sale(sale_id, actor=self.actor)
        )
        if not ok or not isinstance(detail, SaleDetail):
            return None
        self._detail = detail
        return detail

    def _open_detail(self) -> None:
        detail = self._load_detail()
        if detail is not None:
            dialog = SaleDetailDialog(self.container, detail, self)
            dialog.exec()
            if dialog.changed:
                self.refresh()

    def _return(self) -> None:
        detail = self._load_detail()
        if detail is None:
            return
        if detail.status != "posted":
            warning(self, "مرتجع بيع", "لا يمكن إرجاع فاتورة ملغاة")
            return
        if ReturnDialog(self.container, detail, self).exec():
            self.refresh()

    def _reprint(self) -> None:
        detail = self._load_detail()
        if detail is None:
            return
        ok, prepared = attempt_value(
            self,
            lambda: prepare_reprint_receipt(
                self.container.sales,
                self.container.settings,
                self.actor,
                sale_id=detail.id,
            ),
        )
        if ok and prepared is not None:
            ReceiptPreviewDialog(prepared, self).exec()

    def _void(self) -> None:
        detail = self._load_detail()
        if detail is None:
            return
        if detail.status != "posted":
            warning(self, "إلغاء الفاتورة", "الفاتورة ملغاة بالفعل")
            return
        if _has_posted_returns(detail):
            warning(
                self,
                "إلغاء الفاتورة",
                "لا يمكن إلغاء فاتورة عليها مرتجع مسجّل. "
                "استخدم مرتجع البيع لتعديل الكميات أو المبالغ بدلًا من إلغاء الفاتورة.",
            )
            return
        if VoidDialog(self.container, detail, self).exec():
            self.refresh()


__all__ = ["ReturnsPage"]
