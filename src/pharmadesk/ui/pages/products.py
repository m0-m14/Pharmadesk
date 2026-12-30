"""Product catalogue: search, edit, units, barcodes and price history."""

from __future__ import annotations

from html import escape as html_escape

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialogButtonBox,
    QFormLayout,
    QFrame,
    QInputDialog,
    QLabel,
    QLineEdit,
    QScrollArea,
    QSizePolicy,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QWidget,
)

from pharmadesk.application.dto import (
    AlternativeRow,
    BarcodeCheck,
    IngredientInput,
    PriceHistoryRow,
    ProductDetail,
    ProductInput,
    ProductRow,
    UnitInput,
    UnitRow,
)
from pharmadesk.application.permissions import (
    CATALOGUE_EDIT,
    CATALOGUE_PRICE_CHANGE,
    REPORTS_COST,
)
from pharmadesk.application.trade_status import trade_status_label
from pharmadesk.application.unit_pricing import derive_sub_unit
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.domain.text import normalize_digits
from pharmadesk.ui.formatting import qty_text, unit_money_text
from pharmadesk.ui.pages.base import BasePage
from pharmadesk.ui.responsive import configure_splitter, make_flow_bar, set_expanding
from pharmadesk.ui.widgets import (
    Card,
    FormDialog,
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
    info,
    primary_button,
    select_table_row,
    selected_id,
    selected_row,
    warning,
)


