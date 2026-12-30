"""Cash desk: shifts, expenses, deposits and withdrawals."""

from __future__ import annotations

from PySide6.QtWidgets import (
    QComboBox,
    QFormLayout,
    QLabel,
    QLineEdit,
    QTableWidget,
    QTabWidget,
    QWidget,
)

from pharmadesk.application.dto import ShiftSummary
from pharmadesk.application.permissions import (
    CASH_EXPENSE,
    CASH_MOVEMENT,
    SHIFT_CLOSE,
    SHIFT_OPEN,
)
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.ui.formatting import (
    direction_text,
    money_text,
    receipt_method_text,
    status_text,
)
from pharmadesk.ui.pages.base import BasePage
from pharmadesk.ui.pages.dashboard import OpenShiftDialog
from pharmadesk.ui.theme import SUCCESS, WARNING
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
    warning,
)


class CloseShiftDialog(FormDialog):
    def __init__(
        self,
        container: AppContainer,
        summary: ShiftSummary,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__("إغلاق الوردية", parent)
        self.container = container
        form = QFormLayout()
        form.addRow("النقدية المتوقعة", QLabel(money_text(summary.expected_cash)))
        form.addRow("مبيعات الوردية", QLabel(money_text(summary.sales_total)))
        form.addRow("مصروفات الوردية", QLabel(money_text(summary.expenses_total)))
        self.counted = MoneyEdit()
        self.counted.set_money(summary.expected_cash)
        self.reason = QLineEdit()
        self.reason.setPlaceholderText("سبب الفرق إن وجد")
        form.addRow("النقدية المعدودة فعليًا", self.counted)
        form.addRow("ملاحظات / سبب الفرق", self.reason)
        self.form_host.addLayout(form)
        self.counted.setFocus()

    def on_accept(self) -> None:
        ok = attempt(
            self,
            lambda: self.container.cash.close_shift(
                self.container.require_actor(),
                counted_cash=self.counted.money(),
                reason=self.reason.text() or "إغلاق وردية من شاشة الخزينة",
            ),
        )
        if ok:
            self.accept()


class ExpenseDialog(FormDialog):
    def __init__(self, container: AppContainer, parent: QWidget | None = None) -> None:
        super().__init__("تسجيل مصروف", parent)
        self.container = container
        form = QFormLayout()
        self.category = QLineEdit()
        self.category.setPlaceholderText("مثال: كهرباء، إيجار، نظافة")
        self.amount = MoneyEdit()
        self.note = QLineEdit()
        form.addRow("بند المصروف", self.category)
        form.addRow("المبلغ", self.amount)
        form.addRow("ملاحظات", self.note)
        self.form_host.addLayout(form)
        self.category.setFocus()

    def on_accept(self) -> None:
        ok = attempt(
            self,
            lambda: self.container.cash.add_expense(
                self.container.require_actor(),
                category=self.category.text(),
                amount=self.amount.money(),
                note=self.note.text(),
            ),
        )
        if ok:
            self.accept()


class MovementDialog(FormDialog):
    def __init__(self, container: AppContainer, parent: QWidget | None = None) -> None:
        super().__init__("حركة نقدية", parent)
        self.container = container
        form = QFormLayout()
        self.direction = QComboBox()
        self.direction.addItem("إيداع نقدي", "in")
        self.direction.addItem("سحب نقدي", "out")
        self.amount = MoneyEdit()
        self.category = QLineEdit("adjustment")
        self.notes = QLineEdit()
        form.addRow("نوع الحركة", self.direction)
        form.addRow("المبلغ", self.amount)
        form.addRow("التصنيف", self.category)
        form.addRow("ملاحظات", self.notes)
        self.form_host.addLayout(form)
        self.amount.setFocus()

    def on_accept(self) -> None:
        ok = attempt(
            self,
            lambda: self.container.cash.add_cash_movement(
                self.container.require_actor(),
                direction=str(self.direction.currentData()),
                amount=self.amount.money(),
                category=self.category.text(),
                notes=self.notes.text(),
            ),
        )
        if ok:
            self.accept()


class CashPage(BasePage):
    def __init__(self, container: AppContainer, parent: QWidget | None = None) -> None:
        super().__init__(container, parent)
        self._summary: ShiftSummary | None = None
        header = PageHeader("الخزينة والورديات", "النقدية والوردية والمصروفات والحركات")
        self.open_button = primary_button("فتح وردية")
        self.open_button.clicked.connect(self._open)
        self.close_button = danger_button("إغلاق الوردية")
        self.close_button.clicked.connect(self._close)
        self.expense_button = ghost_button("مصروف")
        self.expense_button.clicked.connect(self._expense)
        self.movement_button = ghost_button("إيداع / سحب")
        self.movement_button.clicked.connect(self._movement)
        self.refresh_button = ghost_button("تحديث")
        self.refresh_button.clicked.connect(self.refresh)
        for button in (
            self.open_button,
            self.close_button,
            self.expense_button,
            self.movement_button,
            self.refresh_button,
        ):
            header.add_action(button)
        self.root.addWidget(header)

        summary_card = Card()
        summary_card.body.addWidget(SectionTitle("الوردية الحالية"))
        self.status_label = QLabel("لا توجد وردية مفتوحة")
        self.status_label.setObjectName("WarningText")
        self.status_label.setWordWrap(True)
        summary_card.body.addWidget(self.status_label)
        self.summary_label = QLabel("")
        self.summary_label.setWordWrap(True)
        summary_card.body.addWidget(self.summary_label)
        self.root.addWidget(summary_card)

        tabs = QTabWidget()
        self.movements = QTableWidget()
        configure_table(
            self.movements,
            ["الوقت", "النوع", "التصنيف", "المبلغ", "المرجع", "ملاحظات", "المستخدم"],
            stretch=(5,),
        )
        tabs.addTab(self.movements, "حركات النقدية")

        self.expenses = QTableWidget()
        configure_table(
            self.expenses, ["الوقت", "البند", "المبلغ", "ملاحظات", "المستخدم"], stretch=(3,)
        )
        tabs.addTab(self.expenses, "المصروفات")

        self.shifts = QTableWidget()
        configure_table(
            self.shifts,
            [
                "التاريخ",
                "المستخدم",
                "الافتتاحي",
                "المتوقع",
                "المعدود",
                "الفرق",
                "الحالة",
            ],
        )
        tabs.addTab(self.shifts, "سجل الورديات")
        self.root.addWidget(tabs, 1)

        self.open_button.setVisible(self.actor.can(SHIFT_OPEN))
        self.close_button.setVisible(self.actor.can(SHIFT_CLOSE))
        self.expense_button.setVisible(self.actor.can(CASH_EXPENSE))
        self.movement_button.setVisible(self.actor.can(CASH_MOVEMENT))

    def refresh(self) -> None:
        ok, summary = attempt_value(
            self, lambda: self.container.cash.current_shift(actor=self.actor)
        )
        self._summary = summary if ok else None
        if self._summary is None:
            self.status_label.setText("لا توجد وردية مفتوحة — افتح وردية لبدء العمل.")
            self.status_label.setStyleSheet(f"color: {WARNING}; font-weight: 600;")
            self.summary_label.setText("")
            self.open_button.setEnabled(True)
            self.close_button.setEnabled(False)
            shift_id = None
        else:
            shift = self._summary
            today = self.container.clock.today().isoformat()
            if shift.business_date < today:
                self.status_label.setText(
                    f"تنبيه: وردية قديمة مفتوحة — {shift.user_name} — تاريخها "
                    f"{shift.business_date} (اليوم {today})؛ يُنصح بإغلاقها وفتح وردية جديدة."
                )
                self.status_label.setStyleSheet(f"color: {WARNING}; font-weight: 600;")
            else:
                self.status_label.setText(
                    f"وردية مفتوحة — {shift.user_name} — {shift.business_date}"
                )
                self.status_label.setStyleSheet(f"color: {SUCCESS}; font-weight: 600;")
            tender_text = " | ".join(
                f"{receipt_method_text(method)}: {money_text(amount)}"
                for method, amount in shift.tender_totals
            )
            summary_text = (
                f"الافتتاحي: {money_text(shift.opening_float)} | "
                f"نقدي داخل: {money_text(shift.cash_in)} | خارج: {money_text(shift.cash_out)} | "
                f"المتوقع: {money_text(shift.expected_cash)} | "
                f"المبيعات: {money_text(shift.sales_total)} ({shift.sales_count} فاتورة) | "
                f"آجل جديد اليوم: {money_text(shift.credit_total)} | "
                f"المصروفات: {money_text(shift.expenses_total)}"
            )
            if tender_text:
                summary_text += f" | حسب وسيلة الدفع: {tender_text}"
            self.summary_label.setText(summary_text)
            self.open_button.setEnabled(False)
            self.close_button.setEnabled(True)
            shift_id = shift.shift_id
        self._load_movements(shift_id)
        self._load_expenses(shift_id)
        self._load_shifts()

    def _load_movements(self, shift_id: int | None) -> None:
        ok, rows = attempt_value(
            self,
            lambda: self.container.cash.list_movements(
                actor=self.actor, shift_id=shift_id, limit=500
            ),
        )
        if not ok or rows is None:
            return
        fill_table(
            self.movements,
            [
                [
                    row.ts[:19].replace("T", " "),
                    direction_text(row.direction),
                    row.category,
                    money_text(row.amount),
                    row.reference,
                    row.notes,
                    row.user_name,
                ]
                for row in rows
            ],
        )

    def _load_expenses(self, shift_id: int | None) -> None:
        ok, rows = attempt_value(
            self,
            lambda: self.container.cash.list_expenses(
                actor=self.actor, shift_id=shift_id, limit=500
            ),
        )
        if not ok or rows is None:
            return
        fill_table(
            self.expenses,
            [
                [
                    row.ts[:19].replace("T", " "),
                    row.category,
                    money_text(row.amount),
                    row.note,
                    row.user_name,
                ]
                for row in rows
            ],
        )

    def _load_shifts(self) -> None:
        ok, rows = attempt_value(
            self, lambda: self.container.cash.list_shifts(actor=self.actor, limit=100)
        )
        if not ok or rows is None:
            return
        fill_table(
            self.shifts,
            [
                [
                    shift.business_date,
                    shift.user_name,
                    money_text(shift.opening_float),
                    money_text(shift.expected_cash),
                    money_text(shift.counted_cash),
                    money_text(shift.variance),
                    status_text(shift.status),
                ]
                for shift in rows
            ],
        )

    def _open(self) -> None:
        if OpenShiftDialog(self.container, self).exec():
            self.refresh()

    def _close(self) -> None:
        if self._summary is None:
            warning(self, "إغلاق الوردية", "لا توجد وردية مفتوحة")
            return
        if CloseShiftDialog(self.container, self._summary, self).exec():
            self.refresh()

    def _expense(self) -> None:
        if ExpenseDialog(self.container, self).exec():
            self.refresh()

    def _movement(self) -> None:
        if MovementDialog(self.container, self).exec():
            self.refresh()


__all__ = ["CashPage"]
