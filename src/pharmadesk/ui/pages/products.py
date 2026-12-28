"""Product catalogue: search, edit, units, barcodes and price history."""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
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
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.ui.formatting import qty_text, unit_money_text
from pharmadesk.ui.pages.base import BasePage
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
    ) -> None:
        super().__init__("تعديل صنف" if detail else "صنف جديد", parent)
        self.container = container
        self.detail = detail
        self.product_id: int | None = None
        self.setMinimumWidth(580)
        self.resize(700, 820)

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
        self.barcode = QLineEdit()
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
        ingredient_buttons = QHBoxLayout()
        add_ingredient = ghost_button("إضافة مادة")
        add_ingredient.clicked.connect(self._add_ingredient_row)
        remove_ingredient = ghost_button("حذف مادة")
        remove_ingredient.clicked.connect(self._remove_ingredient_row)
        ingredient_buttons.addWidget(add_ingredient)
        ingredient_buttons.addWidget(remove_ingredient)
        ingredient_buttons.addStretch(1)
        self.form_host.addLayout(ingredient_buttons)
        if detail is not None:
            for ingredient in detail.ingredients:
                self._append_ingredient(ingredient.name, ingredient.strength_text)
            note = QLabel("تغيير السعر يتم من زر «تغيير السعر» لأغراض التدقيق.")
            note.setObjectName("Muted")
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
    def __init__(self, container: AppContainer, parent: QWidget | None = None) -> None:
        super().__init__("إضافة وحدة", parent)
        self.container = container
        self.unit_result: tuple[str, UnitInput] | None = None
        form = QFormLayout()
        self.name = QLineEdit()
        self.factor = QLineEdit("1")
        self.price = MoneyEdit()
        self.barcode = QLineEdit()
        form.addRow("اسم الوحدة", self.name)
        form.addRow("معامل التحويل للوحدة الأساسية", self.factor)
        form.addRow("سعر البيع", self.price)
        form.addRow("باركود", self.barcode)
        self.form_host.addLayout(form)

    def on_accept(self) -> None:
        try:
            factor = Quantity(self.factor.text().strip() or "0")
        except Exception as exc:
            warning(self, "الوحدة", str(exc))
            return
        self.unit_result = (
            self.name.text().strip(),
            UnitInput(
                name_ar=self.name.text().strip(),
                factor_to_base=factor,
                retail_price=self.price.money(),
                barcode=self.barcode.text().strip(),
                is_default_sale=False,
            ),
        )
        if not self.unit_result[0]:
            warning(self, "الوحدة", "اسم الوحدة مطلوب")
            return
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
        row = QHBoxLayout()
        self.code = QLineEdit()
        self.code.setPlaceholderText("الصق أو امسح الباركود ثم اضغط تحقق")
        check = primary_button("تحقق")
        check.clicked.connect(self._check)
        row.addWidget(self.code, 1)
        row.addWidget(check)
        self.form_host.addLayout(row)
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
        self.setMinimumSize(820, 420)
        self.resize(940, 480)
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
        self.setMinimumSize(820, 400)
        self.resize(940, 470)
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