class ProductDialog(FormDialog):
    def __init__(
        self,
        container: AppContainer,
        parent: QWidget | None = None,
        detail: ProductDetail | None = None,
        *,
        initial_barcode: str = "",
    ) -> None:
        super().__init__("تعديل صنف" if detail else "صنف جديد", parent)
        self.container = container
        self.detail = detail
        self.product_id: int | None = None
        self.setMinimumWidth(520)
        self.resize(680, 740)

        form = QFormLayout()
        form.setSpacing(8)
        self.name_ar = QLineEdit(detail.name_ar if detail else "")
        self.name_en = QLineEdit(detail.name_en if detail else "")
        self.scientific = QLineEdit(detail.scientific_name if detail else "")
        self.form = QLineEdit(detail.form if detail else "")
        self.strength = QLineEdit(detail.strength if detail else "")
        self.internal_code = QLineEdit(detail.internal_code if detail else "")
        self.base_unit = QLineEdit(detail.base_unit_name if detail else "قرص")
        self.min_stock = QLineEdit(qty_text(detail.min_stock) if detail else "0")
        self.min_stock.setPlaceholderText("حد إعادة الطلب")
        self.min_stock.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.price = MoneyEdit()
        self.price.set_money(detail.retail_price if detail else Money.zero())
        self.price.setEnabled(detail is None)
        self.unit_name = QLineEdit(detail.base_unit_name if detail else "علبة")
        self.barcode = QLineEdit(initial_barcode if detail is None else "")
        self.barcode.setPlaceholderText("باركود الوحدة الأساسية (اختياري)")
        self.prescription = QCheckBox("يستلزم روشتة")
        self.prescription.setChecked(detail.is_prescription if detail else False)
        self.route = QLineEdit(detail.route if detail else "")
        self.route.setPlaceholderText("فموي / موضعي / حقن …")
        self.pack_size = QLineEdit(detail.pack_size if detail else "")
        self.pack_size.setPlaceholderText("مثال: 20 قرصًا")
        self.atc_code = QLineEdit(detail.atc_code if detail else "")
        self.atc_code.setPlaceholderText("مثال: N02BE01")
        self.registration_no = QLineEdit(detail.registration_no if detail else "")
        self.storage_conditions = QLineEdit(detail.storage_conditions if detail else "")
        self.storage_conditions.setPlaceholderText("مثال: أقل من 30°م، بعيدًا عن الضوء")

        self.category = QComboBox()
        self.tax_category = QComboBox()
        self.tax_category.addItem("معفى من الضريبة", "exempt")
        self.tax_category.addItem("شامل الضريبة", "inclusive")
        self.tax_category.addItem("غير شامل الضريبة", "exclusive")
        if detail is not None:
            tax_index = self.tax_category.findData(detail.tax_category)
            if tax_index >= 0:
                self.tax_category.setCurrentIndex(tax_index)
        self.manufacturer = QComboBox()
        self._load_lookups()
        if detail is not None:
            category_index = self.category.findData(detail.category_id)
            if category_index >= 0:
                self.category.setCurrentIndex(category_index)
            manufacturer_index = self.manufacturer.findData(detail.manufacturer_id)
            if manufacturer_index >= 0:
                self.manufacturer.setCurrentIndex(manufacturer_index)

        form.addRow("الاسم العربي *", self.name_ar)
        form.addRow("الاسم الإنجليزي", self.name_en)
        form.addRow("الاسم العلمي", self.scientific)
        form.addRow("الشكل الدوائي", self.form)
        form.addRow("التركيز", self.strength)
        form.addRow("طريق الاستخدام", self.route)
        form.addRow("حجم العبوة", self.pack_size)
        form.addRow("رمز ATC", self.atc_code)
        form.addRow("رقم التسجيل", self.registration_no)
        form.addRow("ظروف التخزين", self.storage_conditions)
        form.addRow("الكود الداخلي", self.internal_code)
        form.addRow("التصنيف", self.category)
        form.addRow("فئة الضريبة", self.tax_category)
        form.addRow("الشركة", self.manufacturer)
        form.addRow("الوحدة الأساسية", self.base_unit)
        form.addRow("حد إعادة الطلب", self.min_stock)
        form.addRow("سعر البيع", self.price)
        if detail is None:
            form.addRow("وحدة البيع", self.unit_name)
            form.addRow("الباركود", self.barcode)
        form.addRow("", self.prescription)
        self.form_host.addLayout(form)

        self.form_host.addWidget(QLabel("المواد الفعالة (اسم + تركيز لكل مادة)"))
        self.ingredients = QTableWidget()
        configure_table(
            self.ingredients, ["المادة الفعالة", "التركيز (مثال: 500 mg)"], stretch=(0,)
        )
        self.ingredients.setMinimumHeight(130)
        self.form_host.addWidget(self.ingredients)
        ingredient_buttons = make_flow_bar()
        add_ingredient = ghost_button("إضافة مادة")
        add_ingredient.clicked.connect(self._add_ingredient_row)
        remove_ingredient = ghost_button("حذف مادة")
        remove_ingredient.clicked.connect(self._remove_ingredient_row)
        ingredient_buttons.addWidget(add_ingredient)
        ingredient_buttons.addWidget(remove_ingredient)
        ingredient_buttons.addStretch(1)
        self.form_host.addWidget(ingredient_buttons)
        if detail is not None:
            for ingredient in detail.ingredients:
                self._append_ingredient(ingredient.name, ingredient.strength_text)
            note = QLabel("تغيير السعر يتم من زر «تغيير السعر» لأغراض التدقيق.")
            note.setObjectName("Muted")
            note.setWordWrap(True)
            self.form_host.addWidget(note)
        else:
            self._append_ingredient("", "")

    def _append_ingredient(self, name: str, strength: str) -> None:
        row = self.ingredients.rowCount()
        self.ingredients.insertRow(row)
        self.ingredients.setItem(row, 0, QTableWidgetItem(name))
        self.ingredients.setItem(row, 1, QTableWidgetItem(strength))

    def _add_ingredient_row(self) -> None:
        self._append_ingredient("", "")

    def _remove_ingredient_row(self) -> None:
        row = self.ingredients.currentRow()
        if row >= 0:
            self.ingredients.removeRow(row)

    def _collect_ingredients(self) -> list[IngredientInput]:
        collected: list[IngredientInput] = []
        for row in range(self.ingredients.rowCount()):
            name_item = self.ingredients.item(row, 0)
            strength_item = self.ingredients.item(row, 1)
            name = name_item.text().strip() if name_item is not None else ""
            strength = strength_item.text().strip() if strength_item is not None else ""
            if not name and not strength:
                continue
            if not name or not strength:
                raise ValueError("كل مادة فعالة تحتاج اسمًا وتركيزًا معًا")
            collected.append(IngredientInput(name=name, strength=strength))
        return collected

    def _load_lookups(self) -> None:
        self.category.addItem("بدون تصنيف", None)
        self.manufacturer.addItem("بدون شركة", None)
        ok, categories = attempt_value(
            self,
            lambda: self.container.catalog.list_categories(self.container.require_actor()),
        )
        if ok and categories:
            for category_id, name in categories:
                self.category.addItem(name, category_id)
        ok, manufacturers = attempt_value(
            self,
            lambda: self.container.catalog.list_manufacturers(self.container.require_actor()),
        )
        if ok and manufacturers:
            for manufacturer_id, name in manufacturers:
                self.manufacturer.addItem(name, manufacturer_id)

    def on_accept(self) -> None:
        name = self.name_ar.text().strip()
        if not name:
            warning(self, "بيانات الصنف", "اسم الصنف العربي مطلوب")
            return
        try:
            min_stock = Quantity(self.min_stock.text().strip() or "0")
            price = self.price.money()
            ingredients = self._collect_ingredients()
        except Exception as exc:
            warning(self, "بيانات الصنف", str(exc))
            return
        unit_name = self.unit_name.text().strip() or self.base_unit.text().strip() or "وحدة"
        units: tuple[UnitInput, ...] = ()
        if self.detail is None:
            units = (
                UnitInput(
                    name_ar=unit_name,
                    factor_to_base=Quantity("1"),
                    retail_price=price,
                    barcode=self.barcode.text().strip(),
                    is_default_sale=True,
                    is_default_purchase=True,
                ),
            )
        current = (
            [(ingredient.name, ingredient.strength_text) for ingredient in self.detail.ingredients]
            if self.detail
            else []
        )
        entered = [(item.name, item.strength) for item in ingredients]
        data = ProductInput(
            name_ar=name,
            scientific_name=self.scientific.text(),
            name_en=self.name_en.text(),
            form=self.form.text(),
            strength=self.strength.text(),
            route=self.route.text(),
            pack_size=self.pack_size.text(),
            atc_code=self.atc_code.text(),
            registration_no=self.registration_no.text(),
            storage_conditions=self.storage_conditions.text(),
            internal_code=self.internal_code.text(),
            category_id=_optional_int(self.category.currentData()),
            tax_category=str(self.tax_category.currentData() or "exempt"),
            manufacturer_id=_optional_int(self.manufacturer.currentData()),
            base_unit_name=self.base_unit.text().strip() or "وحدة",
            is_prescription=self.prescription.isChecked(),
            min_stock=min_stock,
            retail_price=self.detail.retail_price if self.detail else price,
            units=units,
            ingredients=tuple(ingredients),
            update_ingredients=self.detail is not None and entered != current,
        )
        actor = self.container.require_actor()
        detail = self.detail
        similar = self._similar_products(data, detail.id if detail else None)
        if similar:
            names = "، ".join(similar[:5])
            warning(
                self,
                "أصناف مشابهة",
                f"يوجد صنف أو أكثر بنفس الاسم/المادة/الشكل والتركيز: {names}.\n"
                "التكرار قد يكون عبوة مختلفة، لذلك لن يُمنع الحفظ.",
            )
        if detail is None:
            ok, product_id = attempt_value(
                self, lambda: self.container.catalog.create_product(actor, data)
            )
        else:
            ok, product_id = attempt_value(
                self,
                lambda: self.container.catalog.update_product(
                    actor, detail.id, data, reason="تعديل بيانات الصنف"
                ),
            )
        if not ok or product_id is None:
            return
        self.product_id = int(product_id)
        self.accept()

    def _similar_products(self, data: ProductInput, exclude_id: int | None) -> list[str]:
        ok, rows = attempt_value(
            self,
            lambda: self.container.catalog.possible_duplicates(
                actor=self.container.require_actor(),
                name_ar=data.name_ar,
                scientific_name=data.scientific_name,
                form=data.form,
                strength=data.strength,
                exclude_id=exclude_id,
            ),
        )
        if not ok or not rows:
            return []
        return [row.name_ar for row in rows]


