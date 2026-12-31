"""Point of sale: barcode capture, cart, cash/credit checkout and receipt."""

from __future__ import annotations

from typing import cast

from PySide6.QtCore import QDate, QDateTime, QEvent, QObject, Qt, QTimer
from PySide6.QtGui import QKeyEvent, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QFormLayout,
    QGridLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QSplitter,
    QTableWidget,
    QWidget,
)

from pharmadesk.application.dto import (
    CustomerRow,
    PaymentInput,
    ProductDetail,
    ProductRow,
    ProductSuggestion,
    UnitRow,
)
from pharmadesk.application.errors import NotFoundError
from pharmadesk.application.permissions import (
    CUSTOMERS_CREDIT_LIMIT,
    CUSTOMERS_EDIT,
    SALES_CREDIT,
    SALES_DISCOUNT,
    SHIFT_OPEN,
)
from pharmadesk.application.sales_service import CheckoutResult, LineBatchPlan, ScanOutcome
from pharmadesk.application.unit_inference import (
    QUICK_SUB_UNITS,
    STRIP_UNIT,
    canonical_sub_unit_name,
    suggest_sub_unit_count,
)
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.domain.cart import Cart, CartItem
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.domain.text import normalize_digits
from pharmadesk.printing.preview import ReceiptPreviewDialog
from pharmadesk.printing.service import prepare_sale_receipt
from pharmadesk.ui.formatting import money_text, qty_text, receipt_method_text
from pharmadesk.ui.pages.base import BasePage
from pharmadesk.ui.pages.dashboard import OpenShiftDialog
from pharmadesk.ui.responsive import configure_splitter, make_flow_bar, set_expanding
from pharmadesk.ui.theme import DANGER, SUCCESS, WARNING
from pharmadesk.ui.widgets import (
    Card,
    FormDialog,
    MoneyEdit,
    PageHeader,
    SectionTitle,
    attempt,
    attempt_value,
    configure_table,
    danger_button,
    fill_table,
    ghost_button,
    info,
    primary_button,
    select_table_row,
    selected_row,
    success_button,
    warning,
)


class ProductPickerDialog(FormDialog):
    """Search products and return the chosen product, unit and quantity.

    Purchase screens only read ``selected_product_id``; the POS additionally
    uses ``selected_unit_id`` (for strips/sub-units) and ``selected_quantity``.
    """

    def __init__(
        self,
        container: AppContainer,
        text: str = "",
        parent: QWidget | None = None,
        title: str = "اختيار صنف",
    ) -> None:
        super().__init__(title, parent)
        self.container = container
        self.selected_product_id: int | None = None
        self.selected_product_name: str = ""
        self.selected_unit_id: int | None = None
        self.selected_quantity: Quantity = Quantity("1")
        self._rows: list[ProductRow] = []
        self._detail: ProductDetail | None = None
        self.resize(780, 520)

        search_row = make_flow_bar()
        self.search = QLineEdit()
        self.search.setProperty("scanner_passthrough", True)
        self.search.setPlaceholderText("ابحث بالاسم أو الكود أو الباركود ثم Enter")
        self.search.setMinimumWidth(220)
        set_expanding(self.search)
        self.search.setText(text)
        self.search.returnPressed.connect(self._load)
        search_button = primary_button("بحث")
        search_button.clicked.connect(self._load)
        search_row.addWidget(self.search, 1)
        search_row.addWidget(search_button)
        self.form_host.addWidget(search_row)

        self.table = QTableWidget()
        configure_table(
            self.table,
            ["الصنف", "المادة العلمية", "السعر", "المتاح للبيع", "الوحدة"],
            stretch=(0, 1),
        )
        self.table.doubleClicked.connect(lambda _index: self._choose())
        self.table.itemSelectionChanged.connect(self._on_product_selected)
        self.form_host.addWidget(self.table, 1)

        pick_row = make_flow_bar()
        pick_row.addWidget(QLabel("الوحدة"))
        self.unit_combo = QComboBox()
        self.unit_combo.setMinimumWidth(180)
        set_expanding(self.unit_combo)
        self.unit_combo.setToolTip("اختر العلبة أو الشريط (الوحدات الفرعية)")
        pick_row.addWidget(self.unit_combo, 1)
        pick_row.addWidget(QLabel("الكمية"))
        self.quantity = QLineEdit("1")
        self.quantity.setMinimumWidth(60)
        self.quantity.setMaximumWidth(96)
        self.quantity.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.quantity.setToolTip("عدد الوحدات المطلوبة من الوحدة المختارة")
        pick_row.addWidget(self.quantity)
        self.form_host.addWidget(pick_row)

        add_button = primary_button("إضافة إلى الفاتورة")
        add_button.clicked.connect(self._choose)
        self.form_host.addWidget(add_button)
        self._load()

    def _load(self) -> None:
        ok, products = attempt_value(
            self,
            lambda: self.container.catalog.search_products(
                actor=self.container.require_actor(), text=self.search.text(), limit=200
            ),
        )
        if not ok or products is None:
            return
        self._rows = list(products)
        self._detail = None
        self.unit_combo.clear()
        rows = [
            [
                product.name_ar,
                product.scientific_name,
                money_text(product.retail_price),
                qty_text(product.sellable),
                product.form or "—",
            ]
            for product in products
        ]
        fill_table(self.table, rows, row_ids=[product.id for product in products])

    def _on_product_selected(self) -> None:
        row = selected_row(self.table)
        if row is None or row >= len(self._rows):
            return
        product_id = self._rows[row].id
        if self._detail is not None and self._detail.id == product_id:
            return
        ok, detail = attempt_value(
            self,
            lambda: self.container.catalog.get_product(
                product_id, actor=self.container.require_actor()
            ),
        )
        if not ok or detail is None:
            self._detail = None
            self.unit_combo.clear()
            return
        self._detail = detail
        self.unit_combo.blockSignals(True)
        self.unit_combo.clear()
        default_index = 0
        for index, unit in enumerate(detail.units):
            self.unit_combo.addItem(
                f"{unit.name_ar} — {money_text(unit.retail_price)} ج.م", unit.id
            )
            if unit.is_default_sale:
                default_index = index
        if detail.units:
            self.unit_combo.setCurrentIndex(default_index)
        self.unit_combo.blockSignals(False)

    def _choose(self) -> None:
        row = selected_row(self.table)
        if row is None or row >= len(self._rows):
            warning(self, "اختيار صنف", "اختر صنفًا من القائمة أولًا.")
            return
        product_id = self._rows[row].id
        if self._detail is None or self._detail.id != product_id:
            self._on_product_selected()
        try:
            quantity = Quantity(self.quantity.text().strip() or "1")
        except Exception:
            warning(self, "الكمية", "أدخل كمية رقمية صحيحة أكبر من صفر.")
            self.quantity.setFocus()
            self.quantity.selectAll()
            return
        if quantity <= Quantity.zero():
            warning(self, "الكمية", "أدخل كمية أكبر من صفر.")
            self.quantity.setFocus()
            self.quantity.selectAll()
            return
        unit_id = self.unit_combo.currentData()
        self.selected_product_id = product_id
        self.selected_product_name = self._rows[row].name_ar
        self.selected_unit_id = int(unit_id) if unit_id is not None else None
        self.selected_quantity = quantity
        self.accept()


class AmountDialog(FormDialog):
    """Ask for a positive money amount with an optional reason."""

    def __init__(
        self,
        title: str,
        label: str,
        parent: QWidget | None = None,
        *,
        with_reason: bool = False,
        initial: Money | None = None,
    ) -> None:
        super().__init__(title, parent)
        form = QFormLayout()
        self.amount = MoneyEdit()
        if initial is not None:
            self.amount.set_money(initial)
        form.addRow(label, self.amount)
        self.reason = QLineEdit()
        if with_reason:
            form.addRow("السبب", self.reason)
        self.form_host.addLayout(form)

    @property
    def reason_text(self) -> str:
        return self.reason.text().strip()


