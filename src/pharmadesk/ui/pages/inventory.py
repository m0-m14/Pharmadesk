"""Inventory: batches, expiry, adjustments, write-offs and movements."""

from __future__ import annotations

from PySide6.QtWidgets import (
    QComboBox,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QTableWidget,
    QWidget,
)

from pharmadesk.application.dto import BatchRow, MovementRow
from pharmadesk.application.permissions import (
    INVENTORY_ADJUST,
    INVENTORY_WRITEOFF,
    REPORTS_COST,
    REPORTS_VIEW,
)
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.ui.formatting import money_text, qty_text, status_text, unit_money_text
from pharmadesk.ui.pages.base import BasePage
from pharmadesk.ui.widgets import (
    Card,
    FormDialog,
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
    selected_id,
    warning,
)


class AdjustDialog(FormDialog):
    def __init__(
        self,
        container: AppContainer,
        batch: BatchRow,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__("تسوية مخزون", parent)
        self.container = container
        self.batch = batch
        self._can_set_cost = container.require_actor().can(REPORTS_COST)
        form = QFormLayout()
        form.addRow("الصنف", QLabel(batch.product_name))
        form.addRow("التشغيلة", QLabel(batch.batch_no))
        form.addRow("الرصيد الحالي", QLabel(qty_text(batch.qty_on_hand)))
        self.delta = QLineEdit()
        self.delta.setPlaceholderText("مثال: 10 أو -3")
        self.unit_cost = QLineEdit()
        self.unit_cost.setPlaceholderText("اتركه فارغًا لاستخدام WAC الحالي")
        self.reason = QLineEdit()
        self.opening = QComboBox()
        self.opening.addItem("تسوية عادية", False)
        self.opening.addItem("رصيد افتتاحي", True)
        form.addRow("مقدار التغيير", self.delta)
        form.addRow("تكلفة الوحدة (اختياري)", self.unit_cost)
        form.addRow("نوع الحركة", self.opening)
        form.addRow("السبب", self.reason)
        self.form_host.addLayout(form)
        self.delta.textChanged.connect(self._sync_cost_state)
        self._sync_cost_state()
        self.delta.setFocus()

    def _sync_cost_state(self) -> None:
        positive = False
        try:
            positive = Quantity(self.delta.text().strip() or "0") > Quantity.zero()
        except Exception:
            positive = False
        self.unit_cost.setEnabled(self._can_set_cost and positive)
        if not self._can_set_cost:
            self.unit_cost.setToolTip(
                "يتطلب صلاحية عرض تقارير التكلفة؛ ستُستخدم تكلفة WAC الحالية تلقائيًا."
            )
        elif not positive:
            self.unit_cost.setToolTip("يُستخدم حقل التكلفة مع التسوية الموجبة فقط.")
        else:
            self.unit_cost.setToolTip("اتركه فارغًا لاستخدام WAC الحالي.")

    def on_accept(self) -> None:
        try:
            delta = Quantity(self.delta.text().strip() or "0")
        except Exception as exc:
            warning(self, "تسوية مخزون", str(exc))
            return
        unit_cost: Money | None = None
        raw_cost = self.unit_cost.text().strip()
        if delta > Quantity.zero() and self._can_set_cost and raw_cost:
            try:
                unit_cost = Money(raw_cost)
            except Exception as exc:
                warning(self, "تسوية مخزون", str(exc))
                return
        ok = attempt(
            self,
            lambda: self.container.inventory.adjust(
                self.container.require_actor(),
                batch_id=self.batch.id,
                qty_delta=delta,
                reason=self.reason.text(),
                is_opening=bool(self.opening.currentData()),
                unit_cost=unit_cost,
            ),
        )
        if ok:
            self.accept()


class WriteOffDialog(FormDialog):
    def __init__(
        self,
        container: AppContainer,
        batch: BatchRow,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__("إعدام تشغيلة", parent)
        self.container = container
        self.batch = batch
        form = QFormLayout()
        form.addRow("الصنف", QLabel(batch.product_name))
        form.addRow("التشغيلة", QLabel(batch.batch_no))
        form.addRow("الكمية", QLabel(qty_text(batch.qty_on_hand)))
        self.reason = QLineEdit()
        self.approver = QLineEdit()
        form.addRow("سبب الإعدام", self.reason)
        form.addRow("اسم المعتمد", self.approver)
        self.form_host.addLayout(form)
        self.reason.setFocus()

    def on_accept(self) -> None:
        ok = attempt(
            self,
            lambda: self.container.inventory.write_off(
                self.container.require_actor(),
                batch_id=self.batch.id,
                reason=self.reason.text(),
                approver=self.approver.text(),
            ),
        )
        if ok:
            self.accept()


class MovementsDialog(FormDialog):
    def __init__(self, container: AppContainer, parent: QWidget | None = None) -> None:
        super().__init__("حركات المخزون", parent)
        self.resize(900, 520)
        self.table = QTableWidget()
        configure_table(
            self.table,
            ["التاريخ", "الصنف", "التشغيلة", "التغيير", "النوع", "المرجع", "السبب", "المستخدم"],
            stretch=(1, 5),
        )
        self.form_host.addWidget(self.table)
        ok, rows = attempt_value(
            self,
            lambda: container.inventory.movements(actor=container.require_actor(), limit=1000),
        )
        if ok and rows:
            fill_table(self.table, _movement_rows(rows))
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setText("إغلاق")


def _movement_rows(rows: list[MovementRow]) -> list[list[str]]:
    return [
        [
            row.ts[:19].replace("T", " "),
            row.product_name,
            row.batch_no,
            qty_text(row.qty_delta),
            row.movement_type,
            row.reference,
            row.reason,
            row.user_name,
        ]
        for row in rows
    ]


class InventoryPage(BasePage):
    def __init__(self, container: AppContainer, parent: QWidget | None = None) -> None:
        super().__init__(container, parent)
        self._rows: list[BatchRow] = []
        header = PageHeader("المخزون والتشغيلات", "الصلاحيات والتسويات والإعدام وحركات المخزون")
        self.adjust_button = primary_button("تسوية رصيد")
        self.adjust_button.clicked.connect(self._adjust)
        self.writeoff_button = danger_button("إعدام تشغيلة")
        self.writeoff_button.clicked.connect(self._writeoff)
        self.quarantine_button = ghost_button("حجر تشغيلة")
        self.quarantine_button.clicked.connect(self._quarantine)
        self.movements_button = ghost_button("حركات المخزون")
        self.movements_button.clicked.connect(self._movements)
        self.integrity_button = ghost_button("فحص الاتساق")
        self.integrity_button.clicked.connect(self._integrity)
        for button in (
            self.adjust_button,
            self.writeoff_button,
            self.quarantine_button,
            self.movements_button,
            self.integrity_button,
        ):
            header.add_action(button)
        self.root.addWidget(header)

        self.value_label = QLabel("")
        self.value_label.setObjectName("Muted")
        self.root.addWidget(self.value_label)

        toolbar = QHBoxLayout()
        self.search = QLineEdit()
        self.search.setProperty("scanner_passthrough", True)
        self.search.setPlaceholderText("ابحث بالصنف أو رقم التشغيلة")
        self.search.returnPressed.connect(self.refresh)
        self.status = QComboBox()
        self.status.addItem("كل الحالات", "")
        for code in ("active", "expired", "writeoff", "quarantined", "depleted", "shortage"):
            self.status.addItem(status_text(code), code)
        self.status.currentIndexChanged.connect(lambda _index: self.refresh())
        self.include_empty = QComboBox()
        self.include_empty.addItem("إخفاء الأرصدة الصفرية", False)
        self.include_empty.addItem("إظهار كل التشغيلات", True)
        self.include_empty.currentIndexChanged.connect(lambda _index: self.refresh())
        search_button = primary_button("بحث")
        search_button.clicked.connect(self.refresh)
        toolbar.addWidget(self.search, 1)
        toolbar.addWidget(self.status)
        toolbar.addWidget(self.include_empty)
        toolbar.addWidget(search_button)
        self.root.addLayout(toolbar)

        card = Card()
        card.body.addWidget(SectionTitle("التشغيلات"))
        self.table = QTableWidget()
        configure_table(
            self.table,
            [
                "الصنف",
                "التشغيلة",
                "الصلاحية",
                "المتبقي يوم",
                "الرصيد",
                "التكلفة",
                "المورد",
                "الحالة",
            ],
            stretch=(0,),
        )
        card.body.addWidget(self.table)
        self.root.addWidget(card, 1)

        can_adjust = self.actor.can(INVENTORY_ADJUST)
        self.adjust_button.setVisible(can_adjust)
        self.writeoff_button.setVisible(self.actor.can(INVENTORY_WRITEOFF))
        self.quarantine_button.setVisible(self.actor.can(INVENTORY_WRITEOFF))
        self.integrity_button.setVisible(self.actor.can(REPORTS_VIEW))

    def refresh(self) -> None:
        ok, batches = attempt_value(
            self,
            lambda: self.container.inventory.list_batches(
                actor=self.actor,
                text=self.search.text(),
                status=str(self.status.currentData()) or None,
                include_empty=bool(self.include_empty.currentData()),
            ),
        )
        if not ok or batches is None:
            return
        self._rows = list(batches)
        fill_table(
            self.table,
            [
                [
                    batch.product_name,
                    batch.batch_no,
                    batch.expiry_date or "بدون",
                    str(batch.days_to_expiry) if batch.days_to_expiry is not None else "—",
                    qty_text(batch.qty_on_hand),
                    unit_money_text(batch.unit_cost) if self.actor.can(REPORTS_COST) else "—",
                    batch.supplier_name,
                    status_text(batch.status)
                    + (" — منتهية (محسوبة)" if batch.expired and batch.status == "active" else ""),
                ]
                for batch in batches
            ],
            row_ids=[batch.id for batch in batches],
        )
        if self.actor.can(REPORTS_COST):
            ok, value = attempt_value(
                self, lambda: self.container.inventory.total_stock_value(self.actor)
            )
            if ok and value is not None:
                self.value_label.setText(f"قيمة المخزون بالتكلفة: {money_text(value)}")
        else:
            self.value_label.setText("")

    def _selected(self) -> BatchRow | None:
        batch_id = selected_id(self.table)
        if batch_id is None:
            warning(self, "المخزون", "اختر تشغيلة من القائمة")
            return None
        return next((item for item in self._rows if item.id == batch_id), None)

    def _adjust(self) -> None:
        batch = self._selected()
        if batch is not None and AdjustDialog(self.container, batch, self).exec():
            self.refresh()

    def _writeoff(self) -> None:
        batch = self._selected()
        if batch is not None and WriteOffDialog(self.container, batch, self).exec():
            self.refresh()

    def _quarantine(self) -> None:
        batch = self._selected()
        if batch is None:
            return
        reason, accepted = QInputDialog.getText(
            self, "حجر تشغيلة", "اكتب سبب حجر التشغيلة (للتدقيق):"
        )
        if not accepted or not reason.strip():
            return
        ok = attempt(
            self,
            lambda: self.container.inventory.quarantine(
                self.actor, batch_id=batch.id, reason=reason
            ),
        )
        if ok:
            self.refresh()

    def _movements(self) -> None:
        MovementsDialog(self.container, self).exec()

    def _integrity(self) -> None:
        ok, result = attempt_value(
            self, lambda: self.container.inventory.integrity_check(actor=self.actor)
        )
        if not ok or result is None:
            return
        valid, message = result
        if valid:
            info(self, "فحص الاتساق", message)
        else:
            warning(self, "فحص الاتساق", message)


__all__ = ["InventoryPage"]