def _optional_int(value: object) -> int | None:
    return int(value) if isinstance(value, int) else None


class UnitDialog(FormDialog):
    """Add a selling unit; strips can be derived from a box (box = 3 strips)."""

    def __init__(
        self,
        container: AppContainer,
        units: tuple[UnitRow, ...] | list[UnitRow] = (),
        parent: QWidget | None = None,
    ) -> None:
        super().__init__("إضافة وحدة", parent)
        self.container = container
        self.units = tuple(units)
        self.unit_result: tuple[str, UnitInput] | None = None
        form = QFormLayout()
        form.setSpacing(8)
        self.name = QLineEdit()
        self.name.setPlaceholderText("مثال: شريط")
        self.mode = QComboBox()
        self.mode.addItem("وحدة مستقلة (معامل تحويل مباشر)", "direct")
        self.mode.addItem("وحدة فرعية من وحدة أخرى (مثل شريط من علبة)", "derived")
        self.reference = QComboBox()
        for unit in sorted(self.units, key=lambda item: (-item.factor_to_base.amount, item.id)):
            self.reference.addItem(
                f"{unit.name_ar} — المعامل {qty_text(unit.factor_to_base)} — "
                f"{unit_money_text(unit.retail_price)} ج.م",
                unit.id,
            )
        self.count = QLineEdit("3")
        self.count.setPlaceholderText("عدد الشرائط في العلبة، مثال: 3")
        self.count.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.factor = QLineEdit("1")
        self.price = MoneyEdit()
        self.barcode = QLineEdit()
        self.derived_note = QLabel("")
        self.derived_note.setObjectName("Muted")
        self.derived_note.setWordWrap(True)
        form.addRow("اسم الوحدة", self.name)
        form.addRow("نوع التعريف", self.mode)
        form.addRow("الوحدة المرجعية (العلبة)", self.reference)
        form.addRow("عدد الوحدات الفرعية في الوحدة المرجعية", self.count)
        form.addRow("معامل التحويل للوحدة الأساسية", self.factor)
        form.addRow("سعر البيع", self.price)
        form.addRow("باركود", self.barcode)
        form.addRow("", self.derived_note)
        self.form_host.addLayout(form)
        if not self.units:
            self.mode.setCurrentIndex(0)
        else:
            self.mode.setCurrentIndex(1)
        self.mode.currentIndexChanged.connect(self._refresh_preview)
        self.reference.currentIndexChanged.connect(self._refresh_preview)
        self.count.textChanged.connect(self._refresh_preview)
        self._refresh_preview()

    @property
    def is_derived(self) -> bool:
        return str(self.mode.currentData() or "direct") == "derived"

    def _selected_reference(self) -> UnitRow | None:
        unit_id = self.reference.currentData()
        for unit in self.units:
            if unit.id == unit_id:
                return unit
        return None

    def _parsed_count(self) -> int | None:
        raw = normalize_digits(self.count.text().strip())
        try:
            count = int(raw)
        except ValueError:
            return None
        return count if count >= 2 else None

    def _refresh_preview(self) -> None:
        derived = self.is_derived
        self.reference.setEnabled(derived)
        self.count.setEnabled(derived)
        self.factor.setEnabled(not derived)
        self.price.setEnabled(not derived)
        if not derived:
            self.derived_note.setText("")
            return
        reference = self._selected_reference()
        if reference is None:
            self.derived_note.setText("أضف الوحدة المرجعية (مثل العلبة) أولًا ثم أعد المحاولة.")
            return
        count = self._parsed_count()
        if count is None:
            self.derived_note.setText("أدخل عددًا صحيحًا أكبر من أو يساوي 2.")
            return
        factor, price = derive_sub_unit(
            reference.factor_to_base, reference.retail_price, count
        )
        self.factor.setText(qty_text(factor))
        self.price.set_money(price)
        unit_name = self.name.text().strip() or "الوحدة الفرعية"
        self.derived_note.setText(
            f"{count} {unit_name} = 1 {reference.name_ar} — المعامل {qty_text(factor)} — "
            f"السعر {unit_money_text(price)} ج.م. عند تغيير سعر {reference.name_ar} لاحقًا "
            "يُعاد حساب سعر هذه الوحدة تلقائيًا."
        )

    def on_accept(self) -> None:
        name = self.name.text().strip()
        if not name:
            warning(self, "الوحدة", "اسم الوحدة مطلوب")
            return
        barcode = self.barcode.text().strip()
        if self.is_derived:
            reference = self._selected_reference()
            if reference is None:
                warning(self, "الوحدة", "اختر الوحدة المرجعية (مثل العلبة) أولًا")
                return
            count = self._parsed_count()
            if count is None:
                warning(self, "الوحدة", "عدد الوحدات الفرعية يجب أن يكون عددًا صحيحًا 2 على الأقل")
                return
            factor, price = derive_sub_unit(
                reference.factor_to_base, reference.retail_price, count
            )
            if factor <= Quantity.zero():
                warning(self, "الوحدة", "عدد الوحدات الفرعية كبير جدًا على معامل التحويل")
                return
            self.unit_result = (
                name,
                UnitInput(
                    name_ar=name,
                    factor_to_base=factor,
                    retail_price=price,
                    barcode=barcode,
                    is_default_sale=False,
                    derived_from_unit_id=reference.id,
                    sub_unit_count=count,
                ),
            )
        else:
            try:
                factor = Quantity(self.factor.text().strip() or "0")
                price = self.price.money()
            except Exception as exc:
                warning(self, "الوحدة", str(exc))
                return
            if factor <= Quantity.zero():
                warning(self, "الوحدة", "معامل التحويل يجب أن يكون أكبر من صفر")
                return
            self.unit_result = (
                name,
                UnitInput(
                    name_ar=name,
                    factor_to_base=factor,
                    retail_price=price,
                    barcode=barcode,
                    is_default_sale=False,
                ),
            )
        self.accept()


