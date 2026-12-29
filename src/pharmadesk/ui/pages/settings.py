"""Application settings: pharmacy identity, scanner, expiry and receipts."""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QScrollArea,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from pharmadesk.application.permissions import ADMIN_SETTINGS
from pharmadesk.application.printing.paper import (
    PAPER_58MM,
    PAPER_80MM,
    PaperCalibrationError,
    parse_printable_width,
)
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.ui.pages.base import BasePage
from pharmadesk.ui.widgets import (
    Card,
    PageHeader,
    SectionTitle,
    attempt,
    ghost_button,
    primary_button,
)


def _spin(minimum: int, maximum: int, value: int, suffix: str = "") -> QSpinBox:
    spin = QSpinBox()
    spin.setRange(minimum, maximum)
    spin.setValue(value)
    if suffix:
        spin.setSuffix(f" {suffix}")
    return spin


class SettingsPage(BasePage):
    scanner_config_changed = Signal()

    def __init__(self, container: AppContainer, parent: QWidget | None = None) -> None:
        super().__init__(container, parent)
        self._loading = False
        header = PageHeader("الإعدادات", "بيانات الصيدلية وقارئ الباركود والصلاحية والإيصال")
        self.save_button = primary_button("حفظ الإعدادات")
        self.save_button.clicked.connect(self._save)
        self.license_button = ghost_button("الترخيص والتفعيل")
        self.license_button.clicked.connect(self._open_license)
        self.reload_button = ghost_button("إعادة التحميل")
        self.reload_button.clicked.connect(self.refresh)
        header.add_action(self.save_button)
        header.add_action(self.license_button)
        header.add_action(self.reload_button)
        self.root.addWidget(header)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setSpacing(12)
        layout.setContentsMargins(0, 0, 8, 0)

        pharmacy = Card()
        pharmacy.body.addWidget(SectionTitle("بيانات الصيدلية"))
        form = QFormLayout()
        self.name = QLineEdit()
        self.phone = QLineEdit()
        self.address = QLineEdit()
        self.license_no = QLineEdit()
        self.cr_no = QLineEdit()
        self.tax_id = QLineEdit()
        form.addRow("اسم الصيدلية", self.name)
        form.addRow("الهاتف", self.phone)
        form.addRow("العنوان", self.address)
        form.addRow("رقم الترخيص", self.license_no)
        form.addRow("السجل التجاري (اختياري)", self.cr_no)
        form.addRow("الرقم الضريبي", self.tax_id)
        pharmacy.body.addLayout(form)
        layout.addWidget(pharmacy)

        scanner = Card()
        scanner.body.addWidget(SectionTitle("قارئ الباركود (Wedge)"))
        scanner_form = QFormLayout()
        self.min_length = _spin(1, 64, 6)
        self.max_gap = _spin(10, 500, 60, "مللي ثانية")
        self.duplicate_window = _spin(0, 5000, 250, "مللي ثانية")
        self.terminator = QComboBox()
        self.terminator.addItem("Enter", "enter")
        self.terminator.addItem("Tab", "tab")
        self.terminator.addItem("Enter أو Tab", "both")
        self.prefix = QLineEdit()
        self.prefix.setPlaceholderText("بادئة تُزال من بداية الباركود (اختياري)")
        self.suffix = QLineEdit()
        self.suffix.setPlaceholderText("لاحقة تُزال من نهاية الباركود (اختياري)")
        scanner_form.addRow("أقل طول للباركود", self.min_length)
        scanner_form.addRow("أقصى فاصل بين الأحرف", self.max_gap)
        scanner_form.addRow("تجاهل المسح المكرر خلال", self.duplicate_window)
        scanner_form.addRow("نهاية المسح", self.terminator)
        scanner_form.addRow("البادئة", self.prefix)
        scanner_form.addRow("اللاحقة", self.suffix)
        scanner.body.addLayout(scanner_form)
        scanner_note = QLabel(
            "غيّر هذه القيم فقط إذا كان قارئ الباركود يضيف بادئة/لاحقة أو يرسل مسحًا مكررًا."
        )
        scanner_note.setObjectName("Muted")
        scanner_note.setWordWrap(True)
        scanner.body.addWidget(scanner_note)
        layout.addWidget(scanner)

        operations = Card()
        operations.body.addWidget(SectionTitle("التشغيل والصلاحية والإيصال"))
        ops_form = QFormLayout()
        self.expiry_days = _spin(1, 730, 90, "يوم")
        self.retention_days = _spin(0, 3650, 30, "يوم")
        self.retention_monthly = _spin(0, 120, 12, "شهر")
        self.tax_rate = _spin(0, 10000, 0, "نقطة أساس")
        self.tax_rate.setToolTip(
            "نسبة ضريبة القيمة المضافة بنقاط الأساس: 100 = 1% (مثال 1400 = 14%)"
        )
        self.show_tax = QCheckBox("إظهار سطر الضريبة في الإيصال")
        self.show_discount = QCheckBox("إظهار سطر الخصم في الإيصال")
        ext_row = QHBoxLayout()
        self.external_dir = QLineEdit()
        self.external_dir.setPlaceholderText("مسار مجلد خارجي أو فلاشة/قرص آخر (اختياري)")
        self.external_browse = ghost_button("استعراض")
        self.external_browse.clicked.connect(self._browse_external_dir)
        ext_row.addWidget(self.external_dir, 1)
        ext_row.addWidget(self.external_browse)
        self.footer = QLineEdit()
        self.width_80 = QLineEdit()
        self.width_80.setPlaceholderText("مثال: 72 — اتركه فارغًا قبل المعايرة")
        self.width_58 = QLineEdit()
        self.width_58.setPlaceholderText("مثال: 48 — اتركه فارغًا قبل المعايرة")
        ops_form.addRow("تنبيه الصلاحية قبل", self.expiry_days)
        ops_form.addRow("الاحتفاظ اليومي بالنسخ", self.retention_days)
        ops_form.addRow("الاحتفاظ الشهري بالنسخ", self.retention_monthly)
        ops_form.addRow("مجلد النسخ الخارجي (OD-26)", ext_row)
        ops_form.addRow("تذييل الإيصال", self.footer)
        ops_form.addRow("نسبة الضريبة العامة (0-10000 نقطة أساس)", self.tax_rate)
        ops_form.addRow("خيارات عرض الإيصال", self.show_tax)
        ops_form.addRow("", self.show_discount)
        ops_form.addRow("عرض الطباعة 80 مم", self.width_80)
        ops_form.addRow("عرض الطباعة 58 مم", self.width_58)
        operations.body.addLayout(ops_form)
        retention_note = QLabel(
            "السياسة: 30 نسخة يومية + 12 شهرية + نسخة خارجية. قيمة 0 تعطل الحذف لتلك الفئة."
        )
        retention_note.setObjectName("Muted")
        operations.body.addWidget(retention_note)
        calibration_note = QLabel(
            "عرض الطباعة هو العرض الفعلي القابل للطباعة بعد قياسه على الطابعة الحقيقية. "
            "اتركه فارغًا حتى تجري المعايرة؛ لا يُفترض أن العرض الاسمي هو العرض القابل للطباعة."
        )
        calibration_note.setObjectName("Muted")
        calibration_note.setWordWrap(True)
        operations.body.addWidget(calibration_note)
        layout.addWidget(operations)

        catalogue = Card()
        catalogue.body.addWidget(SectionTitle("تحديث دليل الأدوية والأسعار"))
        catalogue_form = QFormLayout()
        self.catalog_online_url = QLineEdit()
        self.catalog_online_url.setPlaceholderText(
            "https://m0-m14.github.io/Pharmadesk/ — الرابط الرسمي الافتراضي"
        )
        self.catalog_online_url.setLayoutDirection(Qt.LayoutDirection.LeftToRight)
        self.catalog_auto_check = QCheckBox(
            "فحص التحديثات تلقائيًا في الخلفية عند بدء التشغيل"
        )
        self.catalog_auto_apply = QCheckBox(
            "تطبيق التحديثات الموقّعة تلقائيًا دون مراجعة (غير موصى به افتراضيًا)"
        )
        catalogue_form.addRow("رابط تحديث دليل الأدوية", self.catalog_online_url)
        catalogue_form.addRow("الفحص التلقائي", self.catalog_auto_check)
        catalogue_form.addRow("التطبيق التلقائي", self.catalog_auto_apply)
        catalogue.body.addLayout(catalogue_form)
        catalogue_note = QLabel(
            "يبقى التطبيق محليًا ومجانيًا. الرابط الرسمي الافتراضي هو "
            "https://m0-m14.github.io/Pharmadesk/ وتركه فارغًا يعيد تعيينه إليه. "
            "يفحص البرنامج الحزم الموقّعة الجديدة في الخلفية عند بدء التشغيل "
            "ويعرض تنبيهًا للمدير للمعاينة. الفحص التلقائي مفعّل افتراضيًا، "
            "أما التطبيق التلقائي فمعطّل افتراضيًا؛ تفعيله قد يغيّر أسعار البيع "
            "في الدليل دون مراجعة يدوية."
        )
        catalogue_note.setObjectName("Muted")
        catalogue_note.setWordWrap(True)
        catalogue.body.addWidget(catalogue_note)
        catalogue_warning = QLabel(
            "تنبيه: لا تفعّل «التطبيق التلقائي» إلا إذا كنت تثق بمصدر الحزم الموقّعة "
            "وترغب في تحديث الأسعار والأصناف دون خطوة تأكيد."
        )
        catalogue_warning.setObjectName("WarningText")
        catalogue_warning.setWordWrap(True)
        catalogue.body.addWidget(catalogue_warning)
        layout.addWidget(catalogue)
        layout.addStretch(1)

        scroll.setWidget(content)
        self.root.addWidget(scroll, 1)

        can_admin = self.actor.can(ADMIN_SETTINGS)
        self.save_button.setVisible(can_admin)
        self.reload_button.setVisible(can_admin)
        if not can_admin:
            for widget in (
                self.name,
                self.phone,
                self.address,
                self.license_no,
                self.cr_no,
                self.tax_id,
                self.min_length,
                self.max_gap,
                self.duplicate_window,
                self.terminator,
                self.prefix,
                self.suffix,
                self.expiry_days,
                self.retention_days,
                self.retention_monthly,
                self.external_dir,
                self.external_browse,
                self.footer,
                self.width_80,
                self.width_58,
                self.tax_rate,
                self.show_tax,
                self.show_discount,
                self.catalog_online_url,
                self.catalog_auto_check,
                self.catalog_auto_apply,
            ):
                widget.setEnabled(False)
        self.refresh()

    def refresh(self) -> None:
        self._loading = True
        try:
            settings = self.container.settings
            self.name.setText(settings.get_str("pharmacy.name"))
            self.phone.setText(settings.get_str("pharmacy.phone"))
            self.address.setText(settings.get_str("pharmacy.address"))
            self.license_no.setText(settings.get_str("pharmacy.license_no"))
            self.cr_no.setText(settings.get_str("pharmacy.cr_no"))
            self.tax_id.setText(settings.get_str("pharmacy.tax_id"))
            self.min_length.setValue(settings.get_int("barcode.min_length", 6))
            self.max_gap.setValue(settings.get_int("barcode.max_gap_ms", 60))
            self.duplicate_window.setValue(settings.get_int("barcode.duplicate_window_ms", 250))
            terminator = settings.get_str("barcode.terminator", "enter")
            index = self.terminator.findData(terminator)
            self.terminator.setCurrentIndex(index if index >= 0 else 0)
            self.prefix.setText(settings.get_str("barcode.prefix"))
            self.suffix.setText(settings.get_str("barcode.suffix"))
            self.expiry_days.setValue(settings.get_int("expiry.warning_days", 90))
            self.retention_days.setValue(settings.get_int("backup.retention_days", 30))
            self.retention_monthly.setValue(settings.get_int("backup.retention_monthly", 12))
            self.external_dir.setText(settings.get_str("backup.external_dir"))
            self.footer.setText(settings.get_str("receipt.footer"))
            self.width_80.setText(settings.get_str("receipt.printable_width_80mm"))
            self.width_58.setText(settings.get_str("receipt.printable_width_58mm"))
            self.tax_rate.setValue(settings.get_int("tax.rate_bp", 0))
            self.show_tax.setChecked(settings.get_bool("receipt.show_tax", True))
            self.show_discount.setChecked(settings.get_bool("receipt.show_discount", True))
            self.catalog_online_url.setText(settings.get_str("catalog.online_url", ""))
            self.catalog_auto_check.setChecked(
                settings.get_bool("catalog.auto_check_enabled", True)
            )
            self.catalog_auto_apply.setChecked(
                settings.get_bool("catalog.auto_apply_enabled", False)
            )
        finally:
            self._loading = False

    def _save(self) -> None:
        if not self.actor.can(ADMIN_SETTINGS):
            return
        if not self.name.text().strip():
            from pharmadesk.ui.widgets import warning

            warning(self, "الإعدادات", "اسم الصيدلية مطلوب")
            return
        try:
            parse_printable_width(self.width_80.text(), PAPER_80MM.nominal_width_mm)
            parse_printable_width(self.width_58.text(), PAPER_58MM.nominal_width_mm)
        except PaperCalibrationError as exc:
            from pharmadesk.ui.widgets import warning

            warning(self, "عرض الطباعة", str(exc))
            return
        values: dict[str, object] = {
            "pharmacy.name": self.name.text().strip(),
            "pharmacy.phone": self.phone.text().strip(),
            "pharmacy.address": self.address.text().strip(),
            "pharmacy.license_no": self.license_no.text().strip(),
            "pharmacy.cr_no": self.cr_no.text().strip(),
            "pharmacy.tax_id": self.tax_id.text().strip(),
            "barcode.min_length": self.min_length.value(),
            "barcode.max_gap_ms": self.max_gap.value(),
            "barcode.duplicate_window_ms": self.duplicate_window.value(),
            "barcode.terminator": str(self.terminator.currentData()),
            "barcode.prefix": self.prefix.text(),
            "barcode.suffix": self.suffix.text(),
            "expiry.warning_days": self.expiry_days.value(),
            "backup.retention_days": self.retention_days.value(),
            "backup.retention_monthly": self.retention_monthly.value(),
            "backup.external_dir": self.external_dir.text().strip(),
            "receipt.footer": self.footer.text(),
            "receipt.printable_width_80mm": self.width_80.text().strip(),
            "receipt.printable_width_58mm": self.width_58.text().strip(),
            "tax.rate_bp": self.tax_rate.value(),
            "receipt.show_tax": self.show_tax.isChecked(),
            "receipt.show_discount": self.show_discount.isChecked(),
            "catalog.online_url": self.catalog_online_url.text().strip(),
            "catalog.auto_check_enabled": self.catalog_auto_check.isChecked(),
            "catalog.auto_apply_enabled": self.catalog_auto_apply.isChecked(),
        }
        ok = attempt(
            self, lambda: self.container.settings.update(self.container.require_actor(), values)
        )
        if ok:
            self.scanner_config_changed.emit()
            self.notify("تم حفظ الإعدادات.")

    def _browse_external_dir(self) -> None:
        chosen = QFileDialog.getExistingDirectory(
            self, "اختر مجلد النسخ الاحتياطي الخارجي", self.external_dir.text().strip()
        )
        if chosen:
            self.external_dir.setText(chosen)

    def _open_license(self) -> None:
        from pharmadesk.ui.license_dialog import LicenseDialog

        LicenseDialog(self.container.licensing, actor=self.actor, parent=self).exec()


__all__ = ["SettingsPage"]
