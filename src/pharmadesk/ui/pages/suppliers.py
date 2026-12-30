"""Suppliers: master-detail account, invoices, payments, statement and aging."""

from __future__ import annotations

import csv
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QGridLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QSpinBox,
    QSplitter,
    QTableWidget,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from pharmadesk.application.dto import (
    LedgerRow,
    PurchaseRow,
    SupplierAccount,
    SupplierAgingRow,
    SupplierOfferRow,
    SupplierRow,
    SupplierStatement,
)
from pharmadesk.application.ids import new_uid
from pharmadesk.application.permissions import (
    CASH_MOVEMENT,
    PURCHASES_POST,
    REPORTS_COST,
    SUPPLIER_PAYMENT_CREATE,
    SUPPLIER_STATEMENT_EXPORT,
)
from pharmadesk.application.purchasing_service import (
    payment_status_text,
    return_status_text,
    statement_entry_label,
)
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.domain.discount import discount_bp_from_text, discount_bp_text
from pharmadesk.domain.money import Money
from pharmadesk.ui.formatting import (
    money_text,
    offer_source_text,
    parse_money,
    unit_money_text,
)
from pharmadesk.ui.pages.base import BasePage
from pharmadesk.ui.pages.pos import ProductPickerDialog
from pharmadesk.ui.responsive import configure_splitter, make_flow_bar, set_expanding
from pharmadesk.ui.widgets import (
    Card,
    FormDialog,
    IsoDateEdit,
    MoneyEdit,
    PageHeader,
    SectionTitle,
    StatCard,
    attempt,
    attempt_value,
    configure_table,
    confirm,
    danger_button,
    fill_table,
    ghost_button,
    info,
    primary_button,
    select_table_row,
    selected_id,
    warning,
)

METHOD_LABELS = {
    "cash": "نقدي",
    "card": "بطاقة",
    "transfer": "تحويل بنكي",
    "cheque": "شيك",
    "wallet": "محفظة إلكترونية",
}

BASIS_LABELS = {
    "due_date": "تاريخ الاستحقاق",
    "invoice_date": "تاريخ الفاتورة",
    "mixed": "مختلط (استحقاق/فاتورة)",
}


def _method_text(method: str) -> str:
    return METHOD_LABELS.get(method, method)


def _ledger_sort_keys(rows: list[LedgerRow]) -> list[list[object]]:
    return [
        [
            row.business_date,
            row.entry_type,
            row.description,
            row.debit.amount,
            row.credit.amount,
            row.balance.amount,
        ]
        for row in rows
    ]


class SupplierDialog(FormDialog):
    def __init__(
        self,
        container: AppContainer,
        parent: QWidget | None = None,
        supplier: SupplierRow | None = None,
    ) -> None:
        super().__init__("تعديل مورد" if supplier else "مورد جديد", parent)
        self.container = container
        self.supplier = supplier
        self.saved = False
        self.resize(560, 480)
        form = QFormLayout()
        self.name = QLineEdit(supplier.name if supplier else "")
        self.phone = QLineEdit(supplier.phone if supplier else "")
        self.address = QLineEdit(supplier.address if supplier else "")
        self.tax_id = QLineEdit(supplier.tax_id if supplier else "")
        self.notes = QPlainTextEdit(supplier.notes if supplier else "")
        self.notes.setMinimumHeight(80)
        self.notes.setMaximumHeight(180)
        self.lead_time = QSpinBox()
        self.lead_time.setRange(0, 365)
        self.lead_time.setSpecialValueText("غير مسجلة")
        self.lead_time.setSuffix(" يوم")
        self.lead_time.setValue(supplier.lead_time_days if supplier else 0)
        self.lead_time.setToolTip(
            "مدة التوريد الفعلية من تاريخ الطلب إلى الاستلام. "
            "0 = غير معروفة، ولن يفترض النظام أي مدة."
        )
        self.opening = MoneyEdit()
        self.is_active = QCheckBox("المورد نشط")
        self.is_active.setChecked(supplier.is_active if supplier else True)
        form.addRow("اسم المورد *", self.name)
        form.addRow("الهاتف", self.phone)
        form.addRow("العنوان", self.address)
        form.addRow("الرقم الضريبي", self.tax_id)
        form.addRow("مدة التوريد", self.lead_time)
        form.addRow("ملاحظات داخلية", self.notes)
        if supplier is None:
            form.addRow("رصيد افتتاحي", self.opening)
        form.addRow("", self.is_active)
        self.form_host.addLayout(form)
        self.name.setFocus()

    def on_accept(self) -> None:
        name = self.name.text().strip()
        if not name:
            warning(self, "المورد", "اسم المورد مطلوب")
            return
        actor = self.container.require_actor()
        supplier = self.supplier
        notes = self.notes.toPlainText()
        if supplier is None:
            ok = attempt(
                self,
                lambda: self.container.purchasing.create_supplier(
                    actor,
                    name=name,
                    phone=self.phone.text(),
                    address=self.address.text(),
                    tax_id=self.tax_id.text(),
                    notes=notes,
                    opening_balance=self.opening.money(),
                    lead_time_days=self.lead_time.value(),
                ),
            )
        else:
            ok = attempt(
                self,
                lambda: self.container.purchasing.update_supplier(
                    actor,
                    supplier.id,
                    name=name,
                    phone=self.phone.text(),
                    address=self.address.text(),
                    tax_id=self.tax_id.text(),
                    is_active=self.is_active.isChecked(),
                    notes=notes,
                    lead_time_days=self.lead_time.value(),
                ),
            )
        if ok:
            self.saved = True
            self.accept()