class QuickCustomerDialog(FormDialog):
    """Create a customer from the POS without leaving the sale."""

    def __init__(self, container: AppContainer, parent: QWidget | None = None) -> None:
        super().__init__("عميل سريع", parent)
        self.container = container
        self.customer_id: int | None = None
        self.setMinimumWidth(420)
        form = QFormLayout()
        self.name = QLineEdit()
        self.name.setPlaceholderText("اسم العميل كما سيظهر في الفاتورة")
        self.phone = QLineEdit()
        self.phone.setPlaceholderText("رقم الهاتف (اختياري)")
        form.addRow("الاسم *", self.name)
        form.addRow("الهاتف", self.phone)
        self.form_host.addLayout(form)
        self.name.setFocus()

    def on_accept(self) -> None:
        ok, customer_id = attempt_value(
            self,
            lambda: self.container.customers.create_customer(
                self.container.require_actor(),
                name=self.name.text(),
                phone=self.phone.text().strip(),
            ),
        )
        if not ok or customer_id is None:
            return
        self.customer_id = int(customer_id)
        self.accept()


class QuickSubUnitDialog(FormDialog):
    """Tiny POS dialog to set a strip/tablet count once and save it permanently."""

    def __init__(
        self,
        container: AppContainer,
        product_id: int,
        unit_name: str,
        *,
        suggested_count: int | None = None,
        parent: QWidget | None = None,
    ) -> None:
        canonical = canonical_sub_unit_name(unit_name) or unit_name
        if canonical == STRIP_UNIT:
            title = "إعداد عدد الشرائط"
            field_label = "عدد الشرائط في العلبة"
            noun = "الشريط"
        else:
            title = "إعداد عدد الأقراص"
            field_label = "عدد الأقراص في العلبة"
            noun = "القرص"
        super().__init__(title, parent)
        self.container = container
        self.product_id = int(product_id)
        self.unit_name = canonical
        self.saved_unit_id: int | None = None
        self.setMinimumWidth(320)
        self.setMaximumWidth(380)
        self.form_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.form_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        form = QFormLayout()
        form.setSpacing(8)
        self.count = QLineEdit()
        self.count.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.count.setPlaceholderText("مثال: 3")
        self.count.setMaxLength(3)
        self.count_input = self.count
        initial = (
            suggested_count
            if suggested_count is not None and 2 <= suggested_count <= 999
            else 2
        )
        self.count.setText(str(initial))
        self.count.returnPressed.connect(self.on_accept)
        form.addRow(field_label, self.count)
        self.form_host.addLayout(form)

        preset_row = make_flow_bar()
        preset_row.addWidget(QLabel("اختيار سريع:"))
        self.preset_buttons: dict[int, QPushButton] = {}
        self.presets: list[QPushButton] = []
        for value in (2, 3, 4):
            button = ghost_button(str(value))
            button.setMinimumWidth(44)
            button.clicked.connect(lambda _checked=False, v=value: self._set_preset(v))
            preset_row.addWidget(button)
            self.preset_buttons[value] = button
            self.presets.append(button)
        self.form_host.addWidget(preset_row)

        if suggested_count is not None:
            hint_text = (
                f"مقترح من اسم الصنف: {suggested_count}. "
                f"سيُحفظ العدد ويُحسب سعر {noun} تلقائيًا."
            )
        else:
            hint_text = f"سيُحفظ العدد نهائيًا ويُحسب سعر {noun} تلقائيًا من سعر العلبة."
        hint = QLabel(hint_text)
        hint.setObjectName("Muted")
        hint.setWordWrap(True)
        self.form_host.addWidget(hint)
        self.resize(340, 240)
        self.count.setFocus()
        self.count.selectAll()

    def _set_preset(self, value: int) -> None:
        self.count.setText(str(value))
        self.count.setFocus()
        self.count.selectAll()

    def on_accept(self) -> None:
        raw = normalize_digits(self.count.text()).strip()
        if not raw.isdigit():
            warning(self, "عدد الوحدات", "أدخل عددًا صحيحًا أكبر من 1.")
            self.count.setFocus()
            self.count.selectAll()
            return
        count = int(raw)
        if count < 2 or count > 999:
            warning(self, "عدد الوحدات", "أدخل عددًا صحيحًا بين 2 و999.")
            self.count.setFocus()
            self.count.selectAll()
            return
        ok, unit_id = attempt_value(
            self,
            lambda: self.container.catalog.ensure_sub_unit(
                self.container.require_actor(),
                self.product_id,
                self.unit_name,
                count,
            ),
        )
        if not ok or unit_id is None:
            return
        self.saved_unit_id = int(unit_id)
        self.accept()


class _TenderFormMixin:
    """Split-tender controls shared by the cash and credit checkout dialogs."""

    container: AppContainer
    cart: Cart
    _total: Money
    extra_tenders: list[PaymentInput]

    def _init_tenders(
        self,
        form: QFormLayout,
        *,
        initial_amount: Money,
        initial_reference: str = "",
        initial_method: str = "cash",
    ) -> None:
        self.extra_tenders = []
        self.tender_total = self.cart.totals().total
        self.method = QComboBox()
        for method in ("cash", "card", "wallet", "instapay"):
            self.method.addItem(receipt_method_text(method), method)
        index = self.method.findData(initial_method)
        if index >= 0:
            self.method.setCurrentIndex(index)
        self.tendered = MoneyEdit()
        self.tendered.set_money(initial_amount)
        self.tendered.textChanged.connect(self._update_tender_preview)
        self.reference = QLineEdit(initial_reference)
        self.reference.setPlaceholderText("رقم العملية / مرجع التحويل (اختياري)")
        self.paid_label = QLabel("")
        self.change = QLabel("0.00")
        self.change.setObjectName("SuccessText")
        form.addRow("وسيلة الدفع", self.method)
        form.addRow("المبلغ المستلم / المدفوع", self.tendered)
        form.addRow("مرجع الدفع", self.reference)
        tender_buttons = make_flow_bar()
        self.add_tender_button = ghost_button("إضافة دفعة للتقسيم")
        self.add_tender_button.clicked.connect(self._add_tender_row)
        self.remove_tender_button = ghost_button("حذف آخر دفعة")
        self.remove_tender_button.clicked.connect(self._remove_last_tender)
        tender_buttons.addWidget(self.add_tender_button)
        tender_buttons.addWidget(self.remove_tender_button)
        tender_buttons.addStretch(1)
        form.addRow("تقسيم الدفع", tender_buttons)
        self.tenders_table = QTableWidget()
        configure_table(
            self.tenders_table,
            ["وسيلة الدفع", "المبلغ", "المرجع"],
            stretch=(2,),
        )
        self.tenders_table.setMaximumHeight(120)
        form.addRow("الدفعات المضافة", self.tenders_table)
        form.addRow("إجمالي المدفوع / المتبقي", self.paid_label)
        form.addRow("الباقي للعميل", self.change)
        self._refresh_tenders()

    def _planned_payments(self) -> list[PaymentInput]:
        planned = list(self.extra_tenders)
        method = str(self.method.currentData() or "cash")
        try:
            amount = self.tendered.money()
        except Exception:
            return planned
        if amount > Money.zero():
            planned.append(
                PaymentInput(
                    method=method,
                    amount=amount,
                    reference=self.reference.text().strip(),
                )
            )
        return planned

    def add_tender(self, method: str, amount: Money, reference: str = "") -> None:
        """Append one split tender (also used by UI tests and automation)."""
        self.extra_tenders.append(PaymentInput(method=method, amount=amount, reference=reference))
        self._refresh_tenders()

    def _add_tender_row(self) -> None:
        method = str(self.method.currentData() or "cash")
        try:
            amount = self.tendered.money()
        except Exception as exc:
            warning(cast(QWidget, self), "تقسيم الدفع", str(exc))
            return
        if amount <= Money.zero():
            warning(cast(QWidget, self), "تقسيم الدفع", "أدخل مبلغ الدفعة قبل إضافتها.")
            return
        self.add_tender(method, amount, self.reference.text().strip())
        remaining = self._remaining_after_added()
        self.tendered.set_money(remaining)
        self.reference.clear()

    def _remove_last_tender(self) -> None:
        if self.extra_tenders:
            self.extra_tenders.pop()
            self._refresh_tenders()
            self.tendered.set_money(self._remaining_after_added())

    def _remaining_after_added(self) -> Money:
        added = Money.sum([payment.amount for payment in self.extra_tenders])
        remaining = self.tender_total - added
        return remaining if remaining > Money.zero() else Money.zero()

    def _refresh_tenders(self) -> None:
        fill_table(
            self.tenders_table,
            [
                [receipt_method_text(payment.method), money_text(payment.amount), payment.reference]
                for payment in self.extra_tenders
            ],
        )
        self._update_tender_preview()

    def _update_tender_preview(self) -> None:
        if not hasattr(self, "paid_label"):
            return
        planned = self._planned_payments()
        paid = Money.sum([payment.amount for payment in planned])
        remaining = self.tender_total - paid
        due = remaining if remaining > Money.zero() else Money.zero()
        change = (paid - self.tender_total) if paid > self.tender_total else Money.zero()
        self.paid_label.setText(f"المدفوع: {money_text(paid)} | المتبقي: {money_text(due)}")
        self.change.setText(money_text(change))


