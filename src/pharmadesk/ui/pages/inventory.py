"""Inventory: batches, expiry, adjustments, write-offs and movements."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QDate
from PySide6.QtWidgets import (
    QComboBox,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QTableWidget,
    QWidget,
)

from pharmadesk.application.dto import (
    BatchRow,
    MovementRow,
    OpeningBalancePreview,
    OpeningBalanceResult,
)
from pharmadesk.application.permissions import (
    INVENTORY_ADJUST,
    INVENTORY_WRITEOFF,
    REPORTS_COST,
    REPORTS_VIEW,
)
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.ui.formatting import (
    money_text,
    movement_type_text,
    parse_money,
    parse_quantity,
    qty_text,
    status_text,
    unit_money_text,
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


class OpeningBatchDialog(FormDialog):
    """Create an opening-stock batch directly, without a purchase invoice."""

    def __init__(self, container: AppContainer, parent: QWidget | None = None) -> None:
        super().__init__("إضافة رصيد أول المدة / تشغيلة جديدة", parent)
        self.container = container
        self.selected_product_id: int | None = None
        self.created: OpeningBalanceResult | None = None
        self.resize(560, 460)

        form = QFormLayout()
        self.product_label = QLabel("لم يتم اختيار صنف")
        self.product_label.setWordWrap(True)
        self.pick_button = ghost_button("اختيار صنف")
        self.pick_button.clicked.connect(self._pick_product)
        set_expanding(self.product_label)
        product_row = make_flow_bar()
        product_row.addWidget(self.product_label, 1)
        product_row.addWidget(self.pick_button)
        form.addRow("الصنف", product_row)
        self.quantity = QLineEdit()
        self.quantity.setPlaceholderText("الكمية بوحدة الصنف الأساسية (مثال: 100)")
        form.addRow("الكمية", self.quantity)
        self.expiry = IsoDateEdit()
        self.expiry.set_iso(QDate.currentDate().addYears(1).toString("yyyy-MM-dd"))
        form.addRow("تاريخ الصلاحية", self.expiry)
        self.batch_no = QLineEdit()
        self.batch_no.setPlaceholderText("رقم التشغيلة كما هو على العبوة")
        form.addRow("رقم التشغيلة", self.batch_no)
        self.unit_cost = QLineEdit()
        self.unit_cost.setPlaceholderText("تكلفة وحدة الصنف الأساسية")
        form.addRow("تكلفة الوحدة", self.unit_cost)
        self.note = QLineEdit()
        self.note.setPlaceholderText("ملاحظة اختيارية للتدقيق")
        form.addRow("ملاحظات", self.note)
        hint = QLabel(
            "تُسجَّل التشغيلة كحركة «رصيد أول المدة» وتحدّث رصيد الصنف ومتوسط التكلفة فقط؛ "
            "لا تُنشئ فاتورة شراء ولا تؤثر على حساب المورد أو الخزينة."
        )
        hint.setWordWrap(True)
        hint.setObjectName("Muted")
        form.addRow(hint)
        self.form_host.addLayout(form)
        self.quantity.setFocus()

    def _pick_product(self) -> None:
        from pharmadesk.ui.pages.pos import ProductPickerDialog

        picker = ProductPickerDialog(
            self.container,
            parent=self,
            title="اختيار صنف لرصيد أول المدة",
        )
        if picker.exec() and picker.selected_product_id is not None:
            self.selected_product_id = picker.selected_product_id
            self.product_label.setText(
                picker.selected_product_name or f"صنف #{self.selected_product_id}"
            )

    def on_accept(self) -> None:
        if self.selected_product_id is None:
            warning(self, "رصيد أول المدة", "اختر الصنف أولًا.")
            return
        try:
            quantity = parse_quantity(self.quantity.text())
        except Exception as exc:
            warning(self, "رصيد أول المدة", str(exc))
            self.quantity.setFocus()
            return
        if quantity <= Quantity.zero():
            warning(self, "رصيد أول المدة", "أدخل كمية أكبر من صفر.")
            self.quantity.setFocus()
            return
        if not self.unit_cost.text().strip():
            warning(self, "رصيد أول المدة", "أدخل تكلفة الوحدة (أو 0 إن كانت مجانية).")
            self.unit_cost.setFocus()
            return
        try:
            unit_cost = parse_money(self.unit_cost.text())
        except Exception as exc:
            warning(self, "رصيد أول المدة", str(exc))
            self.unit_cost.setFocus()
            return
        if unit_cost < Money.zero():
            warning(self, "رصيد أول المدة", "التكلفة لا تكون سالبة.")
            self.unit_cost.setFocus()
            return
        ok, result = attempt_value(
            self,
            lambda: self.container.inventory.create_opening_batch(
                self.container.require_actor(),
                product_id=self.selected_product_id or 0,
                batch_no=self.batch_no.text(),
                expiry_date=self.expiry.iso(),
                quantity=quantity,
                unit_cost=unit_cost,
                note=self.note.text(),
            ),
        )
        if not ok or result is None:
            return
        self.created = result
        self.accept()


class OpeningImportDialog(FormDialog):
    """Preview and post opening-stock rows from a CSV/XLSX file."""

    def __init__(self, container: AppContainer, parent: QWidget | None = None) -> None:
        super().__init__("استيراد أرصدة أول المدة", parent)
        self.container = container
        self.imported: OpeningBalancePreview | None = None
        self._path: Path | None = None
        self.preview_data: OpeningBalancePreview | None = None
        self.resize(980, 620)

        intro = QLabel(
            "اختر ملف Excel (.xlsx) أو CSV يحتوي على الأعمدة: الباركود أو كود الصنف، الكمية، "
            "تاريخ الصلاحية، رقم التشغيلة، التكلفة (وعمود ملاحظات اختياري). "
            "تُعرض معاينة بالصفوف الصالحة والأخطاء والتكرار قبل الترحيل، ولا تُرحّل إلا "
            "الصفوف الصالحة كرصيد أول المدة دون فواتير شراء أو تأثير على الموردين والخزينة."
        )
        intro.setWordWrap(True)
        self.form_host.addWidget(intro)

        file_row = make_flow_bar()
        self.path = QLineEdit()
        self.path.setPlaceholderText("مسار ملف Excel أو CSV")
        self.path.setMinimumWidth(200)
        set_expanding(self.path)
        self.browse_button = ghost_button("اختيار ملف")
        self.browse_button.clicked.connect(self._choose_file)
        self.preview_button = primary_button("معاينة")
        self.preview_button.clicked.connect(self._preview)
        file_row.addWidget(self.path, 1)
        file_row.addWidget(self.browse_button)
        file_row.addWidget(self.preview_button)
        self.form_host.addWidget(file_row)

        self.summary = QLabel("اختر ملفًا ثم اضغط «معاينة».")
        self.summary.setWordWrap(True)
        self.summary.setObjectName("Muted")
        self.form_host.addWidget(self.summary)

        self.table = QTableWidget()
        self.table.setMinimumHeight(260)
        configure_table(
            self.table,
            [
                "الصف",
                "الكود / الباركود",
                "الصنف",
                "التشغيلة",
                "الصلاحية",
                "الكمية",
                "التكلفة",
                "الحالة",
                "الرسالة",
            ],
            stretch=(2, 8),
        )
        self.form_host.addWidget(self.table, 1)
        ok_button = self.buttons.button(QDialogButtonBox.StandardButton.Ok)
        ok_button.setText("استيراد الصفوف الصالحة")
        ok_button.setEnabled(False)

    def _choose_file(self) -> None:
        filename, _selected = QFileDialog.getOpenFileName(
            self,
            "اختيار ملف أرصدة أول المدة",
            "",
            "ملفات Excel أو CSV (*.xlsx *.csv);;كل الملفات (*)",
        )
        if filename:
            self.path.setText(filename)
            self._preview()

    def _preview(self) -> None:
        raw_path = self.path.text().strip()
        if not raw_path:
            warning(self, "استيراد أرصدة أول المدة", "اختر ملف Excel أو CSV أولًا.")
            return
        target = Path(raw_path)
        if not target.is_file():
            warning(self, "استيراد أرصدة أول المدة", "ملف الاستيراد غير موجود.")
            return
        ok, preview = attempt_value(
            self,
            lambda: self.container.inventory.preview_opening_balance_file(
                self.container.require_actor(), path=target
            ),
        )
        if not ok or preview is None:
            self.preview_data = None
            self._path = None
            self._set_ok_enabled(False)
            return
        self._path = target
        self.preview_data = preview
        self._render_rows(preview)
        self.summary.setText(
            f"صفوف صالحة للاستيراد: {preview.valid_count} — "
            f"صفوف بها أخطاء أو تكرار: {preview.error_count}. "
            "لن تُرحّل الصفوف غير الصالحة."
        )
        self._set_ok_enabled(preview.valid_count > 0, preview.valid_count)

    def _render_rows(self, preview: OpeningBalancePreview) -> None:
        fill_table(
            self.table,
            [
                [
                    str(row.row_no),
                    row.identifier,
                    row.product_name or "—",
                    row.batch_no or "—",
                    row.expiry_date or "—",
                    row.qty or "—",
                    row.cost or "—",
                    status_text(row.status),
                    row.message or "—",
                ]
                for row in preview.rows
            ],
        )

    def _set_ok_enabled(self, enabled: bool, valid_count: int = 0) -> None:
        ok_button = self.buttons.button(QDialogButtonBox.StandardButton.Ok)
        ok_button.setEnabled(enabled)
        if enabled:
            ok_button.setText(f"استيراد الصفوف الصالحة ({valid_count})")
        else:
            ok_button.setText("استيراد الصفوف الصالحة")

    def on_accept(self) -> None:
        if self._path is None or self.preview_data is None:
            warning(self, "استيراد أرصدة أول المدة", "اعرض معاينة الملف أولًا.")
            return
        path = self._path
        ok, result = attempt_value(
            self,
            lambda: self.container.inventory.import_opening_balance_file(
                self.container.require_actor(), path=path
            ),
        )
        if not ok or result is None:
            return
        self.preview_data = result
        self._render_rows(result)
        if result.created_count == 0:
            self.summary.setText("لم تُرحّل أي تشغيلة؛ راجع الأخطاء الظاهرة في الجدول.")
            self._set_ok_enabled(False)
            warning(self, "استيراد أرصدة أول المدة", "لم تُرحّل أي تشغيلة صالحة.")
            return
        self.imported = result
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
            movement_type_text(row.movement_type),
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
        self.opening_button = primary_button("إضافة رصيد أول المدة / تشغيلة جديدة")
        self.opening_button.clicked.connect(self._opening_batch)
        self.import_opening_button = ghost_button("استيراد رصيد أول المدة")
        self.import_opening_button.clicked.connect(self._import_opening)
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
            self.opening_button,
            self.import_opening_button,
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

        toolbar = make_flow_bar()
        self.search = QLineEdit()
        self.search.setProperty("scanner_passthrough", True)
        self.search.setPlaceholderText("ابحث بالصنف أو رقم التشغيلة")
        self.search.setMinimumWidth(220)
        set_expanding(self.search)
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
        self.root.addWidget(toolbar)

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
        self.opening_button.setVisible(can_adjust)
        self.import_opening_button.setVisible(can_adjust)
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

    def _opening_batch(self) -> None:
        dialog = OpeningBatchDialog(self.container, self)
        if dialog.exec() and dialog.created is not None:
            result = dialog.created
            self.refresh()
            self.notify(
                f"تم تسجيل رصيد أول المدة: {result.product_name} — "
                f"تشغيلة {result.batch_no} ({qty_text(result.quantity)})."
            )

    def _import_opening(self) -> None:
        dialog = OpeningImportDialog(self.container, self)
        if dialog.exec() and dialog.imported is not None:
            result = dialog.imported
            self.refresh()
            message = f"تم استيراد {result.created_count} تشغيلة رصيد أول المدة."
            if result.error_count:
                message += f" تم تجاهل {result.error_count} صف بها أخطاء أو تكرار."
            self.notify(message)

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


__all__ = ["InventoryPage", "OpeningBatchDialog", "OpeningImportDialog"]