class SupplierPaymentDialog(FormDialog):
    """Record a supplier payment with manual allocation or an optional FIFO hint."""

    def __init__(
        self,
        container: AppContainer,
        supplier_id: int,
        supplier_name: str,
        parent: QWidget | None = None,
        *,
        invoice_id: int | None = None,
    ) -> None:
        super().__init__(f"تسجيل دفعة — {supplier_name}", parent)
        self.container = container
        self.supplier_id = supplier_id
        self.invoice_id = invoice_id
        self._idempotency_key = new_uid()
        self._loading = True
        self._invoices: list[PurchaseRow] = []
        self.resize(900, 620)

        _ok, account = attempt_value(
            self,
            lambda: container.purchasing.supplier_account(
                supplier_id, actor=container.require_actor()
            ),
        )
        _ok_invoices, invoices = attempt_value(
            self,
            lambda: container.purchasing.list_open_invoices(
                supplier_id, actor=container.require_actor()
            ),
        )
        self._invoices = list(invoices or [])
        if invoice_id is not None:
            target = next((row for row in self._invoices if row.id == invoice_id), None)
            if target is not None:
                self.amount = MoneyEdit()
                self.amount.set_money(target.due_total)
            else:
                self.amount = MoneyEdit()
        else:
            self.amount = MoneyEdit()

        form = QFormLayout()
        self.balance_label = QLabel(
            money_text(account.balance) if isinstance(account, SupplierAccount) else "—"
        )
        self.amount.textChanged.connect(self._refresh_totals)
        self.method = QComboBox()
        for code in ("cash", "card", "transfer", "cheque", "wallet"):
            self.method.addItem(_method_text(code), code)
        self.reference = QLineEdit()
        self.reference.setPlaceholderText("مرجع التحويل/الشيك إن وجد")
        self.notes = QLineEdit()
        form.addRow("المورد", QLabel(supplier_name))
        form.addRow("الرصيد المستحق", self.balance_label)
        form.addRow("مبلغ الدفعة *", self.amount)
        form.addRow("طريقة الدفع", self.method)
        form.addRow("المرجع", self.reference)
        form.addRow("ملاحظات", self.notes)
        self.form_host.addLayout(form)

        self.form_host.addWidget(SectionTitle("تخصيص الدفعة على الفواتير المفتوحة"))
        buttons_row = make_flow_bar()
        fifo_button = ghost_button("اقتراح توزيع FIFO")
        fifo_button.clicked.connect(self._auto_fifo)
        clear_button = ghost_button("تصفير التخصيص")
        clear_button.clicked.connect(self._clear_allocations)
        self.summary = QLabel("المخصص: 0.00 | غير المخصص: 0.00")
        self.summary.setObjectName("Muted")
        self.summary.setWordWrap(True)
        buttons_row.addWidget(fifo_button)
        buttons_row.addWidget(clear_button)
        buttons_row.addStretch(1)
        buttons_row.addWidget(self.summary)
        self.form_host.addWidget(buttons_row)

        self.table = QTableWidget()
        configure_table(
            self.table,
            [
                "الفاتورة",
                "فاتورة المورد",
                "التاريخ",
                "الاستحقاق",
                "الإجمالي",
                "المدفوع",
                "المتبقي",
                "التخصيص",
            ],
            stretch=(0,),
        )
        self.table.setEditTriggers(
            QAbstractItemView.EditTrigger.DoubleClicked
            | QAbstractItemView.EditTrigger.SelectedClicked
            | QAbstractItemView.EditTrigger.EditKeyPressed
        )
        self.table.itemChanged.connect(self._refresh_totals)
        self.form_host.addWidget(self.table, 1)
        self._fill_invoices()
        self._loading = False
        self._refresh_totals()
        self.amount.setFocus()

    def _fill_invoices(self) -> None:
        self._loading = True
        rows: list[list[str]] = []
        keys: list[list[object]] = []
        for invoice in self._invoices:
            allocation = Money.zero()
            if self.invoice_id == invoice.id:
                allocation = invoice.due_total
            rows.append(
                [
                    invoice.doc_no,
                    invoice.supplier_invoice_no,
                    invoice.invoice_date,
                    invoice.due_date or "—",
                    money_text(invoice.total),
                    money_text(invoice.paid_total),
                    money_text(invoice.due_total),
                    money_text(allocation),
                ]
            )
            keys.append(
                [
                    invoice.doc_no,
                    invoice.supplier_invoice_no,
                    invoice.invoice_date,
                    invoice.due_date or "",
                    invoice.total.amount,
                    invoice.paid_total.amount,
                    invoice.due_total.amount,
                    allocation.amount,
                ]
            )
        fill_table(
            self.table,
            rows,
            row_ids=[invoice.id for invoice in self._invoices],
            sort_keys=keys,
        )
        for row in range(self.table.rowCount()):
            item = self.table.item(row, 7)
            if item is not None:
                item.setFlags(item.flags() | Qt.ItemFlag.ItemIsEditable)
        self._loading = False

    def _row_allocations(self) -> list[tuple[int, Money]]:
        allocations: list[tuple[int, Money]] = []
        for row in range(self.table.rowCount()):
            item = self.table.item(row, 7)
            if item is None:
                continue
            text = item.text().strip()
            if not text:
                continue
            value = parse_money(text)
            if value <= Money.zero():
                continue
            invoice_id = self.table.item(row, 0)
            if invoice_id is None:
                continue
            raw_id = invoice_id.data(Qt.ItemDataRole.UserRole)
            allocations.append((int(raw_id), value))
        return allocations

    def _refresh_totals(self, *_args: object) -> None:
        if self._loading:
            return
        try:
            amount = self.amount.money()
        except ValueError:
            amount = Money.zero()
        try:
            allocations = self._row_allocations()
        except ValueError:
            self.summary.setText("تخصيص غير صالح — استخدم أرقامًا فقط")
            return
        allocated = Money.zero()
        for _invoice_id, value in allocations:
            allocated = allocated + value
        unallocated = amount - allocated
        self.summary.setText(
            f"المخصص: {money_text(allocated)} | غير المخصص: {money_text(unallocated)}"
        )

    def _auto_fifo(self) -> None:
        try:
            remaining = self.amount.money()
        except ValueError:
            warning(self, "سداد", "أدخل مبلغًا صحيحًا أولًا")
            return
        self._loading = True
        for invoice, row in zip(self._invoices, range(self.table.rowCount()), strict=False):
            applied = invoice.due_total if invoice.due_total <= remaining else remaining
            if applied < Money.zero():
                applied = Money.zero()
            item = self.table.item(row, 7)
            if item is not None:
                item.setText(money_text(applied))
            remaining = remaining - applied
            if remaining <= Money.zero():
                remaining = Money.zero()
        self._loading = False
        self._refresh_totals()

    def _clear_allocations(self) -> None:
        self._loading = True
        for row in range(self.table.rowCount()):
            item = self.table.item(row, 7)
            if item is not None:
                item.setText("0.00")
        self._loading = False
        self._refresh_totals()

    def on_accept(self) -> None:
        try:
            amount = self.amount.money()
            allocations = self._row_allocations()
        except ValueError as exc:
            warning(self, "سداد", str(exc))
            return
        if amount <= Money.zero():
            warning(self, "سداد", "مبلغ الدفعة يجب أن يكون أكبر من صفر")
            return
        allocated = Money.zero()
        for _invoice_id, value in allocations:
            allocated = allocated + value
        if allocated > amount:
            warning(self, "سداد", "إجمالي التخصيص أكبر من مبلغ الدفعة")
            return
        if allocated > Money.zero() and not confirm(
            self,
            "تأكيد السداد",
            "هل تريد تسجيل الدفعة وتخصيصها على الفواتير المحددة؟",
        ):
            return
        if (
            amount > Money.zero()
            and allocated < amount
            and not confirm(
                self,
                "مبلغ غير مخصص",
                "الجزء غير المخصص سيظل رصيدًا دائنًا للمورد. هل تريد المتابعة؟",
            )
        ):
            return
        ok = attempt(
            self,
            lambda: self.container.purchasing.pay_supplier(
                self.container.require_actor(),
                supplier_id=self.supplier_id,
                amount=amount,
                method=str(self.method.currentData()),
                reference=self.reference.text(),
                notes=self.notes.text(),
                manual_allocations=allocations,
                auto_allocate=False,
                idempotency_key=self._idempotency_key,
            ),
        )
        if ok:
            self.accept()