class CashCheckoutDialog(_TenderFormMixin, FormDialog):
    def __init__(
        self,
        container: AppContainer,
        cart: Cart,
        total: Money,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__("نقدي: تحصيل المبلغ", parent)
        self.container = container
        self.cart = cart
        self.checkout: CheckoutResult | None = None
        self._total = total
        form = QFormLayout()
        total_label = QLabel(money_text(total))
        total_label.setObjectName("StatValue")
        form.addRow("الإجمالي المطلوب", total_label)
        self._init_tenders(form, initial_amount=total)
        self.notes = QLineEdit()
        form.addRow("ملاحظات", self.notes)
        self.negative_reason = QLineEdit()
        self.negative_reason.setPlaceholderText(
            "مطلوب فقط عند تجاوز الحد الائتماني أو بيع صنف بسعر أقل من المقرر"
        )
        form.addRow("سبب تجاوز الائتمان", self.negative_reason)
        self.form_host.addLayout(form)

    @property
    def _total(self) -> Money:
        return self.tender_total

    @_total.setter
    def _total(self, value: Money) -> None:
        self.tender_total = value

    def on_accept(self) -> None:
        actor = self.container.require_actor()
        method = str(self.method.currentData() or "cash")
        notes = self.notes.text().strip()
        override_reason = self.negative_reason.text().strip()

        def post() -> CheckoutResult:
            if not self.extra_tenders and method == "cash":
                return self.container.sales.post_sale(
                    actor,
                    self.cart,
                    payment_type="cash",
                    tendered=self.tendered.money(),
                    notes=notes,
                    override_reason=override_reason,
                )
            return self.container.sales.post_sale(
                actor,
                self.cart,
                payment_type="cash",
                payments=self._planned_payments(),
                notes=notes,
                override_reason=override_reason,
            )

        ok, result = attempt_value(self, post)
        if not ok or result is None:
            return
        self.checkout = result
        self.accept()


class CreditCheckoutDialog(_TenderFormMixin, FormDialog):
    def __init__(
        self,
        container: AppContainer,
        cart: Cart,
        customer_id: int,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__("بيع آجل", parent)
        self.container = container
        self.cart = cart
        self.customer_id = customer_id
        self.checkout: CheckoutResult | None = None
        self._total = cart.totals().total
        actor = container.require_actor()
        self.actor = actor
        ok, customer = attempt_value(
            self,
            lambda: container.customers.get_customer(customer_id, actor=actor),
        )
        self.customer_row: CustomerRow | None = customer if ok and customer is not None else None
        form = QFormLayout()
        total_label = QLabel(money_text(cart.totals().total))
        total_label.setObjectName("StatValue")
        form.addRow("إجمالي الفاتورة الآجلة", total_label)
        if self.customer_row is not None:
            form.addRow("العميل", QLabel(self.customer_row.name_ar))
            form.addRow(
                "الرصيد الحالي",
                QLabel(money_text(self.customer_row.balance)),
            )
            limit = self.customer_row.credit_limit
            form.addRow(
                "الحد الأقصى للآجل",
                QLabel(
                    money_text(limit)
                    if limit is not None and limit > Money.zero()
                    else "غير محدد"
                ),
            )
        self._init_tenders(form, initial_amount=Money.zero())
        self.credit_warning = QLabel("")
        self.credit_warning.setObjectName("WarningText")
        self.credit_warning.setWordWrap(True)
        self.credit_warning.setVisible(False)
        form.addRow("", self.credit_warning)
        self.notes = QLineEdit()
        form.addRow("ملاحظات", self.notes)
        self.override_reason = QLineEdit()
        self.override_reason.setPlaceholderText("سبب تجاوز حد الائتمان إن وجد")
        can_override = actor.can(CUSTOMERS_CREDIT_LIMIT)
        self.override_reason.setEnabled(can_override)
        if not can_override:
            self.override_reason.setPlaceholderText(
                "تجاوز حد الائتمان يتطلب صلاحية مدير وسببًا مكتوبًا"
            )
        form.addRow("سبب تجاوز الائتمان", self.override_reason)
        self.form_host.addLayout(form)
        self._refresh_credit_warning()
        self.tendered.setFocus()

    def _credit_exposure(self) -> tuple[Money, Money] | None:
        """Return ``(due_after_down_payment, exposure)`` for the selected customer."""
        customer = self.customer_row
        if customer is None:
            return None
        planned = self._planned_payments()
        paid = Money.sum([payment.amount for payment in planned])
        due = self._total - paid
        if due < Money.zero():
            due = Money.zero()
        return due, customer.balance + due

    def _refresh_credit_warning(self) -> None:
        if not hasattr(self, "credit_warning"):
            return
        customer = self.customer_row
        exposure_info = self._credit_exposure()
        if (
            customer is None
            or customer.credit_limit is None
            or customer.credit_limit <= Money.zero()
            or exposure_info is None
            or exposure_info[1] <= customer.credit_limit
        ):
            self.credit_warning.setText("")
            self.credit_warning.setVisible(False)
            return
        _due, exposure = exposure_info
        warning_text = (
            "تحذير: الفاتورة تتجاوز حد الائتمان. "
            f"الرصيد الحالي: {money_text(customer.balance)} | "
            f"حد الائتمان: {money_text(customer.credit_limit)} | "
            f"المستحق بعد الفاتورة: {money_text(exposure)}."
        )
        if self.actor.can(CUSTOMERS_CREDIT_LIMIT):
            warning_text += " أدخل سبب التجاوز للمتابعة أو عدّل الدفعة المقدمة."
        else:
            warning_text += (
                " لا تملك صلاحية تجاوز الحد؛ عدّل الدفعة المقدمة أو راجع المدير."
            )
        self.credit_warning.setText(warning_text)
        self.credit_warning.setVisible(True)

    def _update_tender_preview(self) -> None:
        super()._update_tender_preview()
        self._refresh_credit_warning()

    @property
    def _total(self) -> Money:
        return self.tender_total

    @_total.setter
    def _total(self, value: Money) -> None:
        self.tender_total = value

    @property
    def down_payment(self) -> MoneyEdit:
        # Backwards-compatible attribute name used by older UI scripts.
        return self.tendered

    def on_accept(self) -> None:
        actor = self.container.require_actor()
        method = str(self.method.currentData() or "cash")
        notes = self.notes.text().strip()
        override_reason = self.override_reason.text().strip()

        def post() -> CheckoutResult:
            if not self.extra_tenders and method == "cash":
                return self.container.sales.post_sale(
                    actor,
                    self.cart,
                    payment_type="credit",
                    customer_id=self.customer_id,
                    down_payment=self.tendered.money(),
                    notes=notes,
                    override_reason=override_reason,
                )
            return self.container.sales.post_sale(
                actor,
                self.cart,
                payment_type="credit",
                customer_id=self.customer_id,
                payments=self._planned_payments(),
                notes=notes,
                override_reason=override_reason,
            )

        ok, result = attempt_value(self, post)
        if not ok or result is None:
            return
        self.checkout = result
        self.accept()


class BatchPlanDialog(FormDialog):
    """Read-only FEFO preview: which batch and expiry each line will consume."""

    def __init__(
        self,
        plan: list[LineBatchPlan],
        warning_days: int,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__("الدفعات والصلاحية (FEFO)", parent)
        self.setMinimumWidth(520)
        table = QTableWidget()
        configure_table(
            table,
            ["الصنف", "التشغيلة", "الصلاحية", "الكمية", "الحالة"],
            stretch=(0,),
        )
        table.setMinimumHeight(280)
        today = QDate.currentDate()
        rows = []
        for line in plan:
            state = "منتهية — محظورة" if line.expired else "صالحة"
            expiry = line.expiry_date or "بدون تاريخ"
            if not line.expired and line.expiry_date:
                expiry_date = QDate.fromString(line.expiry_date, "yyyy-MM-dd")
                if expiry_date.isValid():
                    remaining = today.daysTo(expiry_date)
                    if remaining <= warning_days:
                        state = f"قريبة الانتهاء ({remaining} يومًا)"
            rows.append(
                [
                    line.product_name,
                    line.batch_no or "—",
                    expiry,
                    qty_text(line.quantity),
                    state,
                ]
            )
        fill_table(table, rows)
        self.form_host.addWidget(table)
        note = QLabel(
            "هذه معاينة قراءة فقط لنفس توزيع FEFO المستخدم عند إتمام البيع. "
            "لا يتم حجز المخزون، ويمكن أن تتغير الدفعات إذا تغيّر المخزون قبل الدفع."
        )
        note.setObjectName("Muted")
        note.setWordWrap(True)
        self.form_host.addWidget(note)


class PosPage(BasePage):
    def __init__(self, container: AppContainer, parent: QWidget | None = None) -> None:
        super().__init__(container, parent)
        self.cart = container.pos.new_cart()
        self._rows: list[CartItem] = []
        self._last_code = ""
        self._last_ms = 0
        self._search_text = ""
        self._suggestions_cache: list[ProductSuggestion] = []
        self._batch_plan: list[LineBatchPlan] = []
        self._customer_names: dict[int, str] = {}
        self._customers_by_id: dict[int, CustomerRow] = {}
        self._shift_open = False
        self._product_units_cache: dict[int, tuple[UnitRow, ...]] = {}
        self._unit_buttons: dict[int, QPushButton] = {}
        self._quick_unit_buttons: dict[str, QPushButton] = {}
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(160)
        self._search_timer.timeout.connect(self._run_quick_search)
        header = PageHeader("شاشة البيع", "امسح الباركود أو اكتب اسم الصنف — Enter يضيف أفضل تطابق")
        self.new_cart_button = ghost_button("فاتورة جديدة (F3)")
        self.new_cart_button.clicked.connect(self._new_cart)
        header.add_action(self.new_cart_button)
        self.root.addWidget(header)

        self.shift_label = QLabel("")
        self.shift_label.setWordWrap(True)
        self.root.addWidget(self.shift_label)

        self.expiry_banner = QLabel("")
        self.expiry_banner.setObjectName("ExpiryBanner")
        self.expiry_banner.setWordWrap(True)
        self.expiry_banner.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.expiry_banner.setVisible(False)
        self.root.addWidget(self.expiry_banner)

        top = Card()
        scan_row = make_flow_bar()
        self.scan = QLineEdit()
        self.scan.setPlaceholderText("امسح الباركود أو اكتب اسم الصنف — F2 للتركيز")
        self.scan.setMinimumWidth(220)
        set_expanding(self.scan)
        self.scan.setMinimumHeight(44)
        self.scan.setStyleSheet("font-size: 12pt;")
        self.scan.textChanged.connect(self._on_search_text)
        self.scan.returnPressed.connect(self._manual_entry)
        self.scan.installEventFilter(self)
        search_button = primary_button("بحث / إضافة")
        search_button.clicked.connect(self._manual_entry)
        self.pick_button = ghost_button("اختيار وحدة / كمية (F5)")
        self.pick_button.setToolTip("اختر صنفًا ثم وحدته (علبة أو شريط) والكمية")
        self.pick_button.clicked.connect(lambda: self._open_picker(""))
        scan_row.addWidget(self.scan, 1)
        scan_row.addWidget(search_button)
        scan_row.addWidget(self.pick_button)
        top.body.addWidget(scan_row)

        self.suggestions = QListWidget()
        self.suggestions.setObjectName("SearchResults")
        self.suggestions.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.suggestions.setVisible(False)
        self.suggestions.setMaximumHeight(190)
        self.suggestions.itemClicked.connect(self._suggestion_clicked)
        self.suggestions.itemActivated.connect(self._suggestion_clicked)
        top.body.addWidget(self.suggestions)

        self.last_item_label = QLabel("")
        self.last_item_label.setObjectName("LastItemBanner")
        self.last_item_label.setWordWrap(True)
        self.last_item_label.setVisible(False)
        top.body.addWidget(self.last_item_label)

        customer_row = make_flow_bar()
        customer_row.addWidget(QLabel("العميل (F6)"))
        self.customer = QComboBox()
        self.customer.setMinimumWidth(180)
        set_expanding(self.customer)
        self.customer.currentIndexChanged.connect(self._on_customer_changed)
        customer_row.addWidget(self.customer, 1)
        self.add_customer_button = ghost_button("+ عميل")
        self.add_customer_button.setToolTip("إضافة عميل سريع واختياره للفاتورة")
        self.add_customer_button.clicked.connect(self._quick_add_customer)
        self.add_customer_button.setVisible(self.actor.can(CUSTOMERS_EDIT))
        customer_row.addWidget(self.add_customer_button)
        self.customer_hint = QLabel("")
        self.customer_hint.setObjectName("Muted")
        self.customer_hint.setWordWrap(True)
        customer_row.addWidget(self.customer_hint)
        top.body.addWidget(customer_row)
        self.root.addWidget(top)

        body = QSplitter(Qt.Orientation.Horizontal)
        body.setObjectName("PosSplitter")
        cart_card = Card()
        cart_card.body.addWidget(SectionTitle("الفاتورة"))
        self.table = QTableWidget()
        configure_table(
            self.table,
            ["الصنف", "الوحدة", "الكمية", "الصلاحية", "السعر", "الخصم", "الإجمالي"],
            stretch=(0,),
        )
        self.table.itemSelectionChanged.connect(self._sync_quantity)
        cart_card.body.addWidget(self.table, 1)

        self.unit_bar = make_flow_bar()
        self.unit_bar.setVisible(False)
        cart_card.body.addWidget(self.unit_bar)

        controls = make_flow_bar()
        self.quantity = QLineEdit()
        self.quantity.setMinimumWidth(60)
        self.quantity.setMaximumWidth(96)
        self.quantity.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.quantity.setPlaceholderText("الكمية")
        self.quantity.setToolTip("اكتب الكمية ثم Enter — F4")
        self.quantity.returnPressed.connect(self._apply_quantity)
        apply_quantity = primary_button("تطبيق الكمية")
        apply_quantity.clicked.connect(self._apply_quantity)
        plus = ghost_button("+")
        plus.clicked.connect(lambda: self._step_quantity(1))
        minus = ghost_button("-")
        minus.clicked.connect(lambda: self._step_quantity(-1))
        remove = danger_button("حذف البند")
        remove.clicked.connect(self._remove_selected)
        discount = ghost_button("خصم البند")
        discount.clicked.connect(self._line_discount)
        batches = ghost_button("الدفعات والصلاحية (F7)")
        batches.setToolTip("معاينة توزيع FEFO لكل بند قبل إتمام البيع")
        batches.clicked.connect(self._show_batch_details)
        for widget in (plus, minus, self.quantity, apply_quantity, discount, batches, remove):
            controls.addWidget(widget)
        controls.addStretch(1)
        cart_card.body.addWidget(controls)
        body.addWidget(cart_card)

        side = Card()
        side.body.addWidget(SectionTitle("الإجمالي"))
        self.lines_count = QLabel("0 صنف")
        self.lines_count.setObjectName("Muted")
        side.body.addWidget(self.lines_count)
        totals = QGridLayout()
        totals.setHorizontalSpacing(12)
        totals.setVerticalSpacing(6)
        totals.addWidget(QLabel("الإجمالي قبل الخصم"), 0, 0)
        self.subtotal_label = QLabel("0.00")
        totals.addWidget(self.subtotal_label, 0, 1)
        totals.addWidget(QLabel("خصم الفاتورة"), 1, 0)
        self.discount_label = QLabel("0.00")
        totals.addWidget(self.discount_label, 1, 1)
        side.body.addLayout(totals)
        self.total_label = QLabel("0.00")
        self.total_label.setObjectName("StatValue")
        side.body.addWidget(self.total_label)
        side.body.addSpacing(6)
        self.invoice_discount_button = ghost_button("خصم الفاتورة")
        self.invoice_discount_button.clicked.connect(self._invoice_discount)
        side.body.addWidget(self.invoice_discount_button)
        self.cash_button = success_button("دفع نقدي (F8)")
        self.cash_button.setMinimumHeight(42)
        self.cash_button.clicked.connect(self._checkout_cash)
        self.credit_button = primary_button("آجل / على الحساب (F9)")
        self.credit_button.setMinimumHeight(38)
        self.credit_button.setToolTip(
            "اختر عميلًا مسجلًا ثم استخدم آجل / على الحساب لتسجيل الفاتورة على حسابه"
        )
        self.credit_button.clicked.connect(self._checkout_credit)
        side.body.addWidget(self.cash_button)
        side.body.addWidget(self.credit_button)
        self.open_shift_button = ghost_button("فتح وردية")
        self.open_shift_button.clicked.connect(self._open_shift)
        side.body.addWidget(self.open_shift_button)
        side.body.addStretch(1)
        body.addWidget(side)
        configure_splitter(body, stretch=(3, 1), sizes=(720, 260))
        self.root.addWidget(body, 1)

        QShortcut(QKeySequence("F1"), self).activated.connect(self._show_shortcuts)
        QShortcut(QKeySequence("F2"), self).activated.connect(self._focus_scan)
        QShortcut(QKeySequence("F3"), self).activated.connect(self._new_cart)
        QShortcut(QKeySequence("F4"), self).activated.connect(self._focus_quantity)
        QShortcut(QKeySequence("F5"), self).activated.connect(lambda: self._open_picker(""))
        QShortcut(QKeySequence("F6"), self).activated.connect(self._focus_customer)
        QShortcut(QKeySequence("F7"), self).activated.connect(self._show_batch_details)
        QShortcut(QKeySequence("F8"), self).activated.connect(self._checkout_cash)
        QShortcut(QKeySequence("F9"), self).activated.connect(self._checkout_credit)
        QShortcut(QKeySequence("Delete"), self).activated.connect(self._remove_selected)
        for index in range(4):
            QShortcut(QKeySequence(f"Ctrl+{index + 1}"), self).activated.connect(
                lambda idx=index: self._switch_unit_at(idx)
            )
        self._render_cart()
        self.scan.setFocus()

    # ------------------------------------------------------------- lifecycle
    def refresh(self) -> None:
        self._product_units_cache.clear()
        self._load_customers()
        self._refresh_shift()
        self._render_cart()
        self._clear_suggestions()
        self.scan.setFocus()

    def _focus_scan(self) -> None:
        self.scan.setFocus()
        self.scan.selectAll()

    def _focus_quantity(self) -> None:
        if not self._rows:
            return
        if self.table.currentRow() < 0:
            self._select_last_row()
        self.quantity.setFocus()
        self.quantity.selectAll()

    def _focus_customer(self) -> None:
        self.customer.setFocus()
        self.customer.showPopup()

    def _show_shortcuts(self) -> None:
        info(
            self,
            "اختصارات شاشة البيع",
            "F2 — البحث / مسح الباركود\n"
            "F3 — فاتورة جديدة\n"
            "F4 — تعديل كمية البند المحدد\n"
            "F5 — اختيار صنف ووحدته (علبة/شريط) وكميته\n"
            "F6 — اختيار العميل\n"
            "F7 — تفاصيل الدفعات والصلاحية (FEFO)\n"
            "F8 — دفع نقدي\n"
            "F9 — آجل / على الحساب\n"
            "Delete — حذف البند المحدد (خارج حقول الكتابة)\n"
            "Alt+1…9 — إضافة الاقتراح رقم N مباشرة\n"
            "Ctrl+1…4 — تحويل وحدة البند المحدد (علبة/شريط/قرص)\n"
            "Enter — إضافة أفضل تطابق\n"
            "Esc — إغلاق قائمة الاقتراحات",
        )

    def _show_batch_details(self) -> None:
        if not self._batch_plan:
            warning(self, "الدفعات", "أضف صنفًا إلى الفاتورة أولًا.")
            return
        warning_days = self.container.settings.get_int("expiry.warning_days", 90)
        dialog = BatchPlanDialog(self._batch_plan, warning_days, self)
        dialog.exec()
        self.scan.setFocus()

    def _load_customers(self) -> None:
        ok, customers = attempt_value(
            self, lambda: self.container.customers.list_customers(actor=self.actor)
        )
        if not ok or customers is None:
            return
        current = self.customer.currentData()
        self._customer_names = {customer.id: customer.name_ar for customer in customers}
        self._customers_by_id = {customer.id: customer for customer in customers}
        self.customer.blockSignals(True)
        self.customer.clear()
        self.customer.addItem("عميل نقدي", None)
        for customer in customers:
            label = customer.name_ar
            if customer.balance > Money.zero():
                label = f"{label} — مستحق {money_text(customer.balance)}"
            self.customer.addItem(label, customer.id)
        index = self.customer.findData(current)
        self.customer.setCurrentIndex(index if index >= 0 else 0)
        self.customer.blockSignals(False)
        self._update_customer_hint()

    def _on_customer_changed(self, _index: int = -1) -> None:
        self._update_customer_hint()

    def _sync_checkout_buttons(self) -> None:
        selected = self.customer.currentData()
        has_customer = selected is not None
        if hasattr(self, "credit_button"):
            self.credit_button.setEnabled(
                self._shift_open and self.actor.can(SALES_CREDIT) and has_customer
            )

    def _update_customer_hint(self) -> None:
        selected = self.customer.currentData()
        match = self._customers_by_id.get(int(selected)) if selected is not None else None
        if match is None:
            self.customer_hint.setText(
                "اختر عميلًا مسجلًا لإتاحة البيع آجل / على الحساب."
            )
            self._sync_checkout_buttons()
            return
        limit = match.credit_limit
        has_limit = limit is not None and limit > Money.zero()
        limit_text = (
            money_text(limit) if limit is not None and limit > Money.zero() else "غير محدد"
        )
        hint = (
            f"الرصيد المدين الحالي: {money_text(match.balance)} | "
            f"الحد الأقصى للآجل: {limit_text}"
        )
        if has_limit and limit is not None and match.balance >= limit:
            hint += " — تحذير: الرصيد وصل حد الائتمان أو تجاوزه."
        elif has_limit and limit is not None:
            cart_total = self.cart.totals().total
            if cart_total > Money.zero() and match.balance + cart_total > limit:
                hint += " — تحذير: الفاتورة الحالية تتجاوز حد الائتمان."
        self.customer_hint.setText(hint)
        self._sync_checkout_buttons()

    def _current_customer_name(self) -> str:
        """Return the bare customer name, never the combo label with the balance."""
        selected = self.customer.currentData()
        if selected is None:
            return "عميل نقدي"
        return self._customer_names.get(int(selected), "عميل")

    # ----------------------------------------------------------- live search
    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if (
            watched is self.scan
            and isinstance(event, QKeyEvent)
            and event.type() == QEvent.Type.KeyPress
        ):
            key = event.key()
            if (
                self.suggestions.isVisible()
                and event.modifiers() & Qt.KeyboardModifier.AltModifier
                and int(key) >= int(Qt.Key.Key_1)
                and int(key) <= int(Qt.Key.Key_9)
                and self._add_suggestion(int(key) - int(Qt.Key.Key_1))
            ):
                return True
            if key in (Qt.Key.Key_Down, Qt.Key.Key_Up) and self.suggestions.isVisible():
                self._move_suggestion(1 if key == Qt.Key.Key_Down else -1)
                return True
            if key == Qt.Key.Key_Escape:
                self._clear_suggestions()
                return True
        return super().eventFilter(watched, event)

    def _on_search_text(self, text: str) -> None:
        self._search_text = text.strip()
        self._search_timer.stop()
        if not self._search_text:
            self._clear_suggestions()
            return
        self._search_timer.start()

    def _run_quick_search(self) -> None:
        if self.container.actor is None:
            self._clear_suggestions()
            return
        text = self._search_text or self.scan.text().strip()
        if not text:
            self._clear_suggestions()
            return
        ok, results = attempt_value(
            self,
            lambda: self.container.catalog.quick_search(actor=self.actor, text=text, limit=8),
        )
        if not ok or results is None:
            return
        if text != self.scan.text().strip():
            return
        self._suggestions_cache = list(results)
        self.suggestions.clear()
        for suggestion in results:
            detail = " · ".join(
                part
                for part in (
                    suggestion.form,
                    suggestion.strength,
                    suggestion.scientific_name,
                )
                if part
            )
            label = suggestion.name_ar
            if detail:
                label = f"{label} — {detail}"
            label = f"{label}   |   {money_text(suggestion.retail_price)} ج.م"
            label = f"{label}   |   متاح {qty_text(suggestion.sellable)}"
            if suggestion.is_prescription:
                label = f"{label}   |   روشتة"
            item = QListWidgetItem(label)
            item.setData(Qt.ItemDataRole.UserRole, suggestion.product_id)
            tooltip = f"{suggestion.name_ar} — {suggestion.unit_name}"
            if suggestion.ingredients_summary:
                tooltip += f"\nالمواد الفعالة: {suggestion.ingredients_summary}"  # noqa: RUF001
            if suggestion.barcode:
                tooltip += f"\nباركود: {suggestion.barcode}"  # noqa: RUF001
            item.setToolTip(tooltip)
            self.suggestions.addItem(item)
        self.suggestions.setVisible(bool(results))
        if results:
            self.suggestions.setCurrentRow(0)

    def _move_suggestion(self, delta: int) -> None:
        count = self.suggestions.count()
        if count == 0:
            return
        row = (self.suggestions.currentRow() + delta) % count
        self.suggestions.setCurrentRow(row)

    def _suggestion_clicked(self, item: QListWidgetItem) -> None:
        self._add_suggestion(self.suggestions.row(item))

    def _add_suggestion(self, index: int) -> bool:
        if index < 0 or index >= len(self._suggestions_cache):
            return False
        return self._add_product(self._suggestions_cache[index])

    def _add_product(self, suggestion: ProductSuggestion) -> bool:
        ok, outcome = attempt_value(
            self,
            lambda: self.container.pos.add_product(
                self.actor,
                self.cart,
                product_id=suggestion.product_id,
                quantity=Quantity("1"),
            ),
        )
        if not ok or outcome is None:
            return False
        self._last_code = ""
        self.scan.clear()
        self._clear_suggestions()
        self._after_cart_change()
        self._announce(outcome)
        self._select_last_row()
        self.scan.setFocus()
        return True

    def _clear_suggestions(self) -> None:
        self._search_timer.stop()
        self.suggestions.clear()
        self.suggestions.setVisible(False)
        self._suggestions_cache = []

    @staticmethod
    def _looks_like_barcode(text: str) -> bool:
        cleaned = text.strip()
        return cleaned.startswith("(") or (cleaned.isdigit() and len(cleaned) >= 8)

    def _quick_add_customer(self) -> None:
        dialog = QuickCustomerDialog(self.container, self)
        if not dialog.exec() or dialog.customer_id is None:
            self.scan.setFocus()
            return
        self._load_customers()
        index = self.customer.findData(dialog.customer_id)
        if index >= 0:
            self.customer.setCurrentIndex(index)
        customer_name = self._customer_names.get(dialog.customer_id, "")
        self.notify(f"تمت إضافة العميل «{customer_name}» واختياره.")
        self.scan.setFocus()

    def _refresh_shift(self) -> None:
        ok, shift = attempt_value(self, lambda: self.container.cash.current_shift(actor=self.actor))
        open_now = ok and shift is not None
        if open_now:
            self.shift_label.setText("الوردية مفتوحة — البيع جاهز.")
            self.shift_label.setStyleSheet(f"color: {SUCCESS}; font-weight: 600;")
            self.open_shift_button.setVisible(False)
        else:
            self.shift_label.setText("لا توجد وردية مفتوحة — افتح وردية قبل إتمام البيع.")
            self.shift_label.setStyleSheet(f"color: {WARNING}; font-weight: 600;")
            self.open_shift_button.setVisible(self.actor.can(SHIFT_OPEN))
        self._shift_open = open_now
        self.cash_button.setEnabled(open_now)
        self._sync_checkout_buttons()
        self.invoice_discount_button.setVisible(self.actor.can(SALES_DISCOUNT))

    # --------------------------------------------------------------- scanning
    def handle_scan(self, code: str) -> bool:
        self._scan_code(code)
        return True

    def _manual_entry(self) -> None:
        text = self.scan.text().strip()
        if not text:
            return
        if (
            self.suggestions.isVisible()
            and self.suggestions.currentRow() >= 0
            and self._add_suggestion(self.suggestions.currentRow())
        ):
            return
        self._search_timer.stop()
        if not self._looks_like_barcode(text):
            ok, results = attempt_value(
                self,
                lambda: self.container.catalog.quick_search(actor=self.actor, text=text, limit=1),
            )
            if ok and results and self._add_product(results[0]):
                self.notify(f"أضيف أفضل تطابق: {results[0].name_ar}")
                return
        self.scan.clear()
        self._scan_code(text)

    def _scan_code(self, code: str, quantity: Quantity | None = None) -> None:
        self._clear_suggestions()
        now = int(QDateTime.currentMSecsSinceEpoch())
        window = max(0, self.container.settings.get_int("barcode.duplicate_window_ms", 250))
        if code == self._last_code and now - self._last_ms <= window:
            self.notify("تم تجاهل مسح مكرر خلال فترة قصيرة.")
            self.scan.setFocus()
            return
        try:
            outcome = self.container.pos.scan(self.actor, self.cart, code, quantity)
        except NotFoundError:
            self._open_picker(code)
            return
        except Exception as exc:
            from pharmadesk.ui.widgets import show_exception

            show_exception(self, exc)
            self.scan.setFocus()
            return
        self._last_code = code
        self._last_ms = now
        self._after_cart_change()
        self._announce(outcome)
        self._select_last_row()
        self.scan.setFocus()

    def _announce(self, outcome: ScanOutcome) -> None:
        action = "أضيف" if outcome.added else "زيدت كميته"
        message = (
            f"{action}: {outcome.product_name} — {qty_text(outcome.quantity)} {outcome.unit_name}"
        )
        if outcome.expiry_warning:
            message = f"{message} — تحذير: {outcome.expiry_warning}"
        details: list[str] = []
        if outcome.gs1_batch:
            details.append(f"تشغيلة GS1: {outcome.gs1_batch}")
        if outcome.gs1_expiry:
            details.append(f"صلاحية GS1: {outcome.gs1_expiry}")
        if outcome.gs1_serial:
            details.append(f"تسلسل GS1: {outcome.gs1_serial}")
        if details:
            message = f"{message} — " + " — ".join(details)
        self.notify(message)

        banner = (
            f"آخر إضافة — {outcome.product_name} · "
            f"{qty_text(outcome.quantity)} {outcome.unit_name} · "
            f"{money_text(outcome.line_total)} ج.م"
        )
        if outcome.expiry_warning:
            banner = f"⚠ {banner} — {outcome.expiry_warning}"
            self.last_item_label.setStyleSheet(
                f"color: {WARNING}; background: #fef3c7; "
                "border-radius: 6px; padding: 8px; font-weight: 700;"
            )
        else:
            self.last_item_label.setStyleSheet(
                f"color: {SUCCESS}; background: #ecfdf5; "
                "border-radius: 6px; padding: 8px; font-weight: 700;"
            )
        self.last_item_label.setText(banner)
        self.last_item_label.setVisible(True)

    def _open_picker(self, text: str) -> None:
        dialog = ProductPickerDialog(self.container, text, self)
        if dialog.exec() and dialog.selected_product_id is not None:
            ok, outcome = attempt_value(
                self,
                lambda: self.container.pos.add_product(
                    self.actor,
                    self.cart,
                    product_id=dialog.selected_product_id or 0,
                    unit_id=dialog.selected_unit_id,
                    quantity=dialog.selected_quantity,
                ),
            )
            if ok and outcome is not None:
                self._last_code = ""
                self._after_cart_change()
                self._announce(outcome)
                self._select_last_row()
        self.scan.setFocus()

    # ------------------------------------------------------------------ cart
    def _render_cart(self) -> None:
        self._rows = list(self.cart.items)
        self._batch_plan = self._load_batch_plan()
        summaries = [self._line_batch_summary(item) for item in self._rows]
        rows = []
        for item, (expiry_label, _tooltip) in zip(self._rows, summaries, strict=True):
            amounts = item.amounts()
            rows.append(
                [
                    item.product_name,
                    item.unit_name,
                    qty_text(item.qty_units),
                    expiry_label,
                    money_text(item.unit_price),
                    money_text(item.discount),
                    money_text(amounts.line_total),
                ]
            )
        fill_table(self.table, rows)
        for index, (_expiry_label, tooltip) in enumerate(summaries):
            expiry_item = self.table.item(index, 3)
            if expiry_item is not None:
                expiry_item.setToolTip(tooltip or "لا توجد دفعات متاحة لهذا البند.")
        totals = self.cart.totals()
        self.subtotal_label.setText(money_text(totals.subtotal - totals.line_discount_total))
        self.discount_label.setText(money_text(totals.invoice_discount))
        self.total_label.setText(money_text(totals.total))
        base_qty = qty_text(self.cart.total_base_quantity())
        self.lines_count.setText(f"{len(self._rows)} صنف — {base_qty} وحدة أساسية")
        if self.cart.is_empty():
            self.last_item_label.setVisible(False)
        self._refresh_expiry_banner()
        self._refresh_unit_bar()

    def _load_batch_plan(self) -> list[LineBatchPlan]:
        if self.cart.is_empty() or self.container.actor is None:
            return []
        ok, plan = attempt_value(
            self,
            lambda: self.container.pos.cart_batch_plan(self.actor, self.cart),
        )
        if not ok or plan is None:
            return []
        return list(plan)

    def _line_batch_summary(self, item: CartItem) -> tuple[str, str]:
        lines = [
            line
            for line in self._batch_plan
            if line.product_id == item.product_id and line.unit_id == item.unit_id
        ]
        if not lines:
            return "—", ""
        valid = [line for line in lines if not line.expired]
        expired = [line for line in lines if line.expired]
        tooltip_rows = [
            f"تشغيلة {line.batch_no or '—'} — {line.expiry_date or 'بدون تاريخ'} — "
            f"{qty_text(line.quantity)}" + (" (منتهية)" if line.expired else "")
            for line in lines
        ]
        tooltip = "\n".join(tooltip_rows)
        if not valid:
            return "منتهي — محظور", tooltip
        dates = sorted(line.expiry_date for line in valid if line.expiry_date)
        nearest = dates[0] if dates else ""
        label = nearest or "بدون تاريخ"
        if len(valid) > 1:
            label = f"{label} · {len(valid)} دفعات"
        if expired:
            label = f"{label} · منتهي"
        warning_days = self.container.settings.get_int("expiry.warning_days", 90)
        nearest_date = QDate.fromString(nearest, "yyyy-MM-dd")
        if nearest_date.isValid():
            remaining = QDate.currentDate().daysTo(nearest_date)
            if remaining <= warning_days:
                label = f"⚠ {label}"
        return label, tooltip

    def _refresh_expiry_banner(self) -> None:
        self.expiry_banner.setVisible(False)
        if self.cart.is_empty():
            return
        warning_days = self.container.settings.get_int("expiry.warning_days", 90)
        near: list[str] = []
        expired: list[str] = []
        for line in self._batch_plan:
            if line.expired:
                expired.append(
                    f"{line.product_name}: تشغيلة {line.batch_no} منتهية "
                    f"({line.expiry_date or 'غير محدد'}) — لا يمكن بيعها."
                )
                continue
            expiry_date = QDate.fromString(line.expiry_date, "yyyy-MM-dd")
            if not expiry_date.isValid():
                continue
            remaining = QDate.currentDate().daysTo(expiry_date)
            if remaining <= warning_days:
                near.append(
                    f"{line.product_name}: تشغيلة {line.batch_no} قريبة الانتهاء "
                    f"({line.expiry_date})."
                )
        if not near and not expired:
            return
        has_expired = bool(expired)
        messages = list(dict.fromkeys([*expired, *near]))
        prefix = (
            "حظر صلاحية: الفاتورة تتضمن تشغيلات منتهية الصلاحية لا يمكن بيعها. "
            "لن يسمح النظام بإتمام الدفع.\n"
            if has_expired
            else "تنبيه صلاحية: بعض الأصناف قريبة الانتهاء.\n"
        )
        self.expiry_banner.setText(prefix + "\n".join(messages))
        self.expiry_banner.setStyleSheet(
            f"color: {'white' if has_expired else WARNING}; "
            f"background: {DANGER if has_expired else '#fef3c7'}; "
            "padding: 8px; border-radius: 6px; font-weight: 600;"
        )
        self.expiry_banner.setVisible(True)

    def _expiry_checkout_block(self) -> bool:
        """Show the hard-block reason; never offer an override."""
        warning_days = self.container.settings.get_int("expiry.warning_days", 90)
        ok, alerts = attempt_value(
            self,
            lambda: self.container.pos.expiry_alerts(
                self.actor, self.cart, warning_days=warning_days
            ),
        )
        if not ok or not alerts:
            return False
        blocked = [alert for alert in alerts if alert.expired]
        if not blocked:
            return False
        details = "\n".join(dict.fromkeys(alert.message for alert in blocked))
        warning(
            self,
            "حظر بيع دواء منتهي الصلاحية",
            f"{details}\n\nلا يمكن إتمام البيع. "  # noqa: RUF001
            "استبدل التشغيلة بتشغيلة صالحة أو اعزل/أعدم المنتهي.",
        )
        return True

    def _after_cart_change(self) -> None:
        # Rendering only: the shift cannot change while the cashier is adding
        # lines, and refreshing it here added one query per scanned item.
        self._render_cart()
        self._update_customer_hint()

    def _select_last_row(self) -> None:
        if self.table.rowCount() == 0:
            return
        select_table_row(self.table, self.table.rowCount() - 1)
        self.table.scrollToBottom()
        self._sync_quantity()

    def _select_row_for(self, item: CartItem) -> None:
        for index, row in enumerate(self._rows):
            if row.key == item.key:
                select_table_row(self.table, index)
                self._sync_quantity()
                return
        self._select_last_row()

    def _selected_item(self) -> CartItem | None:
        row = selected_row(self.table)
        if row is None or row >= len(self._rows):
            warning(self, "الفاتورة", "اختر بندًا من الفاتورة أولًا.")
            return None
        return self._rows[row]

    def _sync_quantity(self) -> None:
        item = self._selected_item_silent()
        if item is not None:
            self.quantity.setText(qty_text(item.qty_units))
        self._refresh_unit_bar()

    def _units_for_product(self, product_id: int) -> tuple[UnitRow, ...]:
        cached = self._product_units_cache.get(product_id)
        if cached is not None:
            return cached
        if self.container.actor is None:
            return ()
        ok, detail = attempt_value(
            self,
            lambda: self.container.catalog.get_product(product_id, actor=self.actor),
        )
        if not ok or detail is None:
            units: tuple[UnitRow, ...] = ()
        else:
            units = tuple(
                sorted(
                    detail.units,
                    key=lambda unit: (-unit.factor_to_base.amount, unit.id),
                )
            )
        self._product_units_cache[product_id] = units
        return units

    def _refresh_unit_bar(self) -> None:
        self.unit_bar.flow_layout().clear()
        self._unit_buttons.clear()
        self._quick_unit_buttons.clear()
        item = self._selected_item_silent()
        if item is None:
            self.unit_bar.setVisible(False)
            return
        units = self._units_for_product(item.product_id)
        if not units:
            self.unit_bar.setVisible(False)
            return
        label = QLabel("وحدة الصرف:")
        label.setObjectName("Muted")
        self.unit_bar.addWidget(label)
        for index, unit in enumerate(units):
            button = ghost_button(unit.name_ar)
            button.setCheckable(True)
            button.setChecked(unit.id == item.unit_id)
            button.setMinimumHeight(32)
            tooltip = f"{unit.name_ar} — {money_text(unit.retail_price)} ج.م"
            if index < 4:
                tooltip += f" (Ctrl+{index + 1})"
            button.setToolTip(tooltip)
            button.clicked.connect(
                lambda _checked=False, unit_id=unit.id: self._switch_unit(unit_id)
            )
            self.unit_bar.addWidget(button)
            self._unit_buttons[unit.id] = button
        existing_names = {
            canonical_sub_unit_name(unit.name_ar)
            for unit in units
            if canonical_sub_unit_name(unit.name_ar) is not None
        }
        for unit_name in QUICK_SUB_UNITS:
            if unit_name in existing_names:
                continue
            button = ghost_button(unit_name)
            button.setProperty("quickSubUnit", True)
            button.setMinimumHeight(32)
            if unit_name == STRIP_UNIT:
                tooltip = "إعداد عدد الشرائط في العلبة وحساب سعر الشريط"
            else:
                tooltip = "إعداد عدد الأقراص في العلبة وحساب سعر القرص"
            button.setToolTip(tooltip)
            button.clicked.connect(
                lambda _checked=False, name=unit_name: self._configure_sub_unit(name)
            )
            self.unit_bar.addWidget(button)
            self._quick_unit_buttons[unit_name] = button
        self.unit_bar.addStretch(1)
        self.unit_bar.setVisible(True)

    def _switch_unit_at(self, index: int) -> None:
        item = self._selected_item_silent()
        if item is None:
            return
        units = self._units_for_product(item.product_id)
        if 0 <= index < len(units):
            self._switch_unit(units[index].id)

    def _configure_sub_unit(self, unit_name: str) -> None:
        item = self._selected_item_silent()
        if item is None:
            return
        product_id = item.product_id
        suggested: int | None = None
        ok, detail = attempt_value(
            self,
            lambda: self.container.catalog.get_product(product_id, actor=self.actor),
        )
        if ok and detail is not None:
            suggested = suggest_sub_unit_count(
                unit_name,
                detail.name_ar,
                detail.name_en,
                detail.pack_size,
            )
        dialog = QuickSubUnitDialog(
            self.container,
            product_id,
            unit_name,
            suggested_count=suggested,
            parent=self,
        )
        if not dialog.exec() or dialog.saved_unit_id is None:
            self.scan.setFocus()
            return
        saved_unit_id = dialog.saved_unit_id
        self._product_units_cache.pop(product_id, None)
        self._refresh_unit_bar()
        self._switch_unit(saved_unit_id)

    def _switch_unit(self, unit_id: int) -> None:
        item = self._selected_item_silent()
        if item is None:
            return
        if unit_id == item.unit_id:
            self.scan.setFocus()
            return
        ok, updated = attempt_value(
            self,
            lambda: self.container.pos.change_unit(
                self.actor,
                self.cart,
                product_id=item.product_id,
                from_unit_id=item.unit_id,
                to_unit_id=unit_id,
            ),
        )
        if not ok or updated is None:
            return
        self._after_cart_change()
        self._select_row_for(updated)
        self.notify(
            f"تم تحويل وحدة الصنف «{updated.product_name}» إلى {updated.unit_name} "
            f"بسعر {money_text(updated.unit_price)} ج.م."
        )
        self.scan.setFocus()

    def _selected_item_silent(self) -> CartItem | None:
        row = selected_row(self.table)
        if row is None or row >= len(self._rows):
            return None
        return self._rows[row]

    def _apply_quantity(self) -> None:
        item = self._selected_item_silent()
        if item is None and self._rows:
            item = self._rows[-1]
        if item is None:
            warning(self, "الكمية", "أضف صنفًا إلى الفاتورة أولًا.")
            return
        try:
            parsed = Quantity(self.quantity.text().strip() or "0")
        except Exception:
            warning(self, "الكمية", "أدخل كمية رقمية صحيحة أكبر من صفر.")
            self.quantity.setFocus()
            self.quantity.selectAll()
            return
        if parsed <= Quantity.zero():
            warning(self, "الكمية", "أدخل كمية أكبر من صفر، أو احذف البند.")
            self.quantity.setFocus()
            self.quantity.selectAll()
            return
        ok = attempt(
            self,
            lambda: self.container.pos.set_quantity(
                self.actor, self.cart, item.product_id, item.unit_id, parsed
            ),
        )
        if ok:
            self._after_cart_change()
            self._select_row_for(item)
        self.scan.setFocus()

    def _step_quantity(self, delta: int) -> None:
        item = self._selected_item_silent()
        if item is None and self._rows:
            item = self._rows[-1]
        if item is None:
            warning(self, "الكمية", "أضف صنفًا إلى الفاتورة أولًا.")
            return
        new_value = item.qty_units + Quantity(str(delta))
        if new_value <= Quantity.zero():
            warning(self, "الكمية", "لا يمكن أن تكون الكمية صفرًا أو أقل. استخدم حذف البند.")
            return
        ok = attempt(
            self,
            lambda: self.container.pos.set_quantity(
                self.actor, self.cart, item.product_id, item.unit_id, new_value
            ),
        )
        if ok:
            self._after_cart_change()
            self._select_row_for(item)

    def _remove_selected(self) -> None:
        # Delete is a window shortcut; while the cashier edits text or chooses a
        # customer it must never remove a whole invoice line.
        if isinstance(QApplication.focusWidget(), (QLineEdit, QComboBox)):
            return
        item = self._selected_item()
        if item is None:
            return
        ok = attempt(
            self,
            lambda: self.container.pos.remove(self.actor, self.cart, item.product_id, item.unit_id),
        )
        if ok:
            self._after_cart_change()
            self._select_last_row()

    def _line_discount(self) -> None:
        item = self._selected_item()
        if item is None:
            return
        dialog = AmountDialog("خصم بند", "مبلغ الخصم", self, initial=item.discount)
        if dialog.exec():
            ok = attempt(
                self,
                lambda: self.container.pos.set_line_discount(
                    self.actor,
                    self.cart,
                    item.product_id,
                    item.unit_id,
                    dialog.amount.money(),
                ),
            )
            if ok:
                self._after_cart_change()

    def _invoice_discount(self) -> None:
        dialog = AmountDialog(
            "خصم الفاتورة", "مبلغ الخصم", self, initial=self.cart.invoice_discount
        )
        if dialog.exec():
            ok = attempt(
                self,
                lambda: self.container.pos.set_invoice_discount(
                    self.actor, self.cart, dialog.amount.money()
                ),
            )
            if ok:
                self._after_cart_change()

    # -------------------------------------------------------------- checkout
    def _checkout_cash(self) -> None:
        if self.cart.is_empty():
            warning(self, "الفاتورة", "الفاتورة فارغة. امسح صنفًا أولًا.")
            return
        if self._expiry_checkout_block():
            return
        dialog = CashCheckoutDialog(self.container, self.cart, self.cart.totals().total, self)
        if not dialog.exec() or dialog.checkout is None:
            return
        self._finish_sale(dialog.checkout)

    def _checkout_credit(self) -> None:
        if self.cart.is_empty():
            warning(self, "الفاتورة", "الفاتورة فارغة. امسح صنفًا أولًا.")
            return
        customer_id = self.customer.currentData()
        if customer_id is None:
            warning(
                self,
                "آجل / على الحساب",
                "اختر عميلًا مسجلًا أولًا. البيع آجل / على الحساب لا يُسجل لعميل نقدي.",
            )
            return
        if self._expiry_checkout_block():
            return
        dialog = CreditCheckoutDialog(self.container, self.cart, int(customer_id), self)
        if not dialog.exec() or dialog.checkout is None:
            return
        self._finish_sale(dialog.checkout)

    def _finish_sale(self, result: CheckoutResult) -> None:
        self.cart = self.container.pos.new_cart()
        self._last_code = ""
        self._after_cart_change()
        self._load_customers()
        self.notify(f"تم حفظ الفاتورة {result.doc_no} بإجمالي {money_text(result.total)}")
        try:
            prepared = prepare_sale_receipt(
                self.container.sales,
                self.container.settings,
                self.actor,
                sale_id=result.sale_id,
                change_amount=result.change_amount,
            )
        except Exception as exc:
            # The sale is already committed; a receipt problem must never
            # suggest that the sale failed or try to undo it.
            warning(
                self,
                "الإيصال",
                f"تم حفظ الفاتورة {result.doc_no} بنجاح، لكن تعذر تحضير الإيصال:\n{exc}",
            )
            self.scan.setFocus()
            return
        try:
            ReceiptPreviewDialog(prepared, self).exec()
        except Exception as exc:
            # A preview/printing crash is also isolated from the saved sale.
            warning(
                self,
                "الإيصال",
                f"تم حفظ الفاتورة {result.doc_no} بنجاح، لكن تعذر عرض الإيصال:\n{exc}",
            )
        finally:
            self.scan.setFocus()

    # ----------------------------------------------------------------- misc
    def _new_cart(self) -> None:
        if not self.cart.is_empty():
            from pharmadesk.ui.widgets import confirm

            if not confirm(
                self, "فاتورة جديدة", "هل تريد إلغاء الفاتورة الحالية وبدء فاتورة جديدة؟"
            ):
                return
        self.cart = self.container.pos.new_cart()
        self._last_code = ""
        self._after_cart_change()
        self.scan.setFocus()

    def _open_shift(self) -> None:
        dialog = OpenShiftDialog(self.container, self)
        if dialog.exec():
            self.refresh()


__all__ = [
    "AmountDialog",
    "PosPage",
    "ProductPickerDialog",
    "QuickCustomerDialog",
    "QuickSubUnitDialog",
]