class BarcodeDialog(FormDialog):
    def __init__(
        self,
        container: AppContainer,
        units: tuple[UnitRow, ...],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__("إضافة باركود", parent)
        self.container = container
        form = QFormLayout()
        self.code = QLineEdit()
        self.unit = QComboBox()
        for unit in units:
            self.unit.addItem(unit.name_ar, unit.id)
        self.primary = QCheckBox("باركود رئيسي")
        form.addRow("الباركود", self.code)
        form.addRow("الوحدة", self.unit)
        form.addRow("", self.primary)
        self.form_host.addLayout(form)
        self.code.setFocus()

    def on_accept(self) -> None:
        code = self.code.text().strip()
        if not code:
            warning(self, "الباركود", "أدخل الباركود")
            return
        self.accept()


class PriceDialog(FormDialog):
    def __init__(
        self,
        unit: UnitRow,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__("تغيير سعر البيع", parent)
        self.unit = unit
        form = QFormLayout()
        form.addRow("الوحدة", QLabel(unit.name_ar))
        self.price = MoneyEdit()
        self.price.set_money(unit.retail_price)
        self.reason = QLineEdit()
        form.addRow("السعر الجديد", self.price)
        form.addRow("سبب التغيير", self.reason)
        self.form_host.addLayout(form)
        self.reason.setFocus()

    def on_accept(self) -> None:
        if not self.reason.text().strip():
            warning(self, "تغيير السعر", "سبب تغيير السعر مطلوب للتدقيق")
            return
        self.accept()


class BarcodeTestDialog(FormDialog):
    def __init__(self, container: AppContainer, parent: QWidget | None = None) -> None:
        super().__init__("اختبار باركود", parent)
        self.container = container
        row = make_flow_bar()
        self.code = QLineEdit()
        self.code.setPlaceholderText("الصق أو امسح الباركود ثم اضغط تحقق")
        self.code.setMinimumWidth(180)
        set_expanding(self.code)
        check = primary_button("تحقق")
        check.clicked.connect(self._check)
        row.addWidget(self.code, 1)
        row.addWidget(check)
        self.form_host.addWidget(row)
        self.result_label = QLabel("")
        self.result_label.setWordWrap(True)
        self.form_host.addWidget(self.result_label)
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setText("إغلاق")

    def _check(self) -> None:
        ok, check = attempt_value(
            self,
            lambda: self.container.catalog.test_barcode(
                self.code.text().strip(), actor=self.container.require_actor()
            ),
        )
        if not ok or not isinstance(check, BarcodeCheck):
            return
        if check.valid:
            product = f" — {check.product_name}" if check.product_name else ""
            symbology = check.symbology or "داخلي"
            lines = [f"صالح ({symbology}){product}", f"القيمة: {check.normalized}"]
            self.result_label.setText("\n".join(lines))
            self.result_label.setObjectName("SuccessText")
        else:
            self.result_label.setText(f"غير صالح: {check.message}")
            self.result_label.setObjectName("DangerText")
        self.result_label.setStyleSheet("")


class AlternativesDialog(FormDialog):
    """Read-only catalogue comparison; deliberately offers no substitute action."""

    def __init__(
        self,
        rows: list[AlternativeRow],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__("بدائل داخل الكتالوج — ليست توصية سريرية", parent)
        self.setMinimumSize(620, 360)
        self.resize(920, 480)
        note = QLabel(
            "هذه مقارنة آلية بين أصناف كتالوجك فقط: تتطلب تطابق المواد الفعالة وتركيزاتها "
            "والشكل الصلب وطريق الاستخدام عند وجوده. لا تعتمد على الاسم التجاري أو رمز ATC، "
            "وليست توصية سريرية أو حكمًا بتكافؤ دوائي. القرار للصيدلي."
        )
        note.setObjectName("WarningText")
        note.setWordWrap(True)
        self.form_host.addWidget(note)
        if not rows:
            empty = QLabel(
                "لا توجد بدائل مطابقة تمامًا. الأصناف ذات البيانات الناقصة أو الأشكال السائلة/"
                "الموضعية لا تُقارن آليًا."
            )
            empty.setWordWrap(True)
            self.form_host.addWidget(empty)
        table = QTableWidget()
        configure_table(
            table,
            ["الصنف", "الشكل", "التركيز", "العبوة", "الشركة", "السعر", "المتاح", "الباركود"],
            stretch=(0,),
        )
        fill_table(
            table,
            [
                [
                    row.name_ar,
                    row.form,
                    row.strength,
                    row.pack_size,
                    row.manufacturer,
                    unit_money_text(row.retail_price),
                    qty_text(row.sellable),
                    row.barcode,
                ]
                for row in rows
            ],
            row_ids=[row.product_id for row in rows],
        )
        self.form_host.addWidget(table)
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setText("إغلاق")
        self.buttons.button(QDialogButtonBox.StandardButton.Cancel).setVisible(False)


class PriceHistoryDialog(FormDialog):
    def __init__(
        self,
        product_name: str,
        rows: list[PriceHistoryRow],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(f"تاريخ الأسعار — {product_name}", parent)
        self.setMinimumSize(620, 340)
        self.resize(920, 470)
        price_rows = [row for row in rows if row.kind == "بيع"]
        cost_rows = [row for row in rows if row.kind == "شراء"]
        note = QLabel(
            f"تغييرات سعر البيع: {len(price_rows)} — سطور تكلفة الشراء: {len(cost_rows)}. "
            "تكلفة الشراء تظهر فقط لمن يملك صلاحية التكلفة أو الشراء، وهي قراءة فقط."
        )
        note.setObjectName("Muted")
        note.setWordWrap(True)
        self.form_host.addWidget(note)
        table = QTableWidget()
        configure_table(
            table,
            [
                "التاريخ",
                "النوع",
                "المرجع",
                "المورد",
                "الوحدة",
                "القيمة السابقة",
                "القيمة الجديدة",
                "المستخدم",
                "المصدر",
            ],
            stretch=(2,),
        )
        fill_table(
            table,
            [
                [
                    row.date,
                    row.kind,
                    row.reference,
                    row.supplier,
                    row.unit_name,
                    row.old_value,
                    row.new_value,
                    row.user_name,
                    (
                        f"دليل الأدوية (تسلسل {row.catalog_sequence})"
                        if row.source == "catalog"
                        else "يدوي"
                    ),
                ]
                for row in rows
            ],
        )
        self.form_host.addWidget(table)
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setText("إغلاق")
        self.buttons.button(QDialogButtonBox.StandardButton.Cancel).setVisible(False)


def _print_barcode_document(html: str, parent: QWidget) -> bool:
    """Send a barcode label document to a user-chosen printer."""
    try:
        from PySide6.QtGui import QTextDocument
        from PySide6.QtPrintSupport import QPrintDialog, QPrinter
    except ImportError:
        warning(parent, "طباعة الباركود", "الطباعة غير متاحة على هذا النظام")
        return False
    printer = QPrinter(QPrinter.PrinterMode.HighResolution)
    dialog = QPrintDialog(printer, parent)
    dialog.setWindowTitle("طباعة الباركود")
    if not dialog.exec():
        return False
    document = QTextDocument()
    document.setHtml(html)
    document.print_(printer)
    return True


class ProductsPage(BasePage):
    def __init__(self, container: AppContainer, parent: QWidget | None = None) -> None:
        super().__init__(container, parent)
        self._rows: list[ProductRow] = []
        self._detail: ProductDetail | None = None
        self._barcode_value = ""
        header = PageHeader("الأصناف والأدوية", "الكتالوج وأسعار البيع والوحدات والباركود")
        self.add_button = primary_button("صنف جديد")
        self.add_button.clicked.connect(self._add)
        self.edit_button = ghost_button("تعديل")
        self.edit_button.clicked.connect(self._edit)
        self.toggle_button = ghost_button("إيقاف / تنشيط")
        self.toggle_button.clicked.connect(self._toggle_active)
        self.test_button = ghost_button("اختبار باركود")
        self.test_button.clicked.connect(self._test_barcode)
        header.add_action(self.add_button)
        header.add_action(self.edit_button)
        header.add_action(self.toggle_button)
        header.add_action(self.test_button)
        self.root.addWidget(header)

        toolbar = make_flow_bar()
        self.search = QLineEdit()
        self.search.setProperty("scanner_passthrough", True)
        self.search.setMinimumWidth(220)
        self.search.setPlaceholderText("ابحث بالاسم أو الكود أو الباركود")
        self.search.returnPressed.connect(self.refresh)
        self.include_inactive = QCheckBox("إظهار غير النشط")
        self.include_inactive.stateChanged.connect(lambda _state: self.refresh())
        self.stock_filter = QComboBox()
        self.stock_filter.addItem("كل الأرصدة", "all")
        self.stock_filter.addItem("رصيد قابل للبيع صفر", "out")
        self.stock_filter.addItem("عند/تحت حد الطلب", "low")
        self.stock_filter.addItem("راكدة (بلا بيع حديث)", "dormant")
        self.stock_filter.currentIndexChanged.connect(lambda _index: self.refresh())
        self.catalog_filter = QComboBox()
        self.catalog_filter.addItem("كل المصادر", "")
        self.catalog_filter.addItem("محلي", "local")
        self.catalog_filter.addItem("دليل الأدوية", "catalog")
        self.catalog_filter.currentIndexChanged.connect(lambda _index: self.refresh())
        self.trade_filter = QComboBox()
        self.trade_filter.addItem("كل حالات التداول", "")
        self.trade_filter.addItem("متاح للتداول", "active")
        self.trade_filter.addItem("موقوف مؤقتًا", "suspended")
        self.trade_filter.addItem("مسحوب من التداول", "withdrawn")
        self.trade_filter.currentIndexChanged.connect(lambda _index: self.refresh())
        search_button = primary_button("بحث")
        search_button.clicked.connect(self.refresh)
        toolbar.addWidget(self.search, 1)
        toolbar.addWidget(self.stock_filter)
        toolbar.addWidget(self.catalog_filter)
        toolbar.addWidget(self.trade_filter)
        toolbar.addWidget(self.include_inactive)
        toolbar.addWidget(search_button)
        self.root.addWidget(toolbar)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        self.splitter = splitter
        self.table = QTableWidget()
        configure_table(
            self.table,
            [
                "الصنف",
                "المادة العلمية",
                "الباركود",
                "السعر",
                "الرصيد",
                "حد الطلب",
                "الحالة",
                "التداول",
                "المصدر",
            ],
            stretch=(0,),
        )
        self.table.itemSelectionChanged.connect(self._selection_changed)
        self.table.doubleClicked.connect(lambda _index: self._edit())
        splitter.addWidget(self.table)

        details = Card()
        details.body.addWidget(SectionTitle("تفاصيل الصنف"))
        self.name_label = QLabel("اختر صنفًا لعرض التفاصيل")
        self.name_label.setObjectName("StatValue")
        self.name_label.setWordWrap(True)
        self.name_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.name_label.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.MinimumExpanding
        )
        self.meta_label = QLabel("")
        self.meta_label.setObjectName("Muted")
        self.meta_label.setWordWrap(True)
        self.meta_label.setTextFormat(Qt.TextFormat.PlainText)
        self.meta_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.meta_label.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.MinimumExpanding
        )
        details.body.addWidget(self.name_label)
        details.body.addWidget(self.meta_label)

        ingredients_title = QLabel("المواد الفعالة")
        ingredients_title.setWordWrap(True)
        details.body.addWidget(ingredients_title)
        self.ingredients_table = QTableWidget()
        configure_table(self.ingredients_table, ["المادة الفعالة", "التركيز"], stretch=(0,))
        self.ingredients_table.setMaximumHeight(130)
        details.body.addWidget(self.ingredients_table)
        ingredient_buttons = make_flow_bar()
        self.alternatives_button = ghost_button("بدائل داخل الكتالوج")
        self.alternatives_button.clicked.connect(self._show_alternatives)
        self.price_history_button = ghost_button("تاريخ الأسعار")
        self.price_history_button.clicked.connect(self._show_price_history)
        ingredient_buttons.addWidget(self.alternatives_button)
        ingredient_buttons.addWidget(self.price_history_button)
        ingredient_buttons.addStretch(1)
        details.body.addWidget(ingredient_buttons)

        units_title = QLabel("الوحدات والأسعار")
        units_title.setWordWrap(True)
        details.body.addWidget(units_title)
        self.units_table = QTableWidget()
        configure_table(
            self.units_table,
            ["الوحدة", "المعامل", "السعر", "باركود", "أساسية", "المصدر"],
            stretch=(0,),
        )
        self.units_table.setTextElideMode(Qt.TextElideMode.ElideNone)
        self.units_table.setMinimumHeight(110)
        details.body.addWidget(self.units_table)
        unit_buttons = make_flow_bar()
        add_unit = ghost_button("إضافة وحدة")
        add_unit.clicked.connect(self._add_unit)
        change_price = ghost_button("تغيير السعر")
        change_price.clicked.connect(self._change_price)
        unit_buttons.addWidget(add_unit)
        unit_buttons.addWidget(change_price)
        unit_buttons.addStretch(1)
        details.body.addWidget(unit_buttons)

        barcode_title = QLabel("الباركود")
        barcode_title.setWordWrap(True)
        details.body.addWidget(barcode_title)
        barcode_card = make_flow_bar()
        self.barcode_label = QLabel("—")
        self.barcode_label.setObjectName("StatValue")
        self.barcode_label.setLayoutDirection(Qt.LayoutDirection.LeftToRight)
        self.barcode_label.setMinimumWidth(120)
        self.barcode_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self.barcode_label.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred
        )
        self.barcode_label.setToolTip("الباركود الرئيسي للصنف — يمكن تحديده ونسخه")
        self.copy_barcode_button = ghost_button("نسخ الباركود")
        self.copy_barcode_button.clicked.connect(self._copy_barcode)
        self.print_barcode_button = ghost_button("طباعة الباركود")
        self.print_barcode_button.clicked.connect(self._print_barcode)
        barcode_card.addWidget(self.barcode_label, 1)
        barcode_card.addWidget(self.copy_barcode_button)
        barcode_card.addWidget(self.print_barcode_button)
        details.body.addWidget(barcode_card)
        self.barcodes_table = QTableWidget()
        configure_table(
            self.barcodes_table,
            ["الباركود", "الوحدة", "النوع", "رئيسي", "المصدر"],
            stretch=(1, 2),
        )
        self.barcodes_table.setTextElideMode(Qt.TextElideMode.ElideNone)
        self.barcodes_table.setMinimumHeight(90)
        self.barcodes_table.itemSelectionChanged.connect(self._barcode_row_selected)
        details.body.addWidget(self.barcodes_table)
        barcode_buttons = make_flow_bar()
        add_barcode = ghost_button("إضافة باركود")
        add_barcode.clicked.connect(self._add_barcode)
        self.generate_barcode_button = ghost_button("توليد باركود داخلي")
        self.generate_barcode_button.clicked.connect(self._generate_internal_barcode)
        delete_barcode = danger_button("حذف باركود")
        delete_barcode.clicked.connect(self._delete_barcode)
        barcode_buttons.addWidget(add_barcode)
        barcode_buttons.addWidget(self.generate_barcode_button)
        barcode_buttons.addWidget(delete_barcode)
        barcode_buttons.addStretch(1)
        details.body.addWidget(barcode_buttons)
        details.body.addStretch(1)
        details.setMinimumWidth(280)
        details.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
        details_scroll = QScrollArea()
        details_scroll.setObjectName("ProductDetailsScroll")
        details_scroll.setWidgetResizable(True)
        details_scroll.setFrameShape(QFrame.Shape.NoFrame)
        details_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        details_scroll.setWidget(details)
        details_scroll.setMinimumWidth(300)
        details_scroll.setSizePolicy(
            QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Expanding
        )
        splitter.addWidget(details_scroll)
        configure_splitter(splitter, stretch=(3, 2), sizes=(720, 420))
        self.root.addWidget(splitter, 1)

        can_edit = self.actor.can(CATALOGUE_EDIT)
        self.add_button.setVisible(can_edit)
        self.edit_button.setVisible(can_edit)
        self.toggle_button.setVisible(can_edit)
        add_unit.setVisible(can_edit)
        add_barcode.setVisible(can_edit)
        delete_barcode.setVisible(can_edit)
        self.generate_barcode_button.setVisible(can_edit)
        change_price.setVisible(self.actor.can(CATALOGUE_PRICE_CHANGE))

    def refresh(self) -> None:
        ok, products = attempt_value(
            self,
            lambda: self.container.catalog.search_products(
                actor=self.actor,
                text=self.search.text(),
                include_inactive=self.include_inactive.isChecked(),
                stock_filter=str(self.stock_filter.currentData() or "all"),
                catalog_source=str(self.catalog_filter.currentData() or ""),
                trade_status=str(self.trade_filter.currentData() or ""),
            ),
        )
        if not ok or products is None:
            return
        self._rows = list(products)
        rows = [
            [
                product.name_ar,
                product.scientific_name,
                product.barcode,
                unit_money_text(product.retail_price),
                qty_text(product.on_hand),
                qty_text(product.min_stock),
                "نشط" if product.is_active else "موقوف",
                trade_status_label(product.trade_status),
                "دليل الأدوية" if product.catalog_source == "catalog" else "محلي",
            ]
            for product in products
        ]
        fill_table(self.table, rows, row_ids=[product.id for product in products])
        if products:
            select_table_row(self.table, 0)
        else:
            self._detail = None
            self._barcode_value = ""
            self.name_label.setText("لا توجد أصناف مطابقة")
            self.meta_label.setText("")
            self.barcode_label.setText("—")
            fill_table(self.units_table, [])
            fill_table(self.barcodes_table, [])
            fill_table(self.ingredients_table, [])

    def focus_on(self, payload: object) -> None:
        """Apply a search text or stock filter sent by the dashboard."""
        text = ""
        stock_filter = ""
        if isinstance(payload, dict):
            text = str(payload.get("text") or "")
            stock_filter = str(payload.get("stock_filter") or "")
        elif isinstance(payload, str):
            text = payload
        self.search.setText(text)
        if stock_filter:
            index = self.stock_filter.findData(stock_filter)
            if index >= 0:
                self.stock_filter.blockSignals(True)
                self.stock_filter.setCurrentIndex(index)
                self.stock_filter.blockSignals(False)
        self.refresh()

    def _selection_changed(self) -> None:
        product_id = selected_id(self.table)
        if product_id is None:
            return
        ok, detail = attempt_value(
            self, lambda: self.container.catalog.get_product(product_id, actor=self.actor)
        )
        if not ok or not isinstance(detail, ProductDetail):
            return
        self._detail = detail
        self.name_label.setText(detail.name_ar)
        cost_text = (
            f" | التكلفة (متوسط): {unit_money_text(detail.cost_wac)}"
            if self.actor.can(REPORTS_COST)
            else ""
        )
        # Short lines (at most two fields each) keep the wrapped label readable
        # inside the scrollable details panel and never clip the header.
        meta_lines = [
            f"الكود: {detail.internal_code or '—'} | التصنيف: {detail.category or '—'}",
            f"الشركة: {detail.manufacturer or '—'} | الشكل: {detail.form or '—'}",
            f"التركيز: {detail.strength or '—'} | الطريق: {detail.route or '—'}",
            f"العبوة: {detail.pack_size or '—'} | ATC: {detail.atc_code or '—'}",
            f"تسجيل: {detail.registration_no or '—'} | التخزين: {detail.storage_conditions or '—'}",
            f"السعر: {unit_money_text(detail.retail_price)}{cost_text} | "
            f"الرصيد: {qty_text(detail.on_hand)}",
            f"المصدر: {'دليل الأدوية' if detail.catalog_source == 'catalog' else 'محلي'} | "
            f"الكود العالمي: {detail.catalog_global_code or '—'}",
            f"تسلسل المزامنة: "
            f"{detail.catalog_sequence if detail.catalog_sequence is not None else '—'} | "
            f"حالة التداول: {trade_status_label(detail.trade_status)}",
        ]
        self.meta_label.setText("\n".join(meta_lines))
        self.meta_label.updateGeometry()
        self.name_label.updateGeometry()
        fill_table(
            self.ingredients_table,
            [[ingredient.name, ingredient.strength_text] for ingredient in detail.ingredients],
        )
        fill_table(
            self.units_table,
            [
                [
                    unit.name_ar,
                    qty_text(unit.factor_to_base),
                    unit_money_text(unit.retail_price),
                    "، ".join(unit.barcodes),
                    "نعم" if unit.is_default_sale else "",
                    "دليل الأدوية" if unit.catalog_source == "catalog" else "محلي",
                ]
                for unit in detail.units
            ],
            row_ids=[unit.id for unit in detail.units],
        )
        # Keep the barcode column wide enough for the full 13-digit code.
        self.units_table.resizeColumnToContents(3)
        self.units_table.resizeColumnToContents(1)
        self.units_table.resizeColumnToContents(2)
        fill_table(
            self.barcodes_table,
            [
                [
                    barcode.barcode,
                    barcode.unit_name,
                    barcode.symbology,
                    "نعم" if barcode.is_primary else "",
                    "دليل الأدوية" if barcode.catalog_source == "catalog" else "محلي",
                ]
                for barcode in detail.barcodes
            ],
            row_ids=[barcode.id for barcode in detail.barcodes],
        )
        self.barcodes_table.resizeColumnToContents(0)
        primary = next(
            (barcode for barcode in detail.barcodes if barcode.is_primary),
            detail.barcodes[0] if detail.barcodes else None,
        )
        self._barcode_value = primary.barcode if primary is not None else ""
        self.barcode_label.setText(self._barcode_value or "—")

    def _barcode_row_selected(self) -> None:
        detail = self._detail
        if detail is None:
            return
        row = selected_row(self.barcodes_table)
        if row is None or row >= len(detail.barcodes):
            return
        barcode = detail.barcodes[row]
        self._barcode_value = barcode.barcode
        self.barcode_label.setText(barcode.barcode)

    def _copy_barcode(self) -> None:
        value = self._barcode_value
        if not value:
            warning(self, "نسخ الباركود", "لا يوجد باركود لهذا الصنف")
            return
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(value)
        info(self, "الباركود", f"تم نسخ الباركود: {value}")

    def _print_barcode(self) -> None:
        detail = self._detail
        value = self._barcode_value
        if detail is None or not value:
            warning(self, "طباعة الباركود", "لا يوجد باركود لهذا الصنف")
            return
        unit_name = ""
        unit_price: Money | None = None
        for barcode in detail.barcodes:
            if barcode.barcode != value:
                continue
            unit_name = barcode.unit_name
            unit_price = next(
                (unit.retail_price for unit in detail.units if unit.id == barcode.unit_id),
                None,
            )
            break
        if not unit_name:
            unit_name = detail.base_unit_name
        price_line = (
            f"<div style='font-size:12pt'>السعر: {unit_money_text(unit_price)} ج.م</div>"
            if unit_price is not None
            else ""
        )
        html = (
            "<html dir='rtl'><head><meta charset='utf-8'></head>"
            "<body style='font-family: Arial, sans-serif; text-align: center;'>"
            f"<div style='font-size:16pt; font-weight:bold'>{html_escape(detail.name_ar)}</div>"
            f"<div style='font-size:12pt'>الوحدة: {html_escape(unit_name)}</div>"
            "<div style='font-size:22pt; font-family: Consolas, monospace; "
            "letter-spacing: 3px; margin: 8px 0;' dir='ltr'>"
            f"{html_escape(value)}</div>"
            f"{price_line}"
            "</body></html>"
        )
        if _print_barcode_document(html, self):
            info(self, "طباعة الباركود", f"تم إرسال الباركود {value} إلى الطابعة")

    def _add(self) -> None:
        dialog = ProductDialog(self.container, self)
        if dialog.exec():
            self.refresh()

    def _edit(self) -> None:
        if self._detail is None:
            warning(self, "تعديل صنف", "اختر صنفًا أولًا")
            return
        dialog = ProductDialog(self.container, self, self._detail)
        if dialog.exec():
            self.refresh()

    def _toggle_active(self) -> None:
        detail = self._detail
        if detail is None:
            warning(self, "حالة الصنف", "اختر صنفًا أولًا")
            return
        new_state = not detail.is_active
        reason, accepted = QInputDialog.getText(
            self, "سبب التغيير", "اكتب سبب إيقاف/تنشيط الصنف (للتدقيق):"
        )
        if not accepted or not reason.strip():
            return
        ok = attempt(
            self,
            lambda: self.container.catalog.set_product_active(
                self.actor, detail.id, new_state, reason
            ),
        )
        if ok:
            self.refresh()

    def _test_barcode(self) -> None:
        BarcodeTestDialog(self.container, self).exec()

    def _add_unit(self) -> None:
        detail = self._detail
        if detail is None:
            warning(self, "إضافة وحدة", "اختر صنفًا أولًا")
            return
        dialog = UnitDialog(self.container, detail.units, self)
        if not dialog.exec():
            return
        if dialog.unit_result is None:
            return
        _name, data = dialog.unit_result
        ok = attempt(self, lambda: self.container.catalog.add_unit(self.actor, detail.id, data))
        if ok:
            self._select_product(detail.id)
            self.refresh()

    def _select_product(self, product_id: int) -> None:
        for row in range(self.table.rowCount()):
            item = self.table.item(row, 0)
            if item is not None and item.data(Qt.ItemDataRole.UserRole) == product_id:
                select_table_row(self.table, row)
                return

    def _add_barcode(self) -> None:
        detail = self._detail
        if detail is None:
            warning(self, "إضافة باركود", "اختر صنفًا أولًا")
            return
        dialog = BarcodeDialog(self.container, detail.units, self)
        if not dialog.exec():
            return
        ok = attempt(
            self,
            lambda: self.container.catalog.add_barcode(
                self.actor,
                product_id=detail.id,
                unit_id=int(dialog.unit.currentData()),
                code=dialog.code.text().strip(),
                is_primary=dialog.primary.isChecked(),
            ),
        )
        if ok:
            info(self, "الباركود", "تمت إضافة الباركود")
            self.refresh()

    def _delete_barcode(self) -> None:
        if self._detail is None:
            return
        barcode_id = selected_id(self.barcodes_table)
        if barcode_id is None:
            warning(self, "حذف باركود", "اختر باركودًا من القائمة")
            return
        if not confirm(self, "حذف باركود", "سيتم حذف الباركود نهائيًا. هل تريد المتابعة؟"):
            return
        reason, accepted = QInputDialog.getText(
            self, "سبب الحذف", "اكتب سبب حذف الباركود (للتدقيق):"
        )
        if not accepted or not reason.strip():
            return
        ok = attempt(
            self,
            lambda: self.container.catalog.delete_barcode(self.actor, barcode_id, reason),
        )
        if ok:
            self.refresh()

    def _show_alternatives(self) -> None:
        detail = self._detail
        if detail is None:
            warning(self, "البدائل", "اختر صنفًا أولًا")
            return
        ok, rows = attempt_value(
            self, lambda: self.container.catalog.alternatives(self.actor, detail.id)
        )
        if not ok or rows is None:
            return
        AlternativesDialog(list(rows), self).exec()

    def _show_price_history(self) -> None:
        detail = self._detail
        if detail is None:
            warning(self, "تاريخ الأسعار", "اختر صنفًا أولًا")
            return
        ok, rows = attempt_value(
            self, lambda: self.container.catalog.price_history(self.actor, detail.id)
        )
        if not ok or rows is None:
            return
        PriceHistoryDialog(detail.name_ar, list(rows), self).exec()

    def _generate_internal_barcode(self) -> None:
        detail = self._detail
        if detail is None:
            warning(self, "باركود داخلي", "اختر صنفًا أولًا")
            return
        if not detail.units:
            warning(self, "باركود داخلي", "أضف وحدة بيع أولًا")
            return
        labels = [f"{unit.name_ar} — {unit_money_text(unit.retail_price)}" for unit in detail.units]
        choice, accepted = QInputDialog.getItem(
            self, "توليد باركود داخلي", "اختر الوحدة:", labels, 0, False
        )
        if not accepted:
            return
        unit = detail.units[labels.index(choice)]
        ok, row = attempt_value(
            self,
            lambda: self.container.catalog.generate_internal_barcode(
                self.actor, product_id=detail.id, unit_id=unit.id
            ),
        )
        if ok and row is not None:
            info(self, "باركود داخلي", f"تم توليد الباركود: {row.barcode}")
            self.refresh()

    def _change_price(self) -> None:
        detail = self._detail
        if detail is None:
            return
        row = selected_row(self.units_table)
        if row is None or row >= len(detail.units):
            warning(self, "تغيير السعر", "اختر وحدة من جدول الوحدات")
            return
        unit = detail.units[row]
        dialog = PriceDialog(unit, self)
        if not dialog.exec():
            return
        ok = attempt(
            self,
            lambda: self.container.catalog.change_price(
                self.actor,
                product_id=detail.id,
                unit_id=unit.id,
                new_price=dialog.price.money(),
                reason=dialog.reason.text().strip(),
            ),
        )
        if ok:
            self.refresh()


__all__ = ["ProductsPage"]