class SupplierCreditApplyDialog(FormDialog):
    """Settle available supplier credit against one open invoice."""

    def __init__(
        self,
        container: AppContainer,
        supplier_id: int,
        supplier_name: str,
        available_credit: Money,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(f"تسوية رصيد دائن — {supplier_name}", parent)
        self.container = container
        self.supplier_id = supplier_id
        self.available_credit = available_credit
        self._idempotency_key = new_uid()
        self._invoices: list[PurchaseRow] = []
        self.resize(640, 330)
        ok, invoices = attempt_value(
            self,
            lambda: container.purchasing.list_open_invoices(
                supplier_id, actor=container.require_actor()
            ),
        )
        if ok and invoices is not None:
            self._invoices = list(invoices)
        form = QFormLayout()
        form.addRow("المورد", QLabel(supplier_name))
        form.addRow("الرصيد الدائن المتاح", QLabel(money_text(available_credit)))
        self.invoice = QComboBox()
        for invoice in self._invoices:
            self.invoice.addItem(
                f"{invoice.doc_no} — المتبقي {money_text(invoice.due_total)}", invoice.id
            )
        self.amount = MoneyEdit()
        self.notes = QLineEdit()
        self.invoice.currentIndexChanged.connect(self._invoice_changed)
        form.addRow("الفاتورة المستهدفة *", self.invoice)
        form.addRow("مبلغ التسوية *", self.amount)
        form.addRow("ملاحظات", self.notes)
        self.hint = QLabel("تُستهلك الدائنات الأقدم أولًا FIFO دون حركة خزينة أو قيد دفتر.")
        self.hint.setObjectName("Muted")
        self.hint.setWordWrap(True)
        form.addRow("", self.hint)
        self.form_host.addLayout(form)
        self._invoice_changed()

    def _selected_invoice(self) -> PurchaseRow | None:
        invoice_id = self.invoice.currentData()
        if invoice_id is None:
            return None
        return next((row for row in self._invoices if row.id == int(invoice_id)), None)

    def _invoice_changed(self, *_args: object) -> None:
        invoice = self._selected_invoice()
        if invoice is None:
            self.amount.setText("")
            return
        suggested = (
            invoice.due_total
            if invoice.due_total <= self.available_credit
            else self.available_credit
        )
        self.amount.set_money(suggested)

    def on_accept(self) -> None:
        invoice = self._selected_invoice()
        if invoice is None:
            warning(self, "رصيد دائن", "لا توجد فاتورة شراء مفتوحة لهذا المورد")
            return
        try:
            amount = self.amount.money()
        except ValueError as exc:
            warning(self, "رصيد دائن", str(exc))
            return
        if amount <= Money.zero():
            warning(self, "رصيد دائن", "مبلغ التسوية يجب أن يكون أكبر من صفر")
            return
        if amount > self.available_credit:
            warning(self, "رصيد دائن", "المبلغ أكبر من الرصيد الدائن المتاح")
            return
        if amount > invoice.due_total:
            warning(self, "رصيد دائن", "المبلغ أكبر من المتبقي على الفاتورة")
            return
        ok = attempt(
            self,
            lambda: self.container.purchasing.apply_supplier_credit(
                self.container.require_actor(),
                supplier_id=self.supplier_id,
                amount=amount,
                manual_allocations=[(invoice.id, amount)],
                notes=self.notes.text(),
                idempotency_key=self._idempotency_key,
            ),
        )
        if ok:
            self.accept()


class SupplierCreditRefundDialog(FormDialog):
    """Refund available supplier credit in cash from the open shift."""

    def __init__(
        self,
        container: AppContainer,
        supplier_id: int,
        supplier_name: str,
        available_credit: Money,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(f"استرداد رصيد دائن — {supplier_name}", parent)
        self.container = container
        self.supplier_id = supplier_id
        self.available_credit = available_credit
        self._idempotency_key = new_uid()
        self.resize(580, 300)
        form = QFormLayout()
        form.addRow("المورد", QLabel(supplier_name))
        form.addRow("الرصيد الدائن المتاح", QLabel(money_text(available_credit)))
        self.amount = MoneyEdit()
        self.amount.set_money(available_credit)
        self.reference = QLineEdit()
        self.reference.setPlaceholderText("مرجع الإيصال/الصرف إن وجد")
        self.notes = QLineEdit()
        form.addRow("مبلغ الاسترداد *", self.amount)
        form.addRow("المرجع", self.reference)
        form.addRow("ملاحظات", self.notes)
        hint = QLabel("يتطلب وردية خزينة مفتوحة؛ يُسجل كحركة نقدية داخلة وقيد credit_refund مدين.")
        hint.setObjectName("Muted")
        hint.setWordWrap(True)
        form.addRow("", hint)
        self.form_host.addLayout(form)

    def on_accept(self) -> None:
        try:
            amount = self.amount.money()
        except ValueError as exc:
            warning(self, "استرداد رصيد", str(exc))
            return
        if amount <= Money.zero():
            warning(self, "استرداد رصيد", "مبلغ الاسترداد يجب أن يكون أكبر من صفر")
            return
        if amount > self.available_credit:
            warning(self, "استرداد رصيد", "المبلغ أكبر من الرصيد الدائن المتاح")
            return
        if not confirm(
            self,
            "تأكيد الاسترداد",
            f"سيتم صرف {money_text(amount)} نقدًا للمورد وتسجيله كاسترداد رصيد دائن. "
            "هل تريد المتابعة؟",
        ):
            return
        ok = attempt(
            self,
            lambda: self.container.purchasing.refund_supplier_credit(
                self.container.require_actor(),
                supplier_id=self.supplier_id,
                amount=amount,
                reference=self.reference.text(),
                notes=self.notes.text(),
                idempotency_key=self._idempotency_key,
            ),
        )
        if ok:
            self.accept()


class SupplierOfferDialog(FormDialog):
    """Create or overwrite a manual supplier discount offer."""

    def __init__(
        self,
        container: AppContainer,
        parent: QWidget | None = None,
        offer: SupplierOfferRow | None = None,
        *,
        supplier_id: int | None = None,
    ) -> None:
        super().__init__(
            "تعديل عرض مورد" if offer is not None else "عرض سعر مورد جديد",
            parent,
        )
        self.container = container
        self.offer = offer
        self.saved = False
        self.product_id: int | None = offer.product_id if offer is not None else None
        self.product_name: str = offer.product_name if offer is not None else ""
        self.resize(620, 480)
        form = QFormLayout()

        self.supplier = QComboBox()
        selected_supplier = (
            supplier_id
            if supplier_id is not None
            else (offer.supplier_id if offer is not None else None)
        )
        ok, suppliers = attempt_value(
            self,
            lambda: container.purchasing.list_suppliers(
                actor=container.require_actor()
            ),
        )
        if ok and suppliers is not None:
            for supplier in suppliers:
                self.supplier.addItem(supplier.name, supplier.id)
        if selected_supplier is not None:
            index = self.supplier.findData(selected_supplier)
            if index >= 0:
                self.supplier.setCurrentIndex(index)
        if offer is not None:
            self.supplier.setEnabled(False)
        form.addRow("المورد *", self.supplier)

        product_row = make_flow_bar()
        self.product_label = QLabel(self.product_name or "لم يتم اختيار صنف")
        self.product_label.setWordWrap(True)
        self.product_button = ghost_button("اختيار صنف")
        self.product_button.clicked.connect(self._pick_product)
        if offer is not None:
            self.product_button.setVisible(False)
        product_row.addWidget(self.product_label, 1)
        product_row.addWidget(self.product_button)
        form.addRow("الصنف *", product_row)

        self.discount = QLineEdit(
            discount_bp_text(offer.best_discount_bp) if offer is not None else ""
        )
        self.discount.setPlaceholderText("مثال: 22 أو 12.5")
        self.discount.setAlignment(Qt.AlignmentFlag.AlignCenter)
        form.addRow("نسبة الخصم % *", self.discount)

        self.cost = MoneyEdit()
        if offer is not None and offer.lowest_unit_cost_base is not None:
            self.cost.set_money(offer.lowest_unit_cost_base)
        self.cost.setPlaceholderText("اختياري — لكل وحدة أساسية")
        form.addRow("أقل تكلفة شراء", self.cost)

        self.offer_date = IsoDateEdit()
        if offer is not None and offer.last_purchase_date:
            self.offer_date.set_iso(offer.last_purchase_date)
        form.addRow("تاريخ العرض", self.offer_date)

        self.notes = QLineEdit(offer.notes if offer is not None else "")
        form.addRow("ملاحظات", self.notes)
        hint = QLabel(
            "يُستخدم الخصم الأعلى أولًا عند ترتيب الموردين في تخطيط المشتريات. "
            "ترك التكلفة فارغة يعني الاعتماد على نسبة الخصم فقط."
        )
        hint.setObjectName("Muted")
        hint.setWordWrap(True)
        form.addRow("", hint)
        self.form_host.addLayout(form)
        self.discount.setFocus()

    def _pick_product(self) -> None:
        picker = ProductPickerDialog(
            self.container, "", self, title="اختيار صنف لعرض السعر"
        )
        if picker.exec() and picker.selected_product_id is not None:
            self.product_id = picker.selected_product_id
            self.product_name = picker.selected_product_name
            self.product_label.setText(self.product_name)

    def on_accept(self) -> None:
        supplier_id = self.supplier.currentData()
        if supplier_id is None:
            warning(self, "عرض المورد", "اختر المورد")
            return
        product_id = self.product_id
        if product_id is None:
            warning(self, "عرض المورد", "اختر الصنف")
            return
        try:
            discount_bp = discount_bp_from_text(self.discount.text())
        except Exception:
            warning(
                self,
                "عرض المورد",
                "نسبة الخصم يجب أن تكون رقمًا بين 0 و100 (مثال: 22 أو 12.5)",
            )
            return
        try:
            cost = self.cost.money() if self.cost.text().strip() else None
        except Exception as exc:
            warning(self, "عرض المورد", str(exc))
            return
        ok = attempt(
            self,
            lambda: self.container.purchasing.record_supplier_offer(
                self.container.require_actor(),
                supplier_id=int(supplier_id),
                product_id=product_id,
                discount_bp=discount_bp,
                lowest_unit_cost_base=cost,
                purchase_date=self.offer_date.iso(),
                notes=self.notes.text(),
            ),
        )
        if ok:
            self.saved = True
            self.accept()


class SupplierOffersDialog(FormDialog):
    """Browse, filter and manage manual supplier discount offers."""

    def __init__(
        self,
        container: AppContainer,
        parent: QWidget | None = None,
        *,
        supplier_id: int | None = None,
    ) -> None:
        super().__init__("عروض أسعار الموردين", parent)
        self.container = container
        self._rows: list[SupplierOfferRow] = []
        self.show_cost = container.require_actor().can(REPORTS_COST)
        self.resize(1040, 620)

        toolbar = make_flow_bar()
        toolbar.addWidget(QLabel("المورد"))
        self.supplier_filter = QComboBox()
        self.supplier_filter.setMinimumWidth(180)
        self.supplier_filter.addItem("كل الموردين", None)
        ok, suppliers = attempt_value(
            self,
            lambda: container.purchasing.list_suppliers(
                actor=container.require_actor()
            ),
        )
        if ok and suppliers is not None:
            for supplier in suppliers:
                self.supplier_filter.addItem(supplier.name, supplier.id)
        if supplier_id is not None:
            index = self.supplier_filter.findData(supplier_id)
            if index >= 0:
                self.supplier_filter.setCurrentIndex(index)
        self.supplier_filter.currentIndexChanged.connect(lambda _index: self.refresh())
        self.search = QLineEdit()
        self.search.setPlaceholderText("ابحث باسم الصنف أو المورد")
        self.search.setMinimumWidth(200)
        set_expanding(self.search)
        self.search.textChanged.connect(lambda _text: self.refresh())
        refresh_button = ghost_button("تحديث")
        refresh_button.clicked.connect(self.refresh)
        toolbar.addWidget(self.supplier_filter)
        toolbar.addWidget(self.search, 1)
        toolbar.addWidget(refresh_button)
        self.form_host.addWidget(toolbar)

        actions = make_flow_bar()
        self.add_button = primary_button("عرض جديد")
        self.add_button.clicked.connect(self._add)
        self.edit_button = ghost_button("تعديل")
        self.edit_button.clicked.connect(self._edit)
        self.delete_button = danger_button("حذف")
        self.delete_button.clicked.connect(self._delete)
        actions.addWidget(self.add_button)
        actions.addWidget(self.edit_button)
        actions.addWidget(self.delete_button)
        actions.addStretch(1)
        self.form_host.addWidget(actions)
        can_post = container.require_actor().can(PURCHASES_POST)
        self.add_button.setVisible(can_post)
        self.edit_button.setVisible(can_post)
        self.delete_button.setVisible(can_post)

        self.summary = QLabel("")
        self.summary.setObjectName("Muted")
        self.summary.setWordWrap(True)
        self.form_host.addWidget(self.summary)

        self._headers = ["المورد", "الصنف", "أفضل خصم", "آخر خصم"]
        if self.show_cost:
            self._headers.append("أقل تكلفة شراء")
        self._headers.extend(["آخر شراء", "المصدر", "ملاحظات"])
        self.table = QTableWidget()
        configure_table(
            self.table,
            self._headers,
            stretch=(1, len(self._headers) - 1),
        )
        self.table.doubleClicked.connect(lambda _index: self._edit())
        self.form_host.addWidget(self.table, 1)
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setText("إغلاق")
        self.buttons.button(QDialogButtonBox.StandardButton.Cancel).setVisible(False)
        self.refresh()

    def refresh(self) -> None:
        ok, rows = attempt_value(
            self,
            lambda: self.container.purchasing.list_supplier_offers(
                self.container.require_actor(),
                supplier_id=self.supplier_filter.currentData(),
                text=self.search.text(),
            ),
        )
        if not ok or rows is None:
            return
        self._rows = list(rows)
        display: list[list[str]] = []
        for offer in self._rows:
            values = [
                offer.supplier_name,
                offer.product_name,
                discount_bp_text(offer.best_discount_bp),
                discount_bp_text(offer.last_discount_bp),
            ]
            if self.show_cost:
                values.append(
                    unit_money_text(offer.lowest_unit_cost_base)
                    if offer.lowest_unit_cost_base is not None
                    else "—"
                )
            values.extend(
                [
                    offer.last_purchase_date or "—",
                    offer_source_text(offer.source),
                    offer.notes or "—",
                ]
            )
            display.append(values)
        fill_table(
            self.table,
            display,
            row_ids=[offer.id for offer in self._rows],
        )
        self.summary.setText(
            f"عدد العروض: {len(self._rows)} — مرتبة حسب الصنف ثم أعلى خصم."
        )

    def _selected_offer(self) -> SupplierOfferRow | None:
        offer_id = selected_id(self.table)
        if offer_id is None:
            warning(self, "عروض الأسعار", "اختر عرضًا من القائمة")
            return None
        return next((row for row in self._rows if row.id == offer_id), None)

    def _add(self) -> None:
        supplier_id = self.supplier_filter.currentData()
        dialog = SupplierOfferDialog(
            self.container,
            self,
            supplier_id=int(supplier_id) if supplier_id is not None else None,
        )
        if dialog.exec() and dialog.saved:
            self.refresh()

    def _edit(self) -> None:
        offer = self._selected_offer()
        if offer is None:
            return
        dialog = SupplierOfferDialog(self.container, self, offer)
        if dialog.exec() and dialog.saved:
            self.refresh()

    def _delete(self) -> None:
        offer = self._selected_offer()
        if offer is None:
            return
        if not confirm(
            self,
            "حذف عرض سعر",
            f"حذف عرض {offer.supplier_name} للصنف «{offer.product_name}» "
            f"(خصم {discount_bp_text(offer.best_discount_bp)})؟",
        ):
            return
        ok = attempt(
            self,
            lambda: self.container.purchasing.delete_supplier_offer(
                self.container.require_actor(), offer.id
            ),
        )
        if ok:
            self.refresh()


class StatementPanel(QWidget):
    """Statement filters, running-balance table, CSV export and printing."""

    def __init__(
        self,
        container: AppContainer,
        supplier_id: int,
        supplier_name: str,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.container = container
        self.supplier_id = supplier_id
        self.supplier_name = supplier_name
        self._statement: SupplierStatement | None = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)

        filters = make_flow_bar()
        self.date_from = IsoDateEdit()
        self.date_from.setDate(self.date_from.date().addYears(-1))
        self.date_to = IsoDateEdit()
        self.entry_type = QComboBox()
        for code, label in (
            ("all", "كل الحركات"),
            ("purchase", "فواتير الشراء"),
            ("payment", "المدفوعات"),
            ("return", "مرتجعات الشراء"),
            ("return_reversal", "عكس مرتجعات الشراء"),
            ("payment_reversal", "عكس الدفعات"),
            ("credit_refund", "استرداد رصيد دائن"),
            ("opening", "الرصيد الافتتاحي"),
            ("adjustment", "التسويات"),
        ):
            self.entry_type.addItem(label, code)
        refresh_button = ghost_button("تحديث")
        refresh_button.clicked.connect(self.refresh)
        self.export_button = ghost_button("تصدير CSV")
        self.export_button.clicked.connect(self._export)
        self.print_button = ghost_button("طباعة")
        self.print_button.clicked.connect(self._print)
        filters.addWidget(QLabel("من"))
        filters.addWidget(self.date_from)
        filters.addWidget(QLabel("إلى"))
        filters.addWidget(self.date_to)
        filters.addWidget(QLabel("النوع"))
        filters.addWidget(self.entry_type)
        filters.addWidget(refresh_button)
        filters.addWidget(self.export_button)
        filters.addWidget(self.print_button)
        filters.addStretch(1)
        layout.addWidget(filters)

        self.summary = QLabel("")
        self.summary.setObjectName("Muted")
        self.summary.setWordWrap(True)
        layout.addWidget(self.summary)

        self.table = QTableWidget()
        configure_table(
            self.table,
            ["التاريخ", "النوع", "البيان", "مدين", "دائن", "الرصيد"],
            stretch=(2,),
        )
        layout.addWidget(self.table, 1)

        can_export = self.container.require_actor().can(SUPPLIER_STATEMENT_EXPORT)
        self.export_button.setVisible(can_export)
        self.print_button.setVisible(can_export)
        self.refresh()

    def _filters(self) -> tuple[str, str, str]:
        return self.date_from.iso(), self.date_to.iso(), str(self.entry_type.currentData())

    def refresh(self) -> None:
        date_from, date_to, entry_type = self._filters()
        ok, statement = attempt_value(
            self,
            lambda: self.container.purchasing.statement(
                self.container.require_actor(),
                self.supplier_id,
                date_from=date_from,
                date_to=date_to,
                entry_type=entry_type,
            ),
        )
        if not ok or not isinstance(statement, SupplierStatement):
            return
        self._statement = statement
        rows: list[list[str]] = [
            [
                date_from,
                "رصيد افتتاحي",
                "رصيد ما قبل الفترة",
                "",
                "",
                money_text(statement.opening_balance),
            ]
        ]
        rows.extend(
            [
                [
                    row.business_date,
                    statement_entry_label(row.entry_type),
                    row.description,
                    money_text(row.debit) if row.debit > Money.zero() else "",
                    money_text(row.credit) if row.credit > Money.zero() else "",
                    money_text(row.balance),
                ]
                for row in statement.rows
            ]
        )
        keys: list[list[object]] = [
            [
                date_from,
                "opening",
                "",
                Money.zero().amount,
                Money.zero().amount,
                statement.opening_balance.amount,
            ]
        ]
        keys.extend(_ledger_sort_keys(list(statement.rows)))
        fill_table(self.table, rows, sort_keys=keys)
        self.table.setSortingEnabled(True)
        self.summary.setText(
            f"الرصيد الافتتاحي: {money_text(statement.opening_balance)} | "
            f"مدين: {money_text(statement.total_debit)} | "
            f"دائن: {money_text(statement.total_credit)} | "
            f"الرصيد الختامي: {money_text(statement.closing_balance)}"
        )

    def _export(self) -> None:
        date_from, date_to, entry_type = self._filters()
        ok, statement = attempt_value(
            self,
            lambda: self.container.purchasing.statement_for_export(
                self.container.require_actor(),
                self.supplier_id,
                date_from=date_from,
                date_to=date_to,
                entry_type=entry_type,
            ),
        )
        if not ok or not isinstance(statement, SupplierStatement):
            return
        suggested = f"statement-{self.supplier_id}-{date_from}_{date_to}.csv"
        target, _filter = QFileDialog.getSaveFileName(
            self, "تصدير كشف الحساب", suggested, "CSV (*.csv)"
        )
        if not target:
            return
        path = Path(target)
        if path.suffix.lower() != ".csv":
            path = path.with_suffix(".csv")
        try:
            with path.open("w", encoding="utf-8-sig", newline="") as handle:
                writer = csv.writer(handle)
                writer.writerow(["التاريخ", "النوع", "البيان", "مدين", "دائن", "الرصيد"])
                writer.writerow(
                    [
                        date_from,
                        "رصيد افتتاحي",
                        "رصيد ما قبل الفترة",
                        "",
                        "",
                        str(statement.opening_balance.amount),
                    ]
                )
                for row in statement.rows:
                    writer.writerow(
                        [
                            row.business_date,
                            statement_entry_label(row.entry_type),
                            row.description,
                            str(row.debit.amount) if row.debit > Money.zero() else "",
                            str(row.credit.amount) if row.credit > Money.zero() else "",
                            str(row.balance.amount),
                        ]
                    )
        except OSError as exc:
            warning(self, "تصدير", f"تعذر كتابة الملف: {exc}")
            return
        info(self, "تصدير", f"تم تصدير كشف الحساب إلى:\n{path}")

    def _print(self) -> None:
        if self._statement is None:
            return
        try:
            from PySide6.QtGui import QTextDocument
            from PySide6.QtPrintSupport import QPrintDialog, QPrinter
        except ImportError:
            warning(self, "طباعة", "طباعة الكشف غير متاحة على هذا النظام")
            return
        statement = self._statement
        parts = [
            "<html dir='rtl'><head><meta charset='utf-8'></head><body>",
            f"<h2>كشف حساب — {self.supplier_name}</h2>",
            f"<p>الفترة: {self.date_from.iso()} إلى {self.date_to.iso()}</p>",
            "<table border='1' cellspacing='0' cellpadding='4' width='100%'>",
            "<tr><th>التاريخ</th><th>النوع</th><th>البيان</th><th>مدين</th><th>دائن</th><th>الرصيد</th></tr>",
            (
                f"<tr><td>{self.date_from.iso()}</td><td>رصيد افتتاحي</td>"
                f"<td>رصيد ما قبل الفترة</td><td></td><td></td>"
                f"<td>{money_text(statement.opening_balance)}</td></tr>"
            ),
        ]
        for row in statement.rows:
            parts.append(
                "<tr>"
                f"<td>{row.business_date}</td>"
                f"<td>{statement_entry_label(row.entry_type)}</td>"
                f"<td>{row.description}</td>"
                f"<td>{money_text(row.debit) if row.debit > Money.zero() else ''}</td>"
                f"<td>{money_text(row.credit) if row.credit > Money.zero() else ''}</td>"
                f"<td>{money_text(row.balance)}</td>"
                "</tr>"
            )
        parts.append(
            f"<tr><th colspan='5'>الرصيد الختامي</th>"
            f"<th>{money_text(statement.closing_balance)}</th></tr>"
        )
        parts.append("</table></body></html>")
        document = QTextDocument()
        document.setHtml("".join(parts))
        printer = QPrinter(QPrinter.PrinterMode.HighResolution)
        dialog = QPrintDialog(printer, self)
        if dialog.exec():
            document.print_(printer)


class StatementDialog(FormDialog):
    def __init__(
        self,
        container: AppContainer,
        supplier: SupplierRow,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(f"كشف حساب — {supplier.name}", parent)
        self.resize(980, 620)
        self.panel = StatementPanel(container, supplier.id, supplier.name, self)
        self.form_host.addWidget(self.panel)
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setText("إغلاق")
        self.buttons.button(QDialogButtonBox.StandardButton.Cancel).setVisible(False)


class SupplierAgingDialog(FormDialog):
    def __init__(self, container: AppContainer, parent: QWidget | None = None) -> None:
        super().__init__("أعمار ديون الموردين", parent)
        self.container = container
        self.resize(1000, 560)
        self._rows: list[SupplierAgingRow] = []
        filters = make_flow_bar()
        self.as_of = IsoDateEdit()
        self.as_of.set_iso(container.clock.today().isoformat())
        refresh_button = primary_button("تحديث")
        refresh_button.clicked.connect(self.refresh)
        filters.addWidget(QLabel("حتى تاريخ"))
        filters.addWidget(self.as_of)
        filters.addWidget(refresh_button)
        filters.addStretch(1)
        self.form_host.addWidget(filters)
        self.basis_label = QLabel("")
        self.basis_label.setObjectName("Muted")
        self.basis_label.setWordWrap(True)
        self.form_host.addWidget(self.basis_label)
        self.table = QTableWidget()
        configure_table(
            self.table,
            [
                "المورد",
                "الرصيد",
                "غير مستحق",
                "1-30",
                "31-60",
                "61-90",
                "أكثر من 90",
                "أساس الحساب",
                "فواتير",
            ],
            stretch=(0,),
        )
        self.form_host.addWidget(self.table, 1)
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setText("إغلاق")
        self.buttons.button(QDialogButtonBox.StandardButton.Cancel).setVisible(False)
        self.refresh()

    def refresh(self) -> None:
        ok, rows = attempt_value(
            self,
            lambda: self.container.purchasing.supplier_aging(
                self.container.require_actor(), as_of=self.as_of.iso()
            ),
        )
        if not ok or rows is None:
            return
        self._rows = list(rows)
        fill_table(
            self.table,
            [
                [
                    row.supplier_name,
                    money_text(row.balance),
                    money_text(row.not_due),
                    money_text(row.days_1_30),
                    money_text(row.days_31_60),
                    money_text(row.days_61_90),
                    money_text(row.over_90),
                    BASIS_LABELS.get(row.basis, row.basis),
                    str(row.invoice_count),
                ]
                for row in rows
            ],
            sort_keys=[
                [
                    row.supplier_name,
                    row.balance.amount,
                    row.not_due.amount,
                    row.days_1_30.amount,
                    row.days_31_60.amount,
                    row.days_61_90.amount,
                    row.over_90.amount,
                    row.basis,
                    row.invoice_count,
                ]
                for row in rows
            ],
        )
        self.table.setSortingEnabled(True)
        total_over = Money.zero()
        for row in rows:
            total_over = total_over + row.over_90
        self.basis_label.setText(
            "الأساس: تاريخ الاستحقاق عند توفره، وإلا تاريخ الفاتورة. "
            f"إجمالي المتأخر أكثر من 90 يومًا: {money_text(total_over)}"
        )


class SuppliersPage(BasePage):
    def __init__(self, container: AppContainer, parent: QWidget | None = None) -> None:
        super().__init__(container, parent)
        self._all_rows: list[SupplierRow] = []
        self._rows: list[SupplierRow] = []
        self._account: SupplierAccount | None = None
        self._loading = False

        header = PageHeader("الموردون", "الحساب المالي، الفواتير، المدفوعات وكشوف الحساب")
        self.add_button = primary_button("مورد جديد")
        self.add_button.clicked.connect(self._add)
        self.edit_button = ghost_button("تعديل")
        self.edit_button.clicked.connect(self._edit)
        self.pay_button = primary_button("تسجيل دفعة")
        self.pay_button.clicked.connect(self._pay)
        self.apply_credit_button = ghost_button("تسوية رصيد دائن")
        self.apply_credit_button.clicked.connect(self._apply_credit)
        self.refund_credit_button = ghost_button("استرداد رصيد نقدي")
        self.refund_credit_button.clicked.connect(self._refund_credit)
        self.invoice_button = ghost_button("فاتورة شراء")
        self.invoice_button.clicked.connect(self._new_invoice)
        self.statement_button = ghost_button("كشف الحساب")
        self.statement_button.clicked.connect(self._statement)
        self.aging_button = ghost_button("أعمار الديون")
        self.aging_button.clicked.connect(self._aging)
        self.offers_button = ghost_button("عروض الأسعار")
        self.offers_button.clicked.connect(self._offers)
        for button in (
            self.add_button,
            self.edit_button,
            self.pay_button,
            self.apply_credit_button,
            self.refund_credit_button,
            self.invoice_button,
            self.statement_button,
            self.aging_button,
            self.offers_button,
        ):
            header.add_action(button)
        self.root.addWidget(header)

        toolbar = make_flow_bar()
        self.search = QLineEdit()
        self.search.setProperty("scanner_passthrough", True)
        self.search.setPlaceholderText("ابحث باسم المورد أو الهاتف")
        self.search.setMinimumWidth(220)
        set_expanding(self.search)
        self.search.textChanged.connect(self._filter)
        search_button = primary_button("بحث")
        search_button.clicked.connect(self._filter)
        toolbar.addWidget(self.search, 1)
        toolbar.addWidget(search_button)
        self.root.addWidget(toolbar)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setObjectName("SuppliersSplitter")

        left = Card()
        left.setMinimumWidth(150)
        left.body.addWidget(SectionTitle("قائمة الموردين"))
        self.table = QTableWidget()
        configure_table(
            self.table,
            ["المورد", "المستحق", "الحالة"],
            stretch=(0,),
        )
        self.table.itemSelectionChanged.connect(self._selection_changed)
        self.table.doubleClicked.connect(lambda _index: self._edit())
        left.body.addWidget(self.table)
        splitter.addWidget(left)

        right = QWidget()
        right.setMinimumWidth(230)
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.setSpacing(8)

        self.detail_name = QLabel("اختر موردًا لعرض حسابه")
        self.detail_name.setObjectName("SectionTitle")
        self.detail_name.setWordWrap(True)
        self.detail_status = QLabel("")
        self.detail_status.setWordWrap(True)
        self.detail_contact = QLabel("")
        self.detail_contact.setWordWrap(True)
        self.detail_notes = QLabel("")
        self.detail_notes.setWordWrap(True)
        self.detail_notes.setObjectName("Muted")
        right_layout.addWidget(self.detail_name)
        right_layout.addWidget(self.detail_status)
        right_layout.addWidget(self.detail_contact)
        right_layout.addWidget(self.detail_notes)

        stats = QGridLayout()
        self.stat_balance = StatCard("الرصيد المستحق")
        self.stat_purchases = StatCard("إجمالي المشتريات")
        self.stat_paid = StatCard("إجمالي المدفوعات")
        self.stat_returns = StatCard("إجمالي المرتجعات")
        self.stat_credit = StatCard("رصيد دائن متاح")
        self.stat_overdue = StatCard("متأخر السداد")
        for index, card in enumerate(
            (
                self.stat_balance,
                self.stat_purchases,
                self.stat_paid,
                self.stat_returns,
                self.stat_credit,
                self.stat_overdue,
            )
        ):
            stats.addWidget(card, index // 3, index % 3)
        right_layout.addLayout(stats)
        self.last_activity = QLabel("")
        self.last_activity.setObjectName("Muted")
        self.last_activity.setWordWrap(True)
        right_layout.addWidget(self.last_activity)

        self.tabs = QTabWidget()
        self.invoices_table = QTableWidget()
        configure_table(
            self.invoices_table,
            [
                "الفاتورة",
                "فاتورة المورد",
                "التاريخ",
                "الاستحقاق",
                "الإجمالي",
                "المدفوع",
                "المتبقي",
                "المدفوع عند الشراء",
                "حالة السداد",
                "المرتجع",
            ],
            stretch=(0,),
        )
        self.payments_table = QTableWidget()
        configure_table(
            self.payments_table,
            [
                "التاريخ",
                "المبلغ",
                "المخصص",
                "غير المخصص",
                "الطريقة",
                "المرجع",
                "الحالة",
                "المستخدم",
            ],
            stretch=(5,),
        )
        self.tabs.addTab(self.invoices_table, "الفواتير")
        self.tabs.addTab(self.payments_table, "المدفوعات")
        self.statement_host = QWidget()
        self.statement_layout = QVBoxLayout(self.statement_host)
        self.statement_layout.setContentsMargins(0, 0, 0, 0)
        self.tabs.addTab(self.statement_host, "كشف الحساب")
        right_layout.addWidget(self.tabs, 1)
        splitter.addWidget(right)
        configure_splitter(splitter, stretch=(2, 5), sizes=(400, 900))
        self.root.addWidget(splitter, 1)

        can_post = self.actor.can(PURCHASES_POST)
        self.add_button.setVisible(can_post)
        self.edit_button.setVisible(can_post)
        self.invoice_button.setVisible(can_post)
        self._can_apply_credit = self.actor.can(SUPPLIER_PAYMENT_CREATE)
        self._can_refund_credit = self._can_apply_credit and self.actor.can(CASH_MOVEMENT)
        self.pay_button.setVisible(self._can_apply_credit)
        self.apply_credit_button.setVisible(False)
        self.refund_credit_button.setVisible(False)

    # --------------------------------------------------------------- refresh
    def refresh(self) -> None:
        selected = self._selected_supplier_id()
        ok, suppliers = attempt_value(
            self,
            lambda: self.container.purchasing.list_suppliers(actor=self.actor),
        )
        if not ok or suppliers is None:
            return
        self._all_rows = list(suppliers)
        self._filter()
        if selected is not None:
            self._select_supplier(selected)

    def _filter(self) -> None:
        text = self.search.text().strip().lower()
        if text:
            self._rows = [
                row
                for row in self._all_rows
                if text in row.name.lower() or text in row.phone.lower()
            ]
        else:
            self._rows = list(self._all_rows)
        self._loading = True
        fill_table(
            self.table,
            [
                [
                    row.name,
                    money_text(row.balance),
                    "نشط" if row.is_active else "موقوف",
                ]
                for row in self._rows
            ],
            row_ids=[row.id for row in self._rows],
            sort_keys=[[row.name, row.balance.amount, row.is_active] for row in self._rows],
        )
        self.table.setSortingEnabled(True)
        self._loading = False
        if self._rows:
            if self.table.currentRow() < 0:
                select_table_row(self.table, 0)
            self._load_supplier()

    def _selected_supplier_id(self) -> int | None:
        return selected_id(self.table)

    def _selected_supplier(self) -> SupplierRow | None:
        supplier_id = self._selected_supplier_id()
        if supplier_id is None:
            warning(self, "المورد", "اختر موردًا من القائمة")
            return None
        return next((row for row in self._rows if row.id == supplier_id), None)

    def _select_supplier(self, supplier_id: int) -> None:
        for row, supplier in enumerate(self._rows):
            if supplier.id == supplier_id:
                select_table_row(self.table, row)
                item = self.table.item(row, 0)
                if item is not None:
                    self.table.scrollToItem(item)
                break

    def _selection_changed(self) -> None:
        if self._loading:
            return
        self._load_supplier()

    def _load_supplier(self) -> None:
        supplier_id = self._selected_supplier_id()
        if supplier_id is None:
            self._clear_details()
            return
        supplier = next((row for row in self._rows if row.id == supplier_id), None)
        if supplier is None:
            self._clear_details()
            return
        ok, account = attempt_value(
            self,
            lambda: self.container.purchasing.supplier_account(supplier_id, actor=self.actor),
        )
        if not ok or not isinstance(account, SupplierAccount):
            return
        self._account = account
        self.detail_name.setText(f"{account.name}")
        self.detail_status.setText(
            "نشط" if account.is_active else "موقوف — لا يمكن إنشاء فواتير جديدة"
        )
        self.detail_status.setStyleSheet(
            "color: #15803d; font-weight: 600;" if account.is_active else "color: #b91c1c;"
        )
        contact_parts = [part for part in (account.phone, account.address) if part]
        if account.tax_id:
            contact_parts.append(f"الرقم الضريبي: {account.tax_id}")
        self.detail_contact.setText(" | ".join(contact_parts) or "لا توجد بيانات تواصل")
        self.detail_notes.setText(
            f"ملاحظات: {account.notes}" if account.notes else "لا توجد ملاحظات داخلية"
        )
        self.stat_balance.set_value(money_text(account.balance))
        self.stat_purchases.set_value(money_text(account.total_purchases))
        self.stat_paid.set_value(money_text(account.total_paid))
        self.stat_returns.set_value(money_text(account.total_returns))
        self.stat_credit.set_value(
            money_text(account.available_credit),
            "#15803d" if account.available_credit > Money.zero() else "",
        )
        self.apply_credit_button.setVisible(
            self._can_apply_credit and account.available_credit > Money.zero()
        )
        self.refund_credit_button.setVisible(
            self._can_refund_credit and account.available_credit > Money.zero()
        )
        self.stat_overdue.set_value(
            money_text(account.overdue_total),
            "#b91c1c" if account.overdue_total > Money.zero() else "",
        )
        self.last_activity.setText(
            f"آخر حركة مالية: {account.last_activity} | فواتير مفتوحة: {account.open_invoices}"
        )
        self._load_invoices(supplier_id)
        self._load_payments(supplier_id)
        self._install_statement(supplier)

    def _clear_details(self) -> None:
        self._account = None
        self.detail_name.setText("اختر موردًا لعرض حسابه")
        self.detail_status.setText("")
        self.detail_contact.setText("")
        self.detail_notes.setText("")
        for card in (
            self.stat_balance,
            self.stat_purchases,
            self.stat_paid,
            self.stat_returns,
            self.stat_credit,
            self.stat_overdue,
        ):
            card.set_value("—")
        self.apply_credit_button.setVisible(False)
        self.refund_credit_button.setVisible(False)
        self.invoices_table.setRowCount(0)
        self.payments_table.setRowCount(0)
        self._reset_statement_host()

    def _reset_statement_host(self) -> None:
        """Drop the previous statement panel immediately, not on the next tick.

        ``deleteLater`` alone leaves the old panel painted on top of the new one
        until the event loop runs, which showed as a clipped overlap in the tab.
        """
        while self.statement_layout.count():
            item = self.statement_layout.takeAt(0)
            if item is None:
                break
            widget = item.widget()
            if widget is not None:
                widget.hide()
                widget.setParent(None)
                widget.deleteLater()

    def _load_invoices(self, supplier_id: int) -> None:
        ok, invoices = attempt_value(
            self,
            lambda: self.container.purchasing.list_invoices(
                actor=self.actor, supplier_id=supplier_id, limit=1000
            ),
        )
        if not ok or invoices is None:
            return
        rows = list(invoices)
        fill_table(
            self.invoices_table,
            [
                [
                    invoice.doc_no,
                    invoice.supplier_invoice_no,
                    invoice.invoice_date,
                    invoice.due_date or "—",
                    money_text(invoice.total),
                    money_text(invoice.paid_total),
                    money_text(invoice.due_total),
                    money_text(invoice.paid_at_purchase),
                    payment_status_text(invoice.payment_status),
                    return_status_text(invoice.return_status),
                ]
                for invoice in rows
            ],
            row_ids=[invoice.id for invoice in rows],
            sort_keys=[
                [
                    invoice.doc_no,
                    invoice.supplier_invoice_no,
                    invoice.invoice_date,
                    invoice.due_date or "",
                    invoice.total.amount,
                    invoice.paid_total.amount,
                    invoice.due_total.amount,
                    invoice.total.amount,
                    invoice.paid_at_purchase.amount,
                    invoice.payment_status,
                    invoice.return_status,
                ]
                for invoice in rows
            ],
        )
        self.invoices_table.setSortingEnabled(True)

    def _load_payments(self, supplier_id: int) -> None:
        ok, payments = attempt_value(
            self,
            lambda: self.container.purchasing.list_supplier_payments(supplier_id, actor=self.actor),
        )
        if not ok or payments is None:
            return
        rows = list(payments)
        fill_table(
            self.payments_table,
            [
                [
                    row.business_date,
                    money_text(row.amount),
                    money_text(row.allocated_total),
                    money_text(row.unallocated_total),
                    _method_text(row.method),
                    row.reference,
                    "معكوسة" if row.status == "reversed" else "مرحّلة",
                    row.user_name,
                ]
                for row in rows
            ],
            row_ids=[row.id for row in rows],
            sort_keys=[
                [
                    row.business_date,
                    row.amount.amount,
                    row.allocated_total.amount,
                    row.unallocated_total.amount,
                    row.method,
                    row.reference,
                    row.status,
                    row.user_name,
                ]
                for row in rows
            ],
        )
        self.payments_table.setSortingEnabled(True)

    def _install_statement(self, supplier: SupplierRow) -> None:
        self._reset_statement_host()
        panel = StatementPanel(self.container, supplier.id, supplier.name, self.statement_host)
        self.statement_layout.addWidget(panel)

    # --------------------------------------------------------------- actions
    def _add(self) -> None:
        if SupplierDialog(self.container, self).exec():
            self.refresh()

    def _edit(self) -> None:
        supplier = self._selected_supplier()
        if supplier is None:
            return
        if SupplierDialog(self.container, self, supplier).exec():
            self.refresh()

    def _pay(self) -> None:
        supplier = self._selected_supplier()
        if supplier is None:
            return
        dialog = SupplierPaymentDialog(self.container, supplier.id, supplier.name, self)
        if dialog.exec():
            self.refresh()
            self.notify("تم تسجيل دفعة المورد وتحديث الرصيد")

    def _apply_credit(self) -> None:
        supplier = self._selected_supplier()
        if supplier is None:
            return
        account = self._account
        available = (
            account.available_credit
            if account is not None and account.id == supplier.id
            else Money.zero()
        )
        if available <= Money.zero():
            warning(self, "رصيد دائن", "لا يوجد رصيد دائن متاح لهذا المورد")
            return
        dialog = SupplierCreditApplyDialog(
            self.container, supplier.id, supplier.name, available, self
        )
        if dialog.exec():
            self.refresh()
            self.notify("تمت تسوية الرصيد الدائن على الفاتورة")

    def _refund_credit(self) -> None:
        supplier = self._selected_supplier()
        if supplier is None:
            return
        account = self._account
        available = (
            account.available_credit
            if account is not None and account.id == supplier.id
            else Money.zero()
        )
        if available <= Money.zero():
            warning(self, "استرداد رصيد", "لا يوجد رصيد دائن متاح لهذا المورد")
            return
        dialog = SupplierCreditRefundDialog(
            self.container, supplier.id, supplier.name, available, self
        )
        if dialog.exec():
            self.refresh()
            self.notify("تم استرداد الرصيد الدائن نقدًا")

    def _new_invoice(self) -> None:
        supplier = self._selected_supplier()
        if supplier is None:
            return
        from pharmadesk.ui.pages.purchases import NewPurchaseDialog

        if NewPurchaseDialog(self.container, self, supplier_id=supplier.id).exec():
            self.refresh()
            self.notify("تم إنشاء فاتورة شراء للمورد")

    def _statement(self) -> None:
        supplier = self._selected_supplier()
        if supplier is not None:
            StatementDialog(self.container, supplier, self).exec()

    def _aging(self) -> None:
        SupplierAgingDialog(self.container, self).exec()

    def _offers(self) -> None:
        SupplierOffersDialog(
            self.container,
            self,
            supplier_id=self._selected_supplier_id(),
        ).exec()

    def focus_on(self, payload: object) -> None:
        if isinstance(payload, int):
            self._select_supplier(payload)


__all__ = [
    "StatementDialog",
    "SupplierAgingDialog",
    "SupplierCreditApplyDialog",
    "SupplierCreditRefundDialog",
    "SupplierDialog",
    "SupplierOfferDialog",
    "SupplierOffersDialog",
    "SupplierPaymentDialog",
    "SuppliersPage",
]
