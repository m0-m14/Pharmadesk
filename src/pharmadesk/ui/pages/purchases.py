"""Purchases: supplier invoices, posting, goods returns and payments."""

from __future__ import annotations

import logging

from PySide6.QtCore import QDate
from PySide6.QtWidgets import (
    QCheckBox,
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
    ProductDetail,
    PurchaseDetail,
    PurchaseLineInput,
    PurchaseLineRow,
    PurchaseReturnRow,
    PurchaseRow,
)
from pharmadesk.application.permissions import (
    PURCHASES_POST,
    PURCHASES_RETURN,
    PURCHASES_RETURN_REVERSE,
    SUPPLIER_PAYMENT_CREATE,
)
from pharmadesk.application.purchasing_service import (
    payment_status_text,
    purchase_request_fingerprint,
    return_status_text,
)
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.domain.money import Money
from pharmadesk.domain.pricing import divide_money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.ui.formatting import money_text, qty_text, status_text
from pharmadesk.ui.pages.base import BasePage
from pharmadesk.ui.pages.pos import ProductPickerDialog
from pharmadesk.ui.pages.suppliers import SupplierPaymentDialog
from pharmadesk.ui.responsive import make_flow_bar, set_expanding
from pharmadesk.ui.widgets import (
    Card,
    FormDialog,
    IsoDateEdit,
    MoneyEdit,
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

LOGGER = logging.getLogger("pharmadesk.ui")


class PurchaseLineDialog(FormDialog):
    def __init__(
        self,
        container: AppContainer,
        product: ProductDetail,
        parent: QWidget | None = None,
        *,
        initial: PurchaseLineInput | None = None,
        require_batch: bool = True,
    ) -> None:
        super().__init__(f"بند شراء — {product.name_ar}", parent)
        self.container = container
        self.product = product
        self.require_batch = require_batch
        self.line_input: PurchaseLineInput | None = None
        form = QFormLayout()
        self.unit = QComboBox()
        for unit in product.units:
            self.unit.addItem(f"{unit.name_ar} (معامل {qty_text(unit.factor_to_base)})", unit.id)
        default_purchase = next(
            (unit for unit in product.units if unit.is_default_purchase),
            next(
                (unit for unit in product.units if unit.is_default_sale),
                product.units[0] if product.units else None,
            ),
        )
        selected_unit_id = initial.unit_id if initial is not None else None
        if selected_unit_id is None and default_purchase is not None:
            selected_unit_id = default_purchase.id
        if selected_unit_id is not None:
            index = self.unit.findData(selected_unit_id)
            if index >= 0:
                self.unit.setCurrentIndex(index)
        self.qty = QLineEdit(qty_text(initial.qty_units) if initial is not None else "1")
        self.cost = MoneyEdit()
        if initial is not None:
            self.cost.set_money(initial.unit_cost)
        else:
            default_cost = default_purchase.retail_price if default_purchase else product.cost_wac
            self.cost.set_money(default_cost)
        self.batch = QLineEdit(initial.batch_no if initial is not None else "")
        self.batch.setPlaceholderText(
            "رقم التشغيلة مطلوب" if require_batch else "يُستكمل قبل الترحيل"
        )
        self.no_expiry = QCheckBox("صنف بدون تاريخ صلاحية")
        self.expiry = IsoDateEdit()
        if initial is not None and initial.expiry_date:
            self.expiry.set_iso(initial.expiry_date)
        else:
            self.expiry.setDate(QDate.currentDate().addYears(1))
        self.no_expiry.stateChanged.connect(
            lambda _state: self.expiry.setEnabled(not self.no_expiry.isChecked())
        )
        if initial is not None:
            self.no_expiry.setChecked(initial.expiry_date is None)
        self.discount = MoneyEdit()
        if initial is not None:
            self.discount.set_money(initial.line_discount)
        form.addRow("الوحدة", self.unit)
        form.addRow("الكمية", self.qty)
        form.addRow("سعر الشراء للوحدة", self.cost)
        form.addRow("رقم التشغيلة", self.batch)
        form.addRow("", self.no_expiry)
        form.addRow("تاريخ الصلاحية", self.expiry)
        form.addRow("خصم البند", self.discount)
        if not require_batch:
            hint = QLabel(
                "يمكن حفظ مسودة التخطيط بدون رقم تشغيلة، لكن الترحيل يتطلب "
                "استكمال رقم التشغيلة وتاريخ الصلاحية ومراجعتهما."
            )
            hint.setObjectName("Muted")
            hint.setWordWrap(True)
            form.addRow("", hint)
        self.form_host.addLayout(form)
        self.qty.setFocus()

    def on_accept(self) -> None:
        try:
            quantity = Quantity(self.qty.text().strip() or "0")
        except Exception as exc:
            warning(self, "بند الشراء", str(exc))
            return
        if self.require_batch and not self.batch.text().strip():
            warning(self, "بند الشراء", "رقم التشغيلة مطلوب لكل بند شراء")
            return
        if quantity <= Quantity.zero():
            warning(self, "بند الشراء", "الكمية يجب أن تكون أكبر من صفر")
            return
        self.line_input = PurchaseLineInput(
            product_id=self.product.id,
            unit_id=int(self.unit.currentData()),
            qty_units=quantity,
            unit_cost=self.cost.money(),
            batch_no=self.batch.text().strip(),
            expiry_date=None if self.no_expiry.isChecked() else self.expiry.iso(),
            line_discount=self.discount.money(),
        )
        self.accept()


class NewPurchaseDialog(FormDialog):
    def __init__(
        self,
        container: AppContainer,
        parent: QWidget | None = None,
        *,
        supplier_id: int | None = None,
    ) -> None:
        super().__init__("فاتورة شراء جديدة", parent)
        self.container = container
        self.lines: list[tuple[PurchaseLineInput, str, str]] = []
        self.saved = False
        # Set when an earlier commit is recovered instead of written again.
        self.recovered_invoice_id: int | None = None
        # The attempt the page must acknowledge once the result is on screen.
        self.saved_fingerprint: str | None = None
        self.saved_key: str | None = None
        self.saved_invoice_id: int | None = None
        self.setMinimumWidth(520)
        self.resize(880, 620)

        form = QFormLayout()
        self.supplier = QComboBox()
        self._load_suppliers(supplier_id)
        self.invoice_date = IsoDateEdit()
        self.due_enabled = QCheckBox("تحديد تاريخ استحقاق")
        self.due_date = IsoDateEdit()
        self.due_date.setEnabled(False)
        self.due_enabled.toggled.connect(self.due_date.setEnabled)
        self.supplier_invoice = QLineEdit()
        self.notes = QLineEdit()
        self.discount = MoneyEdit()
        self.paid_at_purchase = MoneyEdit()
        self.payment_method = QComboBox()
        for code, label in (
            ("cash", "نقدي"),
            ("card", "بطاقة"),
            ("transfer", "تحويل بنكي"),
            ("cheque", "شيك"),
            ("wallet", "محفظة إلكترونية"),
        ):
            self.payment_method.addItem(label, code)
        self.payment_reference = QLineEdit()
        self.auto_post = QCheckBox("ترحيل الفاتورة وإضافة المخزون فورًا")
        self.auto_post.setChecked(True)
        form.addRow("المورد *", self.supplier)
        form.addRow("تاريخ الفاتورة", self.invoice_date)
        form.addRow("", self.due_enabled)
        form.addRow("تاريخ الاستحقاق", self.due_date)
        form.addRow("رقم فاتورة المورد", self.supplier_invoice)
        form.addRow("خصم إجمالي", self.discount)
        form.addRow("مدفوع عند الشراء", self.paid_at_purchase)
        form.addRow("طريقة الدفع", self.payment_method)
        form.addRow("مرجع الدفع", self.payment_reference)
        form.addRow("ملاحظات", self.notes)
        form.addRow("", self.auto_post)
        self.form_host.addLayout(form)

        self.table = QTableWidget()
        configure_table(
            self.table,
            ["الصنف", "الوحدة", "الكمية", "التكلفة", "التشغيلة", "الصلاحية", "الإجمالي"],
            stretch=(0,),
        )
        self.form_host.addWidget(self.table, 1)

        buttons = make_flow_bar()
        add = primary_button("إضافة بند")
        add.clicked.connect(self._add_line)
        remove = danger_button("حذف البند")
        remove.clicked.connect(self._remove_line)
        buttons.addWidget(add)
        buttons.addWidget(remove)
        buttons.addStretch(1)
        self.form_host.addWidget(buttons)
        self.total_label = QLabel("0.00")
        self.total_label.setObjectName("StatValue")
        self.form_host.addWidget(self.total_label)

    def _load_suppliers(self, selected_supplier_id: int | None = None) -> None:
        ok, suppliers = attempt_value(
            self,
            lambda: self.container.purchasing.list_suppliers(actor=self.container.require_actor()),
        )
        if not ok or suppliers is None:
            return
        for supplier in suppliers:
            self.supplier.addItem(supplier.name, supplier.id)
        if selected_supplier_id is not None:
            index = self.supplier.findData(selected_supplier_id)
            if index >= 0:
                self.supplier.setCurrentIndex(index)

    def _add_line(self) -> None:
        picker = ProductPickerDialog(self.container, "", self, title="اختيار صنف للشراء")
        if not picker.exec() or picker.selected_product_id is None:
            return
        ok, detail = attempt_value(
            self,
            lambda: self.container.catalog.get_product(
                picker.selected_product_id or 0, actor=self.container.require_actor()
            ),
        )
        if not ok or not isinstance(detail, ProductDetail):
            return
        dialog = PurchaseLineDialog(self.container, detail, self)
        if not dialog.exec() or dialog.line_input is None:
            return
        line = dialog.line_input
        unit_name = next((u.name_ar for u in detail.units if u.id == line.unit_id), "")
        self.lines.append((line, detail.name_ar, unit_name))
        self._render()

    def _remove_line(self) -> None:
        row = selected_row(self.table)
        if row is None or row >= len(self.lines):
            warning(self, "الفاتورة", "اختر بندًا")
            return
        self.lines.pop(row)
        self._render()

    def _render(self) -> None:
        rows = []
        total = Money.zero()
        for line, product_name, unit_name in self.lines:
            line_total = (
                Money.rounded(line.unit_cost.amount * line.qty_units.amount, places=2)
                - line.line_discount
            )
            total = total + line_total
            rows.append(
                [
                    product_name,
                    unit_name,
                    qty_text(line.qty_units),
                    money_text(line.unit_cost),
                    line.batch_no,
                    line.expiry_date or "بدون",
                    money_text(line_total),
                ]
            )
        fill_table(self.table, rows)
        net = total - self.discount.money()
        if net < Money.zero():
            net = Money.zero()
        self.total_label.setText(f"صافي الفاتورة: {money_text(net)}")

    def on_accept(self) -> None:
        if not self.lines:
            warning(self, "فاتورة الشراء", "أضف بندًا واحدًا على الأقل")
            return
        if self.supplier.currentData() is None:
            warning(self, "فاتورة الشراء", "اختر المورد")
            return
        supplier_id = int(self.supplier.currentData())
        invoice_date = self.invoice_date.iso()
        items = [line for line, _, _ in self.lines]
        due_date = self.due_date.iso() if self.due_enabled.isChecked() else None
        payment_method = str(self.payment_method.currentData())
        fingerprint = purchase_request_fingerprint(
            supplier_id=supplier_id,
            invoice_date=invoice_date,
            items=items,
            discount_total=self.discount.money(),
            supplier_invoice_no=self.supplier_invoice.text(),
            notes=self.notes.text(),
            auto_post=self.auto_post.isChecked(),
            due_date=due_date,
            paid_at_purchase=self.paid_at_purchase.money(),
            payment_method=payment_method,
            payment_reference=self.payment_reference.text(),
        )
        # Reuse the key of a matching attempt, otherwise a fresh key.  A payload
        # that already committed but was never acknowledged comes back as a
        # recoverable result, never as a silent second write.
        ok, claim = attempt_value(
            self,
            lambda: self.container.purchasing.claim_purchase_idempotency(fingerprint),
        )
        if not ok or claim is None:
            return
        if claim.invoice_id is not None:
            if confirm(
                self,
                "فاتورة شراء محفوظة",
                f"الفاتورة {claim.doc_no} محفوظة مسبقًا ولم تظهر نتيجتها.\n"
                "هل تريد عرضها؟ اضغط «لا» لبدء عملية شراء جديدة.",
            ):
                self.saved = True
                self.recovered_invoice_id = claim.invoice_id
                self.saved_fingerprint = fingerprint
                self.saved_key = claim.key
                self.saved_invoice_id = claim.invoice_id
                self.accept()
                return
            # Explicit new operation: drop the recovered result before claiming
            # a fresh key, so an old operation is never reused by accident.
            ok, _unused = attempt_value(
                self,
                lambda: self.container.purchasing.start_new_purchase(fingerprint),
            )
            if not ok:
                return
            ok, claim = attempt_value(
                self,
                lambda: self.container.purchasing.claim_purchase_idempotency(fingerprint),
            )
            if not ok or claim is None or claim.invoice_id is not None:
                return
        ok, invoice_id = attempt_value(
            self,
            lambda: self.container.purchasing.create_purchase(
                self.container.require_actor(),
                supplier_id=supplier_id,
                invoice_date=invoice_date,
                items=items,
                discount_total=self.discount.money(),
                supplier_invoice_no=self.supplier_invoice.text(),
                notes=self.notes.text(),
                auto_post=self.auto_post.isChecked(),
                due_date=due_date,
                paid_at_purchase=self.paid_at_purchase.money(),
                payment_method=payment_method,
                payment_reference=self.payment_reference.text(),
                idempotency_key=claim.key,
            ),
        )
        if ok and invoice_id is not None:
            self.saved = True
            self.saved_fingerprint = fingerprint
            self.saved_key = claim.key
            self.saved_invoice_id = invoice_id
            self.accept()


class PurchaseReturnDialog(FormDialog):
    def __init__(
        self,
        container: AppContainer,
        invoice_id: int,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__("مرتجع شراء", parent)
        self.container = container
        self.invoice_id = invoice_id
        self.rows: list[PurchaseLineRow] = []
        self.saved = False
        self.resize(700, 430)
        self.table = QTableWidget()
        configure_table(
            self.table,
            ["الصنف", "الوحدة", "الكمية", "تكلفة الوحدة الأساسية", "التشغيلة", "الصلاحية"],
            stretch=(0,),
        )
        self.form_host.addWidget(self.table)
        ok, detail = attempt_value(
            self,
            lambda: container.purchasing.get_invoice(invoice_id, actor=container.require_actor()),
        )
        if ok and isinstance(detail, PurchaseDetail):
            self.rows = list(detail.lines)
            fill_table(self.table, [self._row(line) for line in detail.lines])
        form = QFormLayout()
        self.qty = QLineEdit("1")
        self.reason = QLineEdit()
        self.reason.setPlaceholderText("سبب مرتجع الشراء مطلوب")
        form.addRow("الكمية المرتجعة من البند المحدد", self.qty)
        form.addRow("السبب", self.reason)
        self.form_host.addLayout(form)

    @staticmethod
    def _row(line: PurchaseLineRow) -> list[str]:
        return [
            line.product_name,
            line.unit_name,
            qty_text(line.qty_units),
            money_text(line.unit_cost_base),
            line.batch_no,
            line.expiry_date or "بدون",
        ]

    def on_accept(self) -> None:
        row = selected_row(self.table)
        if row is None or row >= len(self.rows):
            warning(self, "مرتجع شراء", "اختر البند المراد إرجاعه")
            return
        if not self.reason.text().strip():
            warning(self, "مرتجع شراء", "سبب المرتجع مطلوب")
            return
        try:
            quantity = Quantity(self.qty.text().strip() or "0")
        except Exception as exc:
            warning(self, "مرتجع شراء", str(exc))
            return
        ok = attempt(
            self,
            lambda: self.container.purchasing.create_return(
                self.container.require_actor(),
                invoice_id=self.invoice_id,
                lines=[(self.rows[row].id, quantity)],
                reason=self.reason.text(),
            ),
        )
        if ok:
            self.saved = True
            self.accept()


class PurchaseReturnReversalDialog(FormDialog):
    """Ask for a documented reason then confirm reversing one purchase return."""

    def __init__(
        self,
        container: AppContainer,
        return_row: PurchaseReturnRow,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(f"عكس مرتجع شراء — {return_row.doc_no}", parent)
        self.container = container
        self.return_row = return_row
        self.saved = False
        form = QFormLayout()
        form.addRow("رقم المرتجع", QLabel(return_row.doc_no))
        form.addRow("الإجمالي", QLabel(money_text(return_row.total)))
        self.reason = QLineEdit()
        self.reason.setPlaceholderText("سبب عكس المرتجع مطلوب للتدقيق")
        form.addRow("السبب", self.reason)
        self.form_host.addLayout(form)
        self.reason.setFocus()

    def on_accept(self) -> None:
        reason = self.reason.text().strip()
        if not reason:
            warning(self, "عكس مرتجع شراء", "سبب عكس المرتجع مطلوب")
            return
        if not confirm(
            self,
            "تأكيد عكس مرتجع الشراء",
            "ستُعاد الكميات إلى تشغيلاتها ويُعاد رصيد المورد وفق متوسط التكلفة الحالي. "
            "لن يُحذف المستند الأصلي. هل تريد المتابعة؟",
        ):
            return
        ok = attempt(
            self,
            lambda: self.container.purchasing.reverse_purchase_return(
                self.container.require_actor(), self.return_row.id, reason=reason
            ),
        )
        if ok:
            self.saved = True
            self.accept()


class PurchaseDetailDialog(FormDialog):
    def __init__(
        self,
        container: AppContainer,
        invoice: PurchaseDetail,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(f"فاتورة شراء — {invoice.doc_no}", parent)
        self.container = container
        self.invoice = invoice
        self.changed = False
        self.return_rows: list[PurchaseReturnRow] = []
        self.reversal_buttons: list[QPushButton] = []
        self.resize(800, 560)
        labels = QLabel(
            f"المورد: {invoice.supplier_name} | التاريخ: {invoice.invoice_date} | "
            f"الاستحقاق: {invoice.due_date or '—'} | "
            f"الحالة: {status_text(invoice.status)}\n"
            f"الإجمالي: {money_text(invoice.total)} | المدفوع: {money_text(invoice.paid_total)} | "
            f"المدفوع عند الشراء: {money_text(invoice.paid_at_purchase)} | "
            f"المرتجعات: {money_text(invoice.returned_total)} | "
            f"المتبقي: {money_text(invoice.due_total)}\n"
            f"حالة السداد: {payment_status_text(invoice.payment_status)} | "
            f"الإرجاع: {return_status_text(invoice.return_status)} | "
            f"رقم فاتورة المورد: {invoice.supplier_invoice_no or '—'}"
        )
        labels.setWordWrap(True)
        self.form_host.addWidget(labels)
        self.table = QTableWidget()
        configure_table(
            self.table,
            [
                "الصنف",
                "الوحدة",
                "الكمية",
                "تكلفة الوحدة الأساسية",
                "التشغيلة",
                "الصلاحية",
                "إجمالي البند قبل خصم الفاتورة",
            ],
            stretch=(0,),
        )
        fill_table(
            self.table,
            [
                [
                    line.product_name,
                    line.unit_name,
                    qty_text(line.qty_units),
                    money_text(line.unit_cost_base),
                    line.batch_no,
                    line.expiry_date or "بدون",
                    money_text(line.line_total),
                ]
                for line in invoice.lines
            ],
        )
        self.form_host.addWidget(self.table)

        self.form_host.addWidget(SectionTitle("مرتجعات الفاتورة"))
        self.returns_table = QTableWidget()
        configure_table(
            self.returns_table,
            [
                "رقم المرتجع",
                "التاريخ",
                "الإجمالي",
                "الحالة",
                "السبب / سبب العكس",
                "إجراء",
            ],
            stretch=(4,),
        )
        self.form_host.addWidget(self.returns_table, 1)
        self._load_returns()

        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setText("إغلاق")
        self.buttons.button(QDialogButtonBox.StandardButton.Cancel).setVisible(False)

    def _load_returns(self) -> None:
        actor = self.container.require_actor()
        ok, rows = attempt_value(
            self,
            lambda: self.container.purchasing.list_purchase_returns(
                actor=actor, invoice_id=self.invoice.id
            ),
        )
        self.return_rows = list(rows) if ok and rows is not None else []
        fill_table(
            self.returns_table,
            [
                [
                    row.doc_no,
                    row.business_date,
                    money_text(row.total),
                    status_text(row.status),
                    row.reversal_reason or row.reason,
                    "",
                ]
                for row in self.return_rows
            ],
        )
        self.reversal_buttons = []
        can_reverse = actor.can(PURCHASES_RETURN_REVERSE)
        for index, row in enumerate(self.return_rows):
            item = self.returns_table.item(index, 5)
            if row.status == "posted" and can_reverse:
                button = ghost_button("عكس")
                button.setToolTip("عكس هذا المرتجع مع توثيق السبب")
                button.clicked.connect(lambda _checked=False, ret=row: self._reverse_return(ret))
                self.returns_table.setCellWidget(index, 5, button)
                self.reversal_buttons.append(button)
            elif item is not None:
                item.setText("—")

    def _reverse_return(self, row: PurchaseReturnRow) -> None:
        dialog = PurchaseReturnReversalDialog(self.container, row, self)
        if dialog.exec():
            self.changed = True
            self._load_returns()


class DraftEditorDialog(FormDialog):
    """Review and edit a draft purchase before it is posted.

    Planning drafts start with empty batch numbers.  This dialog allows the
    buyer to add real batches/expiries, change quantities and costs, and keep
    the document as a draft.  It never posts and never touches stock.
    """

    def __init__(
        self,
        container: AppContainer,
        invoice_id: int,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__("تعديل مسودة شراء", parent)
        self.container = container
        self.invoice_id = invoice_id
        self.lines: list[tuple[PurchaseLineInput, str, str]] = []
        self.saved = False
        self.setMinimumWidth(540)
        self.resize(940, 650)

        ok, detail = attempt_value(
            self,
            lambda: container.purchasing.get_invoice(invoice_id, actor=container.require_actor()),
        )
        if not ok or not isinstance(detail, PurchaseDetail):
            detail = None

        form = QFormLayout()
        self.supplier = QComboBox()
        self._load_suppliers(detail.supplier_id if detail is not None else None)
        self.invoice_date = IsoDateEdit()
        self.supplier_invoice = QLineEdit()
        self.discount = MoneyEdit()
        self.tax = MoneyEdit()
        self.notes = QLineEdit()
        self.due_enabled = QCheckBox("تحديد تاريخ استحقاق")
        self.due_date = IsoDateEdit()
        self.due_date.setEnabled(False)
        self.due_enabled.toggled.connect(self.due_date.setEnabled)
        self.paid_at_purchase = MoneyEdit()
        self.payment_method = QComboBox()
        for code, label in (
            ("cash", "نقدي"),
            ("card", "بطاقة"),
            ("transfer", "تحويل بنكي"),
            ("cheque", "شيك"),
            ("wallet", "محفظة إلكترونية"),
        ):
            self.payment_method.addItem(label, code)
        self.payment_reference = QLineEdit()
        if detail is not None:
            self.invoice_date.set_iso(detail.invoice_date)
            self.supplier_invoice.setText(detail.supplier_invoice_no)
            self.discount.set_money(detail.discount_total)
            self.tax.set_money(detail.tax_total)
            self.notes.setText(detail.notes)
            if detail.due_date:
                self.due_enabled.setChecked(True)
                self.due_date.set_iso(detail.due_date)
            self.paid_at_purchase.set_money(detail.paid_at_purchase)
            for line in detail.lines:
                gross_before_line_discount = line.line_total + line.line_discount
                unit_cost = divide_money(gross_before_line_discount, line.qty_units.amount)
                self.lines.append(
                    (
                        PurchaseLineInput(
                            product_id=line.product_id,
                            unit_id=line.unit_id,
                            qty_units=line.qty_units,
                            unit_cost=unit_cost,
                            batch_no=line.batch_no,
                            expiry_date=line.expiry_date,
                            line_discount=line.line_discount,
                        ),
                        line.product_name,
                        line.unit_name,
                    )
                )
        form.addRow("المورد *", self.supplier)
        form.addRow("تاريخ الفاتورة", self.invoice_date)
        form.addRow("", self.due_enabled)
        form.addRow("تاريخ الاستحقاق", self.due_date)
        form.addRow("رقم فاتورة المورد", self.supplier_invoice)
        form.addRow("خصم إجمالي", self.discount)
        form.addRow("ضريبة إجمالية", self.tax)
        form.addRow("مدفوع عند الشراء", self.paid_at_purchase)
        form.addRow("طريقة الدفع", self.payment_method)
        form.addRow("مرجع الدفع", self.payment_reference)
        form.addRow("ملاحظات", self.notes)
        self.form_host.addLayout(form)

        self.table = QTableWidget()
        configure_table(
            self.table,
            [
                "الصنف",
                "الوحدة",
                "الكمية",
                "سعر الشراء",
                "خصم البند",
                "التشغيلة",
                "الصلاحية",
                "إجمالي البند",
            ],
            stretch=(0,),
        )
        self.table.doubleClicked.connect(lambda _index: self._edit_line())
        self.form_host.addWidget(self.table, 1)

        buttons = make_flow_bar()
        add = primary_button("إضافة بند")
        add.clicked.connect(self._add_line)
        edit = ghost_button("تعديل البند")
        edit.clicked.connect(self._edit_line)
        remove = danger_button("حذف البند")
        remove.clicked.connect(self._remove_line)
        buttons.addWidget(add)
        buttons.addWidget(edit)
        buttons.addWidget(remove)
        buttons.addStretch(1)
        self.form_host.addWidget(buttons)
        hint = QLabel(
            "المسودة لا تؤثر على المخزون أو رصيد المورد. أضف أرقام التشغيلات "
            "وتواريخ الصلاحية ثم راجعها قبل الترحيل."
        )
        hint.setObjectName("Muted")
        hint.setWordWrap(True)
        self.form_host.addWidget(hint)
        self.total_label = QLabel("0.00")
        self.total_label.setObjectName("StatValue")
        self.form_host.addWidget(self.total_label)
        self._render()

    def _load_suppliers(self, selected_id: int | None) -> None:
        ok, suppliers = attempt_value(
            self,
            lambda: self.container.purchasing.list_suppliers(
                actor=self.container.require_actor(), include_inactive=False
            ),
        )
        if not ok or suppliers is None:
            return
        for supplier in suppliers:
            self.supplier.addItem(supplier.name, supplier.id)
        if selected_id is not None:
            index = self.supplier.findData(selected_id)
            if index >= 0:
                self.supplier.setCurrentIndex(index)

    def _add_line(self) -> None:
        picker = ProductPickerDialog(self.container, "", self, title="اختيار صنف للمسودة")
        if not picker.exec() or picker.selected_product_id is None:
            return
        ok, detail = attempt_value(
            self,
            lambda: self.container.catalog.get_product(
                picker.selected_product_id or 0, actor=self.container.require_actor()
            ),
        )
        if not ok or not isinstance(detail, ProductDetail):
            return
        dialog = PurchaseLineDialog(self.container, detail, self, require_batch=False)
        if not dialog.exec() or dialog.line_input is None:
            return
        unit_name = next(
            (unit.name_ar for unit in detail.units if unit.id == dialog.line_input.unit_id),
            "",
        )
        self.lines.append((dialog.line_input, detail.name_ar, unit_name))
        self._render()

    def _edit_line(self) -> None:
        row = selected_row(self.table)
        if row is None or row >= len(self.lines):
            warning(self, "المسودة", "اختر بندًا لتعديله")
            return
        line, product_name, _unit_name = self.lines[row]
        ok, detail = attempt_value(
            self,
            lambda: self.container.catalog.get_product(
                line.product_id, actor=self.container.require_actor()
            ),
        )
        if not ok or not isinstance(detail, ProductDetail):
            return
        dialog = PurchaseLineDialog(
            self.container,
            detail,
            self,
            initial=line,
            require_batch=False,
        )
        if not dialog.exec() or dialog.line_input is None:
            return
        unit_name = next(
            (unit.name_ar for unit in detail.units if unit.id == dialog.line_input.unit_id),
            "",
        )
        self.lines[row] = (dialog.line_input, product_name, unit_name)
        self._render()

    def _remove_line(self) -> None:
        row = selected_row(self.table)
        if row is None or row >= len(self.lines):
            warning(self, "المسودة", "اختر بندًا")
            return
        self.lines.pop(row)
        self._render()

    def _render(self) -> None:
        rows = []
        total = Money.zero()
        for line, product_name, unit_name in self.lines:
            line_gross = Money.rounded(line.unit_cost.amount * line.qty_units.amount, places=2)
            line_net = line_gross - line.line_discount
            total = total + line_net
            rows.append(
                [
                    product_name,
                    unit_name,
                    qty_text(line.qty_units),
                    money_text(line.unit_cost),
                    money_text(line.line_discount),
                    line.batch_no or "—",
                    line.expiry_date or "بدون",
                    money_text(line_net),
                ]
            )
        fill_table(self.table, rows)
        net = total - self.discount.money() + self.tax.money()
        if net < Money.zero():
            net = Money.zero()
        self.total_label.setText(f"صافي المسودة: {money_text(net)}")

    def on_accept(self) -> None:
        if not self.lines:
            warning(self, "مسودة الشراء", "أضف بندًا واحدًا على الأقل")
            return
        if self.supplier.currentData() is None:
            warning(self, "مسودة الشراء", "اختر المورد")
            return
        ok = attempt(
            self,
            lambda: self.container.purchasing.update_draft(
                self.container.require_actor(),
                self.invoice_id,
                supplier_id=int(self.supplier.currentData()),
                invoice_date=self.invoice_date.iso(),
                items=[line for line, _, _ in self.lines],
                discount_total=self.discount.money(),
                tax_total=self.tax.money(),
                supplier_invoice_no=self.supplier_invoice.text(),
                notes=self.notes.text(),
                planning_draft=any(not line.batch_no.strip() for line, _, _ in self.lines),
                due_date=self.due_date.iso() if self.due_enabled.isChecked() else None,
                paid_at_purchase=self.paid_at_purchase.money(),
                payment_method=str(self.payment_method.currentData()),
                payment_reference=self.payment_reference.text(),
            ),
        )
        if ok:
            self.saved = True
            self.accept()


class PurchasesPage(BasePage):
    def __init__(self, container: AppContainer, parent: QWidget | None = None) -> None:
        super().__init__(container, parent)
        self._rows: list[PurchaseRow] = []
        header = PageHeader("المشتريات", "فواتير الموردين والترحيل والمرتجعات والسداد")
        self.add_button = primary_button("فاتورة شراء")
        self.add_button.clicked.connect(self._add)
        self.detail_button = ghost_button("تفاصيل")
        self.detail_button.clicked.connect(self._details)
        self.edit_button = ghost_button("تعديل المسودة")
        self.edit_button.clicked.connect(self._edit)
        self.post_button = ghost_button("ترحيل")
        self.post_button.clicked.connect(self._post)
        self.return_button = ghost_button("مرتجع شراء")
        self.return_button.clicked.connect(self._return)
        self.pay_button = ghost_button("سداد المورد")
        self.pay_button.clicked.connect(self._pay)
        for button in (
            self.add_button,
            self.detail_button,
            self.edit_button,
            self.post_button,
            self.return_button,
            self.pay_button,
        ):
            header.add_action(button)
        self.root.addWidget(header)

        toolbar = make_flow_bar()
        self.search = QLineEdit()
        self.search.setProperty("scanner_passthrough", True)
        self.search.setPlaceholderText("ابحث برقم الفاتورة أو اسم المورد")
        self.search.setMinimumWidth(220)
        set_expanding(self.search)
        self.search.returnPressed.connect(self.refresh)
        search_button = primary_button("بحث")
        search_button.clicked.connect(self.refresh)
        toolbar.addWidget(self.search, 1)
        toolbar.addWidget(search_button)
        self.root.addWidget(toolbar)

        card = Card()
        card.body.addWidget(SectionTitle("فواتير الشراء"))
        self.table = QTableWidget()
        configure_table(
            self.table,
            [
                "الفاتورة",
                "المورد",
                "فاتورة المورد",
                "التاريخ",
                "الاستحقاق",
                "الإجمالي",
                "المدفوع",
                "المتبقي",
                "حالة السداد",
                "المرتجع",
                "الحالة",
            ],
            stretch=(1,),
        )
        self.table.doubleClicked.connect(lambda _index: self._details())
        card.body.addWidget(self.table)
        self.root.addWidget(card, 1)

        can_post = self.actor.can(PURCHASES_POST)
        self.add_button.setVisible(can_post)
        self.edit_button.setVisible(can_post)
        self.post_button.setVisible(can_post)
        self.return_button.setVisible(self.actor.can(PURCHASES_RETURN))
        self.pay_button.setVisible(self.actor.can(SUPPLIER_PAYMENT_CREATE))

    def refresh(self) -> None:
        ok, invoices = attempt_value(
            self,
            lambda: self.container.purchasing.list_invoices(
                actor=self.actor, text=self.search.text()
            ),
        )
        if not ok or invoices is None:
            return
        self._rows = list(invoices)
        fill_table(
            self.table,
            [
                [
                    invoice.doc_no,
                    invoice.supplier_name,
                    invoice.supplier_invoice_no,
                    invoice.invoice_date,
                    invoice.due_date or "—",
                    money_text(invoice.total),
                    money_text(invoice.paid_total),
                    money_text(invoice.due_total),
                    payment_status_text(invoice.payment_status),
                    return_status_text(invoice.return_status),
                    status_text(invoice.status),
                ]
                for invoice in invoices
            ],
            row_ids=[invoice.id for invoice in invoices],
            sort_keys=[
                [
                    invoice.doc_no,
                    invoice.supplier_name,
                    invoice.supplier_invoice_no,
                    invoice.invoice_date,
                    invoice.due_date or "",
                    invoice.total.amount,
                    invoice.paid_total.amount,
                    invoice.due_total.amount,
                    invoice.payment_status,
                    invoice.return_status,
                    invoice.status,
                ]
                for invoice in invoices
            ],
        )
        self.table.setSortingEnabled(True)

    def _selected(self) -> PurchaseRow | None:
        invoice_id = selected_id(self.table)
        if invoice_id is None:
            warning(self, "المشتريات", "اختر فاتورة من القائمة")
            return None
        return next((item for item in self._rows if item.id == invoice_id), None)

    def _details(self) -> None:
        invoice = self._selected()
        if invoice is None:
            return
        ok, detail = attempt_value(
            self, lambda: self.container.purchasing.get_invoice(invoice.id, actor=self.actor)
        )
        if ok and isinstance(detail, PurchaseDetail):
            dialog = PurchaseDetailDialog(self.container, detail, self)
            dialog.exec()
            if dialog.changed:
                self.refresh()

    def focus_on(self, payload: object) -> None:
        if not isinstance(payload, int):
            return
        for row, invoice in enumerate(self._rows):
            if invoice.id == payload:
                select_table_row(self.table, row)
                item = self.table.item(row, 0)
                if item is not None:
                    self.table.scrollToItem(item)
                break

    def _edit(self) -> None:
        invoice = self._selected()
        if invoice is None:
            return
        if invoice.status != "draft":
            warning(self, "تعديل المسودة", "لا يمكن تعديل فاتورة مرحّلة")
            return
        if DraftEditorDialog(self.container, invoice.id, self).exec():
            self.refresh()

    def _add(self) -> None:
        dialog = NewPurchaseDialog(self.container, self)
        if not dialog.exec():
            return
        self.refresh()
        if dialog.recovered_invoice_id is not None:
            ok, detail = attempt_value(
                self,
                lambda: self.container.purchasing.get_invoice(
                    dialog.recovered_invoice_id or 0, actor=self.actor
                ),
            )
            if ok and isinstance(detail, PurchaseDetail):
                detail_dialog = PurchaseDetailDialog(self.container, detail, self)
                detail_dialog.exec()
                if detail_dialog.changed:
                    self.refresh()
        # The result is on screen now, so the attempt may be acknowledged.  If
        # the process dies before this point, the record survives and the next
        # identical save recovers it instead of writing a second invoice.
        if (
            dialog.saved_fingerprint is not None
            and dialog.saved_key is not None
            and dialog.saved_invoice_id is not None
        ):
            try:
                self.container.purchasing.acknowledge_purchase_result(
                    dialog.saved_fingerprint,
                    dialog.saved_key,
                    dialog.saved_invoice_id,
                )
            except Exception:
                LOGGER.exception("failed to acknowledge a completed purchase")

    def _post(self) -> None:
        invoice = self._selected()
        if invoice is None:
            return
        if invoice.status != "draft":
            warning(self, "ترحيل", "الفاتورة مرحّلة بالفعل")
            return
        ok = attempt(
            self,
            lambda: self.container.purchasing.post_invoice(
                self.actor, invoice.id, reason="ترحيل يدوي من شاشة المشتريات"
            ),
        )
        if ok:
            self.refresh()

    def _return(self) -> None:
        invoice = self._selected()
        if invoice is None:
            return
        if invoice.status != "posted":
            warning(self, "مرتجع شراء", "المرتجع يتطلب فاتورة شراء مرحّلة")
            return
        if PurchaseReturnDialog(self.container, invoice.id, self).exec():
            self.refresh()

    def _pay(self) -> None:
        invoice = self._selected()
        if invoice is None:
            return
        ok, detail = attempt_value(
            self, lambda: self.container.purchasing.get_invoice(invoice.id, actor=self.actor)
        )
        if not ok or not isinstance(detail, PurchaseDetail):
            return
        if detail.status != "posted":
            warning(self, "سداد", "لا يمكن سداد فاتورة غير مرحّلة")
            return
        if detail.due_total <= Money.zero():
            warning(self, "سداد", "لا يوجد مبلغ متبقٍ على هذه الفاتورة")
            return
        if SupplierPaymentDialog(
            self.container,
            detail.supplier_id,
            detail.supplier_name,
            self,
            invoice_id=detail.id,
        ).exec():
            self.refresh()


__all__ = ["PurchasesPage"]
