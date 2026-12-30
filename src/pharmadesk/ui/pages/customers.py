"""Customers: records, statements, collections, aging and write-offs."""

from __future__ import annotations

from html import escape

from PySide6.QtCore import QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialogButtonBox,
    QFormLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QTableWidget,
    QWidget,
)

from pharmadesk.application.customer_service import (
    format_statement_message,
    whatsapp_url,
)
from pharmadesk.application.dto import CustomerRow, LedgerRow
from pharmadesk.application.permissions import (
    CREDIT_COLLECT,
    CREDIT_WRITEOFF,
    CUSTOMERS_EDIT,
)
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.domain.money import Money
from pharmadesk.ui.formatting import ledger_entry_text, money_text
from pharmadesk.ui.pages.base import BasePage
from pharmadesk.ui.responsive import make_flow_bar, set_expanding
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
    primary_button,
    selected_id,
    warning,
)


def _optional_money(text: str) -> Money | None:
    from pharmadesk.ui.formatting import parse_money

    return parse_money(text) if text.strip() else None


class CustomerDialog(FormDialog):
    def __init__(
        self,
        container: AppContainer,
        parent: QWidget | None = None,
        customer: CustomerRow | None = None,
    ) -> None:
        super().__init__("تعديل عميل" if customer else "عميل جديد", parent)
        self.container = container
        self.customer = customer
        form = QFormLayout()
        self.name = QLineEdit(customer.name_ar if customer else "")
        self.phone = QLineEdit(customer.phone if customer else "")
        self.address = QLineEdit(customer.address if customer else "")
        self.credit_limit = QLineEdit(
            f"{customer.credit_limit.amount:.2f}"
            if customer
            and customer.credit_limit is not None
            and customer.credit_limit > Money.zero()
            else ""
        )
        self.credit_limit.setPlaceholderText("اتركه فارغًا أو 0 لعدم تحديد حد آجل")
        self.current_balance = QLabel(
            money_text(customer.balance) if customer is not None else money_text(Money.zero())
        )
        self.current_balance.setObjectName("StatValue")
        self.opening = MoneyEdit()
        form.addRow("اسم العميل *", self.name)
        form.addRow("الهاتف", self.phone)
        form.addRow("العنوان", self.address)
        form.addRow("الحد الأقصى للآجل", self.credit_limit)
        form.addRow("الرصيد المدين الحالي", self.current_balance)
        if customer is None:
            form.addRow("رصيد افتتاحي", self.opening)
        self.form_host.addLayout(form)
        self.name.setFocus()

    def on_accept(self) -> None:
        name = self.name.text().strip()
        if not name:
            warning(self, "العميل", "اسم العميل مطلوب")
            return
        try:
            limit = _optional_money(self.credit_limit.text())
        except Exception as exc:
            warning(self, "العميل", str(exc))
            return
        actor = self.container.require_actor()
        customer = self.customer
        if customer is None:
            ok = attempt(
                self,
                lambda: self.container.customers.create_customer(
                    actor,
                    name=name,
                    phone=self.phone.text(),
                    address=self.address.text(),
                    credit_limit=limit,
                    opening_balance=self.opening.money(),
                ),
            )
        else:
            ok = attempt(
                self,
                lambda: self.container.customers.update_customer(
                    actor,
                    customer.id,
                    name=name,
                    phone=self.phone.text(),
                    address=self.address.text(),
                    credit_limit=limit,
                    is_active=customer.is_active,
                ),
            )
        if ok:
            self.accept()