class ProductsPage(BasePage):
    def __init__(self, container: AppContainer, parent: QWidget | None = None) -> None:
        super().__init__(container, parent)
        self._rows: list[ProductRow] = []
        self._detail: ProductDetail | None = None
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

        toolbar = QHBoxLayout()
        self.search = QLineEdit()
        self.search.setProperty("scanner_passthrough", True)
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
        self.root.addLayout(toolbar)

        splitter = QSplitter(Qt.Orientation.Horizontal)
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
            stretch=(0, 1),
        )
        self.table.itemSelectionChanged.connect(self._selection_changed)
        self.table.doubleClicked.connect(lambda _index: self._edit())
        splitter.addWidget(self.table)

        details = Card()
        details.body.addWidget(SectionTitle("تفاصيل الصنف"))
        self.name_label = QLabel("اختر صنفًا لعرض التفاصيل")
        self.name_label.setObjectName("StatValue")
        self.name_label.setWordWrap(True)
        self.meta_label = QLabel("")
        self.meta_label.setObjectName("Muted")
        self.meta_label.setWordWrap(True)
        details.body.addWidget(self.name_label)
        details.body.addWidget(self.meta_label)

        details.body.addWidget(QLabel("المواد الفعالة"))
        self.ingredients_table = QTableWidget()
        configure_table(self.ingredients_table, ["المادة الفعالة", "التركيز"], stretch=(0,))
        self.ingredients_table.setMaximumHeight(130)
        details.body.addWidget(self.ingredients_table)
        ingredient_buttons = QHBoxLayout()
        self.alternatives_button = ghost_button("بدائل داخل الكتالوج")
        self.alternatives_button.clicked.connect(self._show_alternatives)
        self.price_history_button = ghost_button("تاريخ الأسعار")
        self.price_history_button.clicked.connect(self._show_price_history)
        ingredient_buttons.addWidget(self.alternatives_button)
        ingredient_buttons.addWidget(self.price_history_button)
        ingredient_buttons.addStretch(1)
        details.body.addLayout(ingredient_buttons)

        details.body.addWidget(QLabel("الوحدات والأسعار"))
        self.units_table = QTableWidget()
        configure_table(
            self.units_table,
            ["الوحدة", "المعامل", "السعر", "باركود", "أساسية", "المصدر"],
        )
        details.body.addWidget(self.units_table)
        unit_buttons = QHBoxLayout()
        add_unit = ghost_button("إضافة وحدة")
        add_unit.clicked.connect(self._add_unit)
        change_price = ghost_button("تغيير السعر")
        change_price.clicked.connect(self._change_price)
        unit_buttons.addWidget(add_unit)
        unit_buttons.addWidget(change_price)
        unit_buttons.addStretch(1)
        details.body.addLayout(unit_buttons)

        details.body.addWidget(QLabel("الباركود"))
        self.barcodes_table = QTableWidget()
        configure_table(
            self.barcodes_table,
            ["الباركود", "الوحدة", "النوع", "رئيسي", "المصدر"],
        )
        details.body.addWidget(self.barcodes_table)
        barcode_buttons = QHBoxLayout()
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
        details.body.addLayout(barcode_buttons)
        details.body.addStretch(1)
        details.setMinimumWidth(420)
        splitter.addWidget(details)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)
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
            self.name_label.setText("لا توجد أصناف مطابقة")
            self.meta_label.setText("")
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
        self.meta_label.setText(
            f"الكود: {detail.internal_code or '—'} | التصنيف: {detail.category or '—'} | "
            f"الشركة: {detail.manufacturer or '—'}\n"
            f"الشكل: {detail.form or '—'} | التركيز: {detail.strength or '—'} | "
            f"الطريق: {detail.route or '—'} | العبوة: {detail.pack_size or '—'}\n"
            f"ATC: {detail.atc_code or '—'} | تسجيل: {detail.registration_no or '—'} | "
            f"التخزين: {detail.storage_conditions or '—'}\n"
            f"السعر: {unit_money_text(detail.retail_price)}{cost_text} | "
            f"الرصيد: {qty_text(detail.on_hand)}\n"
            f"المصدر: {'دليل الأدوية' if detail.catalog_source == 'catalog' else 'محلي'} | "
            f"الكود العالمي: {detail.catalog_global_code or '—'} | "
            f"تسلسل المزامنة: "
            f"{detail.catalog_sequence if detail.catalog_sequence is not None else '—'} | "
            f"حالة التداول: {trade_status_label(detail.trade_status)}"
        )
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
        dialog = UnitDialog(self.container, self)
        if not dialog.exec():
            return
        if dialog.unit_result is None:
            return
        _name, data = dialog.unit_result
        ok = attempt(self, lambda: self.container.catalog.add_unit(self.actor, detail.id, data))
        if ok:
            self.refresh()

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