class CustomerStatementDialog(FormDialog):
    def __init__(
        self,
        container: AppContainer,
        customer: CustomerRow,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(f"كشف حساب — {customer.name_ar}", parent)
        self.container = container
        self.customer = customer
        self.resize(920, 640)
        actor = container.require_actor()
        ok, statement = attempt_value(
            self,
            lambda: container.customers.statement_summary(customer.id, actor=actor),
        )
        self.statement = statement if ok and statement is not None else None
        self.rows: list[LedgerRow] = list(self.statement.rows) if self.statement else []
        self.message = (
            format_statement_message(self.statement) if self.statement is not None else ""
        )

        limit = (
            self.statement.credit_limit
            if self.statement is not None
            else customer.credit_limit
        )
        limit_text = (
            money_text(limit)
            if limit is not None and limit > Money.zero()
            else "غير محدد"
        )
        if self.statement is not None:
            summary_text = (
                f"الرصيد المدين الحالي: {money_text(self.statement.balance)} | "
                f"الحد الأقصى للآجل: {limit_text}\n"
                f"إجمالي المسحوبات: {money_text(self.statement.total_debit)} | "
                f"المدفوعات: {money_text(self.statement.total_payments)}"
            )
        else:
            summary_text = (
                f"الرصيد المدين الحالي: {money_text(customer.balance)} | "
                f"الحد الأقصى للآجل: {limit_text}"
            )
        summary = QLabel(summary_text)
        summary.setObjectName("StatValue")
        summary.setWordWrap(True)
        self.form_host.addWidget(summary)

        actions = make_flow_bar()
        self.copy_button = ghost_button("نسخ الرسالة")
        self.copy_button.clicked.connect(self._copy_message)
        self.whatsapp_button = primary_button("مشاركة واتساب")
        self.whatsapp_button.setToolTip(
            "فتح واتساب برسالة كشف الحساب على رقم هاتف العميل"
        )
        self.whatsapp_button.clicked.connect(self._open_whatsapp)
        self.print_button = ghost_button("طباعة كشف الحساب")
        self.print_button.clicked.connect(self._print_statement)
        actions.addWidget(self.copy_button)
        actions.addWidget(self.whatsapp_button)
        actions.addWidget(self.print_button)
        actions.addStretch(1)
        self.form_host.addWidget(actions)
        self.status_label = QLabel("")
        self.status_label.setObjectName("Muted")
        self.status_label.setWordWrap(True)
        self.form_host.addWidget(self.status_label)

        self.form_host.addWidget(SectionTitle("نص كشف الحساب للمشاركة"))
        self.message_edit = QPlainTextEdit()
        self.message_edit.setReadOnly(True)
        self.message_edit.setPlainText(self.message)
        self.message_edit.setMaximumHeight(150)
        self.form_host.addWidget(self.message_edit)

        self.form_host.addWidget(SectionTitle("حركات الحساب"))
        self.ledger = QTableWidget()
        configure_table(
            self.ledger,
            ["التاريخ", "النوع", "البيان", "مدين", "دائن", "الرصيد"],
            stretch=(2,),
        )
        self.form_host.addWidget(self.ledger, 1)
        if self.rows:
            fill_table(self.ledger, _ledger_rows(self.rows))

        self.form_host.addWidget(SectionTitle("فواتير آجلة غير مسددة"))
        self.sales = QTableWidget()
        configure_table(
            self.sales,
            ["الفاتورة", "التاريخ", "الإجمالي", "المدفوع", "المتبقي", "الحالة"],
        )
        self.form_host.addWidget(self.sales, 1)
        ok, sales = attempt_value(
            self,
            lambda: container.customers.open_credit_sales(customer.id, actor=actor),
        )
        if ok and sales:
            fill_table(
                self.sales,
                [
                    [
                        sale.doc_no,
                        sale.business_date,
                        money_text(sale.total),
                        money_text(sale.paid_total),
                        money_text(sale.due_total),
                        sale.payment_status,
                    ]
                    for sale in sales
                ],
            )
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setText("إغلاق")
        self.buttons.button(QDialogButtonBox.StandardButton.Cancel).setVisible(False)

    def _copy_message(self) -> None:
        if not self.message:
            warning(self, "كشف الحساب", "لا توجد بيانات كشف حساب للنسخ")
            return
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(self.message)
        self.status_label.setText("تم نسخ نص كشف الحساب.")

    def _open_whatsapp(self) -> None:
        if not self.message:
            warning(self, "كشف الحساب", "لا توجد بيانات كشف حساب للمشاركة")
            return
        phone = (
            self.statement.phone
            if self.statement is not None and self.statement.phone
            else self.customer.phone
        )
        url = whatsapp_url(phone, self.message)
        if not url:
            warning(
                self,
                "مشاركة واتساب",
                "رقم هاتف العميل غير مسجل. أضف رقم الهاتف من بيانات العميل أولًا.",
            )
            return
        QDesktopServices.openUrl(QUrl(url))
        self.status_label.setText(f"تم فتح واتساب على الرقم: {phone}")

    def _statement_html(self) -> str:
        statement = self.statement
        customer_name = statement.customer_name if statement else self.customer.name_ar
        pharmacy_name = statement.pharmacy_name if statement else "صيدلية"
        parts = [
            "<html dir='rtl'><head><meta charset='utf-8'></head><body>",
            f"<h2>{escape(pharmacy_name)}</h2>",
            f"<h3>كشف حساب العميل — {escape(customer_name)}</h3>",
        ]
        if statement is not None:
            parts.append(
                f"<p>إجمالي المسحوبات: {money_text(statement.total_debit)} ج.م &nbsp;|&nbsp; "
                f"المدفوعات: {money_text(statement.total_payments)} ج.م &nbsp;|&nbsp; "
                f"الرصيد المتبقي: {money_text(statement.balance)} ج.م</p>"
            )
        parts.append(
            "<table border='1' cellspacing='0' cellpadding='4' width='100%'>"
            "<tr><th>التاريخ</th><th>النوع</th><th>البيان</th>"
            "<th>مدين</th><th>دائن</th><th>الرصيد</th></tr>"
        )
        for row in self.rows:
            parts.append(
                "<tr>"
                f"<td>{escape(row.business_date)}</td>"
                f"<td>{escape(ledger_entry_text(row.entry_type))}</td>"
                f"<td>{escape(row.description)}</td>"
                f"<td>{money_text(row.debit) if row.debit > Money.zero() else ''}</td>"
                f"<td>{money_text(row.credit) if row.credit > Money.zero() else ''}</td>"
                f"<td>{money_text(row.balance)}</td>"
                "</tr>"
            )
        parts.append("</table></body></html>")
        return "".join(parts)

    def _print_statement(self) -> None:
        try:
            from PySide6.QtGui import QTextDocument
            from PySide6.QtPrintSupport import QPrintDialog, QPrinter
        except ImportError:
            warning(self, "طباعة", "طباعة الكشف غير متاحة على هذا النظام")
            return
        document = QTextDocument()
        document.setHtml(self._statement_html())
        printer = QPrinter(QPrinter.PrinterMode.HighResolution)
        dialog = QPrintDialog(printer, self)
        dialog.setWindowTitle("طباعة كشف الحساب")
        if dialog.exec():
            document.print_(printer)
            self.status_label.setText("تم إرسال كشف الحساب إلى الطابعة.")


def _ledger_rows(rows: list[LedgerRow]) -> list[list[str]]:
    return [
        [
            row.business_date,
            ledger_entry_text(row.entry_type),
            row.description,
            money_text(row.debit),
            money_text(row.credit),
            money_text(row.balance),
        ]
        for row in rows
    ]


class CollectDialog(FormDialog):
    def __init__(
        self,
        container: AppContainer,
        customer: CustomerRow,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__("تسجيل سداد", parent)
        self.container = container
        self.customer = customer
        form = QFormLayout()
        form.addRow("العميل", QLabel(customer.name_ar))
        form.addRow("الرصيد المدين الحالي", QLabel(money_text(customer.balance)))
        self.amount = MoneyEdit()
        form.addRow("مبلغ السداد", self.amount)
        self.method = QComboBox()
        self.method.addItem("نقدي", "cash")
        self.method.addItem("بطاقة", "card")
        self.method.addItem("تحويل بنكي", "transfer")
        form.addRow("الطريقة", self.method)
        self.notes = QLineEdit()
        form.addRow("ملاحظات", self.notes)
        hint = QLabel("يُسجل السداد على الوردية المفتوحة ويُضاف إلى درج النقدية عند الدفع النقدي.")
        hint.setObjectName("Muted")
        hint.setWordWrap(True)
        self.form_host.addLayout(form)
        self.form_host.addWidget(hint)
        self.amount.setFocus()

    def on_accept(self) -> None:
        ok = attempt(
            self,
            lambda: self.container.customers.collect_payment(
                self.container.require_actor(),
                customer_id=self.customer.id,
                amount=self.amount.money(),
                method=str(self.method.currentData()),
                notes=self.notes.text(),
            ),
        )
        if ok:
            self.accept()


class WriteOffDialog(FormDialog):
    def __init__(
        self,
        container: AppContainer,
        customer: CustomerRow,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__("إعدام مديونية", parent)
        self.container = container
        self.customer = customer
        form = QFormLayout()
        form.addRow("العميل", QLabel(customer.name_ar))
        form.addRow("المديونية", QLabel(money_text(customer.balance)))
        self.amount = MoneyEdit()
        form.addRow("المبلغ المراد إعدامه", self.amount)
        self.approver = QLineEdit()
        form.addRow("اسم المعتمد", self.approver)
        self.reason = QLineEdit()
        form.addRow("سبب الإعدام", self.reason)
        self.form_host.addLayout(form)

    def on_accept(self) -> None:
        ok = attempt(
            self,
            lambda: self.container.customers.write_off_debt(
                self.container.require_actor(),
                customer_id=self.customer.id,
                amount=self.amount.money(),
                reason=self.reason.text(),
                approver=self.approver.text(),
            ),
        )
        if ok:
            self.accept()


class AgingDialog(FormDialog):
    def __init__(self, container: AppContainer, parent: QWidget | None = None) -> None:
        super().__init__("أعمار المديونيات", parent)
        self.resize(760, 460)
        table = QTableWidget()
        configure_table(
            table,
            ["العميل", "الرصيد", "حتى 30", "31-60", "61-90", "91-180", "أكثر من 180"],
            stretch=(0,),
        )
        ok, buckets = attempt_value(
            self,
            lambda: container.customers.aging(actor=container.require_actor()),
        )
        if ok and buckets:
            fill_table(
                table,
                [
                    [
                        bucket.customer_name,
                        money_text(bucket.balance),
                        money_text(bucket.current),
                        money_text(bucket.days_31_60),
                        money_text(bucket.days_61_90),
                        money_text(bucket.days_91_180),
                        money_text(bucket.days_over_180),
                    ]
                    for bucket in buckets
                ],
            )
        self.form_host.addWidget(table)
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setText("إغلاق")


class CustomersPage(BasePage):
    def __init__(self, container: AppContainer, parent: QWidget | None = None) -> None:
        super().__init__(container, parent)
        self._rows: list[CustomerRow] = []
        header = PageHeader("العملاء", "الحسابات والمديونيات والتحصيل والبيع الآجل")
        self.add_button = primary_button("عميل جديد")
        self.add_button.clicked.connect(self._add)
        self.edit_button = ghost_button("تعديل")
        self.edit_button.clicked.connect(self._edit)
        self.statement_button = ghost_button("كشف حساب / مشاركة واتساب")
        self.statement_button.clicked.connect(self._statement)
        self.collect_button = primary_button("تسجيل سداد")
        self.collect_button.clicked.connect(self._collect)
        self.aging_button = ghost_button("أعمار الديون")
        self.aging_button.clicked.connect(self._aging)
        self.writeoff_button = danger_button("إعدام مديونية")
        self.writeoff_button.clicked.connect(self._writeoff)
        for button in (
            self.add_button,
            self.edit_button,
            self.statement_button,
            self.collect_button,
            self.aging_button,
            self.writeoff_button,
        ):
            header.add_action(button)
        self.root.addWidget(header)

        toolbar = make_flow_bar()
        self.search = QLineEdit()
        self.search.setProperty("scanner_passthrough", True)
        self.search.setPlaceholderText("ابحث بالاسم أو الهاتف أو الكود")
        self.search.setMinimumWidth(220)
        set_expanding(self.search)
        self.search.returnPressed.connect(self.refresh)
        search_button = primary_button("بحث")
        search_button.clicked.connect(self.refresh)
        toolbar.addWidget(self.search, 1)
        toolbar.addWidget(search_button)
        self.root.addWidget(toolbar)

        card = Card()
        card.body.addWidget(SectionTitle("قائمة العملاء"))
        self.table = QTableWidget()
        configure_table(
            self.table,
            ["الكود", "العميل", "الهاتف", "الرصيد المدين الحالي", "الحد الأقصى للآجل", "الحالة"],
            stretch=(1,),
        )
        self.table.doubleClicked.connect(lambda _index: self._statement())
        card.body.addWidget(self.table)
        self.root.addWidget(card, 1)

        self.add_button.setVisible(self.actor.can(CUSTOMERS_EDIT))
        self.edit_button.setVisible(self.actor.can(CUSTOMERS_EDIT))
        self.collect_button.setVisible(self.actor.can(CREDIT_COLLECT))
        self.writeoff_button.setVisible(self.actor.can(CREDIT_WRITEOFF))

    def refresh(self) -> None:
        ok, customers = attempt_value(
            self,
            lambda: self.container.customers.list_customers(
                actor=self.actor, text=self.search.text()
            ),
        )
        if not ok or customers is None:
            return
        self._rows = list(customers)
        fill_table(
            self.table,
            [
                [
                    customer.code,
                    customer.name_ar,
                    customer.phone,
                    money_text(customer.balance),
                    money_text(customer.credit_limit)
                    if customer.credit_limit and customer.credit_limit > Money.zero()
                    else "غير محدد",
                    "نشط" if customer.is_active else "موقوف",
                ]
                for customer in customers
            ],
            row_ids=[customer.id for customer in customers],
        )

    def _selected(self) -> CustomerRow | None:
        customer_id = selected_id(self.table)
        if customer_id is None:
            warning(self, "العملاء", "اختر عميلًا من القائمة")
            return None
        return next((item for item in self._rows if item.id == customer_id), None)

    def _add(self) -> None:
        if CustomerDialog(self.container, self).exec():
            self.refresh()

    def _edit(self) -> None:
        customer = self._selected()
        if customer is not None and CustomerDialog(self.container, self, customer).exec():
            self.refresh()

    def _statement(self) -> None:
        customer = self._selected()
        if customer is not None:
            CustomerStatementDialog(self.container, customer, self).exec()

    def _collect(self) -> None:
        customer = self._selected()
        if customer is None:
            return
        if customer.balance <= Money.zero():
            warning(self, "تسجيل سداد", "لا توجد مديونية على هذا العميل")
            return
        if CollectDialog(self.container, customer, self).exec():
            self.refresh()

    def _aging(self) -> None:
        AgingDialog(self.container, self).exec()

    def focus_on(self, payload: object) -> None:
        if payload == "aging":
            self._aging()
        elif isinstance(payload, dict):
            text = payload.get("text")
            if isinstance(text, str) and text:
                self.search.setText(text)
                self.refresh()

    def _writeoff(self) -> None:
        customer = self._selected()
        if customer is None:
            return
        if customer.balance <= Money.zero():
            warning(self, "إعدام مديونية", "لا توجد مديونية على هذا العميل")
            return
        if WriteOffDialog(self.container, customer, self).exec():
            self.refresh()


__all__ = ["CustomersPage"]
