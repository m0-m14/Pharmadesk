"""Physical stocktake screen: sessions, blind counting, review and posting.

The page is a thin view over :class:`StocktakeService`.  It never computes a
variance, never decides who may see the expected quantity and never posts a
partial result.  While a blind session is still counting the service returns
``None`` for every expected/variance field, and the counting screen simply has
no columns to show them in.

The barcode reader is global.  When this page is active and a counting session
is open, :meth:`StocktakePage.handle_scan` consumes the code, highlights the
matching line and focuses the quantity box.  Scanning never records a quantity;
recording is always a separate, explicit action.
"""

from __future__ import annotations

from dataclasses import dataclass

from PySide6.QtCore import QDate, QSize, Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from pharmadesk.application.dto import (
    ProductDetail,
    QuickOpeningLineInput,
    StocktakeConflictRow,
    StocktakeLineRow,
    StocktakeScanTarget,
    StocktakeSessionDetail,
    StocktakeSessionRow,
)
from pharmadesk.application.errors import NotFoundError, ValidationError
from pharmadesk.application.permissions import (
    CATALOGUE_EDIT,
    CATALOGUE_READ,
    INVENTORY_ADJUST,
    INVENTORY_STOCKTAKE,
    INVENTORY_STOCKTAKE_CANCEL,
    INVENTORY_STOCKTAKE_POST,
)
from pharmadesk.application.stocktake_service import (
    SCOPE_ALL,
    SCOPE_CATEGORY,
    SCOPE_MANUFACTURER,
    STATUS_CANCELLED,
    STATUS_COUNTING,
    STATUS_POSTED,
    STATUS_REVIEW,
    StocktakeConflictError,
    StocktakeService,
)
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.domain.quantity import Quantity
from pharmadesk.domain.stocktake import reason_label
from pharmadesk.ui.formatting import money_text, qty_text
from pharmadesk.ui.pages.base import BasePage
from pharmadesk.ui.pages.inventory import OpeningBatchDialog, OpeningImportDialog
from pharmadesk.ui.responsive import fit_dialog, make_flow_bar, set_expanding
from pharmadesk.ui.theme import DANGER, SUCCESS, WARNING
from pharmadesk.ui.widgets import (
    Card,
    FormDialog,
    IsoDateEdit,
    PageHeader,
    QuantityEdit,
    StatCard,
    attempt,
    attempt_value,
    configure_table,
    confirm,
    danger_button,
    fill_table,
    fit_table_columns,
    ghost_button,
    info,
    primary_button,
    select_table_row,
    selected_id,
    show_exception,
    success_button,
    warning,
)

STATUS_AR = {
    STATUS_COUNTING: "جاري العد",
    STATUS_REVIEW: "المراجعة",
    STATUS_POSTED: "مرحّل",
    STATUS_CANCELLED: "ملغي",
}
STATUS_COLOR = {
    STATUS_COUNTING: WARNING,
    STATUS_REVIEW: "#1d4ed8",
    STATUS_POSTED: SUCCESS,
    STATUS_CANCELLED: DANGER,
}

LIST_HEADERS = [
    "رقم الجلسة",
    "تاريخ الإنشاء",
    "المستخدم",
    "النطاق",
    "الحالة",
    "البنود",
    "المعدود",
    "الفروق",
    "آخر تحديث",
]
COUNT_HEADERS = [
    "المنتج",
    "الباركود",
    "التشغيلة",
    "الصلاحية",
    "وحدة العد",
    "الحالة",
    "المعدود",
    "المستخدم",
]
REVIEW_HEADERS = [
    "المنتج",
    "التشغيلة",
    "المتوقع",
    "المعدود",
    "الفرق",
    "السبب",
    "الملاحظات",
    "المعدود بواسطة",
    "الوقت",
]
ATTEMPT_HEADERS = [
    "المنتج",
    "التشغيلة",
    "المحاولة",
    "الكمية",
    "الكمية السابقة",
    "المستخدم",
    "الوقت",
    "ملاحظات",
]
CONFLICT_HEADERS = [
    "المنتج",
    "التشغيلة",
    "رصيد اللقطة",
    "الرصيد الحالي",
    "المعدود",
    "الفرق",
    "آخر حركة",
]
QUICK_HEADERS = [
    "الصنف",
    "الباركود",
    "الوحدة",
    "الكمية",
    "تاريخ الصلاحية",
    "التشغيلة (تلقائي)",
    "إجراء",
]


def _short_time(value: str | None) -> str:
    if not value:
        return "—"
    return value[:16].replace("T", " ")


class CreateStocktakeDialog(FormDialog):
    """Scope picker for a new snapshot.  Blind counting is not optional."""

    def __init__(self, container: AppContainer, parent: QWidget | None = None) -> None:
        super().__init__("إنشاء جلسة جرد جديد", parent)
        self.container = container
        self.scope = QComboBox()
        self.scope.addItem("كل المخزون", SCOPE_ALL)
        self.scope.addItem("تصنيف معين", SCOPE_CATEGORY)
        self.scope.addItem("شركة مصنّعة معينة", SCOPE_MANUFACTURER)
        self.value = QComboBox()
        self.value_label = QLabel("القيمة")
        self.value.setVisible(False)
        self.value_label.setVisible(False)
        self.notes = QLineEdit()
        self.notes.setPlaceholderText("اختياري — تُسجَّل في سجل التدقيق")
        form = QFormLayout()
        form.addRow("نطاق الجرد", self.scope)
        form.addRow(self.value_label, self.value)
        form.addRow("ملاحظات", self.notes)
        self.form_host.addLayout(form)
        self.hint = QLabel(
            "سيتم تجميد الرصيد الحالي لكل تشغيلة داخل النطاق. "
            "العد أعمى: الموظف لا يرى الكمية المتوقعة ولا الفرق."
        )
        self.hint.setObjectName("Muted")
        self.hint.setWordWrap(True)
        self.form_host.addWidget(self.hint)
        self.scope.currentIndexChanged.connect(self._scope_changed)
        self._category_names: dict[int, str] = {}
        self._manufacturer_names: dict[int, str] = {}
        self._load_values()

    def _load_values(self) -> None:
        actor = self.container.require_actor()
        if not actor.can(CATALOGUE_READ):
            return
        self._category_names = dict(self.container.catalog.list_categories(actor))
        self._manufacturer_names = dict(self.container.catalog.list_manufacturers(actor))

    def _scope_changed(self) -> None:
        scope_type = str(self.scope.currentData())
        self.value.clear()
        if scope_type == SCOPE_ALL:
            self.value.setVisible(False)
            self.value_label.setVisible(False)
            return
        self.value.setVisible(True)
        self.value_label.setVisible(True)
        if scope_type == SCOPE_CATEGORY:
            self.value_label.setText("التصنيف")
            for value, name in sorted(self._category_names.items(), key=lambda item: item[1]):
                self.value.addItem(name, str(value))
        else:
            self.value_label.setText("المصنّع")
            for value, name in sorted(self._manufacturer_names.items(), key=lambda item: item[1]):
                self.value.addItem(name, str(value))

    def selection(self) -> tuple[str, str, str]:
        scope_type = str(self.scope.currentData())
        scope_value = "" if scope_type == SCOPE_ALL else str(self.value.currentData() or "")
        return scope_type, scope_value, self.notes.text().strip()

    def on_accept(self) -> None:
        scope_type, scope_value, _notes = self.selection()
        if scope_type != SCOPE_ALL and not scope_value:
            warning(self, "نطاق غير مكتمل", "اختر التصنيف أو المصنّع المطلوب قبل المتابعة.")
            return
        self.accept()


class ReasonDialog(FormDialog):
    """Assign one approved variance reason; «أخرى» demands a note."""

    def __init__(self, reasons: dict[str, str], parent: QWidget | None = None) -> None:
        super().__init__("سبب الفرق", parent)
        self.reason = QComboBox()
        for code, label in reasons.items():
            self.reason.addItem(label, code)
        self.note = QLineEdit()
        self.note.setPlaceholderText("ملاحظة توضيحية (إلزامية مع «أخرى»)")
        form = QFormLayout()
        form.addRow("السبب", self.reason)
        form.addRow("ملاحظة", self.note)
        self.form_host.addLayout(form)

    def on_accept(self) -> None:
        if str(self.reason.currentData()) == "other" and not self.note.text().strip():
            warning(self, "ملاحظة مطلوبة", "سبب «أخرى» يتطلب ملاحظة توضيحية قبل الحفظ.")
            return
        self.accept()


class RecountDialog(FormDialog):
    def __init__(self, line: StocktakeLineRow, parent: QWidget | None = None) -> None:
        super().__init__(f"إعادة عد — {line.product_name}", parent)
        self.quantity = QuantityEdit()
        if line.counted_qty is not None:
            self.quantity.set_quantity(line.counted_qty)
        self.notes = QLineEdit()
        self.notes.setPlaceholderText("سبب إعادة العد أو ملاحظة للمراجعة")
        form = QFormLayout()
        form.addRow("الكمية المعدودة", self.quantity)
        form.addRow("ملاحظات", self.notes)
        self.form_host.addLayout(form)


class QuickUnknownBarcodeDialog(QDialog):
    """Offer the two quick actions for a barcode missing from the catalogue."""

    def __init__(self, code: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.code = code
        self.choice: str | None = None
        self.setWindowTitle("باركود غير موجود")
        self.setModal(True)
        self.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(12)
        heading = QLabel("الباركود غير موجود في الكتالوج")
        heading.setObjectName("SectionTitle")
        heading.setWordWrap(True)
        layout.addWidget(heading)
        detail = QLabel(
            f"الباركود: {code}\nاختر ربطه بصنف موجود أو إضافة صنف جديد فورًا ثم متابعة الجرد السريع."  # noqa: RUF001
        )
        detail.setWordWrap(True)
        layout.addWidget(detail)
        buttons = make_flow_bar()
        self.link_button = primary_button("ربط بصنف موجود")
        self.link_button.clicked.connect(lambda: self._choose("link"))
        buttons.addWidget(self.link_button)
        self.create_button = success_button("إضافة صنف جديد فورًا")
        self.create_button.clicked.connect(lambda: self._choose("create"))
        buttons.addWidget(self.create_button)
        self.cancel_button = ghost_button("إلغاء")
        self.cancel_button.clicked.connect(self.reject)
        buttons.addWidget(self.cancel_button)
        buttons.addStretch(1)
        layout.addWidget(buttons)
        fit_dialog(self, preferred=QSize(580, 230))

    def _choose(self, choice: str) -> None:
        self.choice = choice
        self.accept()


@dataclass
class _QuickEntry:
    product_id: int
    product_name: str
    barcode: str
    unit_name: str
    quantity: Quantity
    expiry_date: str
    batch_preview: str
    qty_edit: QuantityEdit | None = None
    expiry_edit: IsoDateEdit | None = None


class StocktakePage(BasePage):
    def __init__(self, container: AppContainer, parent: QWidget | None = None) -> None:
        super().__init__(container, parent)
        self._detail: StocktakeSessionDetail | None = None
        self._session_id: int | None = None
        self._selected_batch_id: int | None = None
        self._scope_names: dict[int, str] = {}
        self._manufacturer_names: dict[int, str] = {}
        self._quick_entries: list[_QuickEntry] = []
        self.quick_mode_index = 0
        self.strict_mode_index = 1
        self._build()

    @property
    def service(self) -> StocktakeService:
        return self.container.stocktake

    # ------------------------------------------------------------------ build
    def _build(self) -> None:
        header = PageHeader(
            "الجرد الفعلي",
            "جرد سريع بالباركود لرصيد أول المدة، أو جرد صارم بلقطة مجمّدة وعد أعمى ومراجعة فروق",
        )
        self.opening_button = primary_button("إضافة رصيد أول المدة / تشغيلة جديدة")
        self.opening_button.clicked.connect(self._opening_batch)
        header.add_action(self.opening_button)
        self.opening_import_button = ghost_button("استيراد رصيد أول المدة")
        self.opening_import_button.clicked.connect(self._import_opening)
        header.add_action(self.opening_import_button)
        self.new_button = primary_button("جرد جديد")
        self.new_button.clicked.connect(self._create_session)
        header.add_action(self.new_button)
        self.open_button = ghost_button("فتح الجلسة")
        self.open_button.clicked.connect(self._open_selected)
        header.add_action(self.open_button)
        self.refresh_button = ghost_button("تحديث")
        self.refresh_button.clicked.connect(self.refresh)
        header.add_action(self.refresh_button)
        self.root.addWidget(header)

        self.modes = QTabWidget()
        self.quick_mode_index = self.modes.addTab(self._build_quick_view(), "جرد سريع")
        self.strict_mode_index = self.modes.addTab(self._build_strict_view(), "جرد صارم")
        self.modes.setCurrentIndex(self.strict_mode_index)
        self.modes.currentChanged.connect(self._mode_changed)
        self.root.addWidget(self.modes, 1)

    def _build_quick_view(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 8, 0, 0)
        layout.setSpacing(10)

        scan_card = Card()
        self.quick_hint = QLabel(
            "امسح باركود أي صنف من الكتالوج لإضافته فورًا بكمية 1 — "
            "والمسح المتكرر يزيد الكمية تلقائيًا. يمكنك تعديل الكمية وتاريخ الصلاحية مباشرة، "
            "ورقم التشغيلة يُولَّد تلقائيًا (OPEN-YYYYMMDD)."
        )
        self.quick_hint.setObjectName("Muted")
        self.quick_hint.setWordWrap(True)
        scan_card.body.addWidget(self.quick_hint)

        scan_row = make_flow_bar()
        scan_row.addWidget(QLabel("الباركود / البحث"))
        self.quick_input = QLineEdit()
        self.quick_input.setPlaceholderText("امسح الباركود أو اكتب الاسم/الكود ثم Enter")
        self.quick_input.setClearButtonEnabled(True)
        self.quick_input.setMinimumWidth(260)
        set_expanding(self.quick_input)
        self.quick_input.returnPressed.connect(self._quick_submit)
        scan_row.addWidget(self.quick_input, 1)
        self.quick_scan_button = primary_button("إضافة / بحث")
        self.quick_scan_button.clicked.connect(self._quick_submit)
        scan_row.addWidget(self.quick_scan_button)
        scan_card.body.addWidget(scan_row)
        layout.addWidget(scan_card)

        actions = make_flow_bar()
        self.quick_commit_button = success_button("اعتماد وحفظ الكميات")
        self.quick_commit_button.clicked.connect(self._commit_quick_opening)
        actions.addWidget(self.quick_commit_button)
        self.quick_clear_button = ghost_button("تفريغ القائمة")
        self.quick_clear_button.clicked.connect(self._clear_quick_entries)
        actions.addWidget(self.quick_clear_button)
        actions.addStretch(1)
        layout.addWidget(actions)

        self.quick_summary = QLabel("لم تُضف أصناف بعد — امسح باركودًا للبدء.")
        self.quick_summary.setObjectName("Muted")
        self.quick_summary.setWordWrap(True)
        layout.addWidget(self.quick_summary)

        self.quick_table = QTableWidget()
        configure_table(self.quick_table, QUICK_HEADERS, stretch=(0,))
        layout.addWidget(self.quick_table, 1)
        self.quick_empty_label = QLabel(
            "قائمة الجرد السريع فارغة. امسح باركودًا أو ابحث عن صنف لإضافته بكمية 1."
        )
        self.quick_empty_label.setObjectName("Muted")
        self.quick_empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.quick_empty_label.setWordWrap(True)
        layout.addWidget(self.quick_empty_label)
        return page

    def _build_strict_view(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 8, 0, 0)
        layout.setSpacing(8)
        hint = QLabel(
            "الطريقة الحالية كاملة: لقطة مخزون مجمّدة، عد أعمى، مراجعة فروق، "
            "ثم ترحيل واحد لا يقبل التجزئة."
        )
        hint.setObjectName("Muted")
        hint.setWordWrap(True)
        layout.addWidget(hint)
        self.views = QTabWidget()
        self.views.addTab(self._build_list_view(), "قائمة الجلسات")
        self.views.addTab(self._build_detail_view(), "مساحة العمل")
        layout.addWidget(self.views, 1)
        self.views.setCurrentIndex(0)
        return page

    def _build_list_view(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 8, 0, 0)
        layout.setSpacing(10)

        stats = QHBoxLayout()
        self.stat_total = StatCard("إجمالي الجلسات")
        self.stat_counting = StatCard("جاري العد")
        self.stat_review = StatCard("بانتظار المراجعة")
        self.stat_posted = StatCard("مرحّلة")
        for card in (self.stat_total, self.stat_counting, self.stat_review, self.stat_posted):
            stats.addWidget(card, 1)
        layout.addLayout(stats)

        filters = Card()
        filter_row = make_flow_bar()
        self.search = QLineEdit()
        self.search.setPlaceholderText("ابحث برقم الجلسة…")
        self.search.setMinimumWidth(220)
        set_expanding(self.search)
        self.search.setClearButtonEnabled(True)
        self.search.returnPressed.connect(self.refresh)
        filter_row.addWidget(self.search, 2)
        self.status_filter = QComboBox()
        self.status_filter.addItem("كل الحالات", None)
        for value, label in STATUS_AR.items():
            self.status_filter.addItem(label, value)
        self.status_filter.currentIndexChanged.connect(self.refresh)
        filter_row.addWidget(self.status_filter, 1)
        self.user_filter = QComboBox()
        self.user_filter.addItem("كل المستخدمين", None)
        self.user_filter.currentIndexChanged.connect(self.refresh)
        filter_row.addWidget(self.user_filter, 1)
        self.date_from_check = QCheckBox("من تاريخ")
        self.date_from = IsoDateEdit()
        self.date_from.setEnabled(False)
        self.date_from_check.toggled.connect(self.date_from.setEnabled)
        self.date_from_check.toggled.connect(self.refresh)
        self.date_from.dateChanged.connect(self._refresh_if_enabled)
        filter_row.addWidget(self.date_from_check)
        filter_row.addWidget(self.date_from)
        self.date_to_check = QCheckBox("إلى تاريخ")
        self.date_to = IsoDateEdit()
        self.date_to.setEnabled(False)
        self.date_to_check.toggled.connect(self.date_to.setEnabled)
        self.date_to_check.toggled.connect(self.refresh)
        self.date_to.dateChanged.connect(self._refresh_if_enabled)
        filter_row.addWidget(self.date_to_check)
        filter_row.addWidget(self.date_to)
        self.clear_filters = ghost_button("مسح الفلاتر")
        self.clear_filters.clicked.connect(self._clear_filters)
        filter_row.addWidget(self.clear_filters)
        filters.body.addWidget(filter_row)
        layout.addWidget(filters)

        self.table = QTableWidget()
        configure_table(self.table, LIST_HEADERS, stretch=(0, 2, 3))
        self.table.doubleClicked.connect(self._open_selected)
        layout.addWidget(self.table, 1)
        self.empty_label = QLabel("لا توجد جلسات جرد مطابقة.")
        self.empty_label.setObjectName("Muted")
        self.empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.empty_label)
        return page

    def _build_detail_view(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 8, 0, 0)
        layout.setSpacing(10)

        top = make_flow_bar()
        self.back_button = ghost_button("← قائمة الجلسات")
        self.back_button.clicked.connect(lambda: self.views.setCurrentIndex(0))
        top.addWidget(self.back_button)
        self.detail_title = QLabel("لم تُفتح جلسة")
        self.detail_title.setObjectName("SectionTitle")
        self.detail_title.setWordWrap(True)
        top.addWidget(self.detail_title)
        self.detail_status = QLabel("")
        self.detail_status.setStyleSheet("font-weight: 700;")
        self.detail_status.setWordWrap(True)
        top.addWidget(self.detail_status)
        top.addStretch(1)
        layout.addWidget(top)

        self.banner = QLabel("")
        self.banner.setWordWrap(True)
        self.banner.setVisible(False)
        layout.addWidget(self.banner)

        self.info_card = Card()
        info_row = make_flow_bar()
        self.info_user = QLabel("")
        self.info_snapshot = QLabel("")
        self.info_scope = QLabel("")
        self.info_lines = QLabel("")
        for label in (self.info_user, self.info_snapshot, self.info_scope, self.info_lines):
            label.setWordWrap(True)
            set_expanding(label)
            info_row.addWidget(label, 1)
        self.info_card.body.addWidget(info_row)
        layout.addWidget(self.info_card)

        self.tabs = QTabWidget()
        self.tabs.addTab(self._build_count_tab(), "العد")
        self.review_tab_index = self.tabs.addTab(self._build_review_tab(), "المراجعة")
        self.tabs.addTab(self._build_attempts_tab(), "سجل المحاولات")
        self.conflicts_tab_index = self.tabs.addTab(self._build_conflicts_tab(), "التعارضات")
        layout.addWidget(self.tabs, 1)
        return page

    def _build_count_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 8, 0, 0)
        layout.setSpacing(8)

        entry = Card()
        row = make_flow_bar()
        row.addWidget(QLabel("الباركود"))
        self.barcode_input = QLineEdit()
        self.barcode_input.setPlaceholderText("امسح الباركود أو اكتبه ثم Enter")
        self.barcode_input.setMinimumWidth(200)
        set_expanding(self.barcode_input)
        self.barcode_input.returnPressed.connect(self._submit_barcode)
        row.addWidget(self.barcode_input, 3)
        row.addWidget(QLabel("الكمية"))
        self.quantity_input = QuantityEdit()
        self.quantity_input.setMinimumWidth(60)
        self.quantity_input.setMaximumWidth(96)
        self.quantity_input.returnPressed.connect(self._count_selected)
        row.addWidget(self.quantity_input, 1)
        row.addWidget(QLabel("ملاحظات"))
        self.notes_input = QLineEdit()
        self.notes_input.setMinimumWidth(140)
        set_expanding(self.notes_input)
        row.addWidget(self.notes_input, 2)
        self.count_button = primary_button("تسجيل العد")
        self.count_button.clicked.connect(self._count_selected)
        row.addWidget(self.count_button)
        entry.body.addWidget(row)

        self.batch_picker = make_flow_bar()
        self.batch_prompt = QLabel("")
        self.batch_prompt.setWordWrap(True)
        set_expanding(self.batch_prompt)
        self.batch_picker.addWidget(self.batch_prompt, 1)
        self.batch_choice = QComboBox()
        self.batch_choice.setMinimumWidth(160)
        set_expanding(self.batch_choice)
        self.batch_picker.addWidget(self.batch_choice, 1)
        self.batch_confirm = primary_button("تحديد التشغيلة")
        self.batch_confirm.clicked.connect(self._confirm_batch_choice)
        self.batch_picker.addWidget(self.batch_confirm)
        self.batch_picker.setVisible(False)
        entry.body.addWidget(self.batch_picker)
        layout.addWidget(entry)

        self.progress_label = QLabel("")
        self.progress_label.setObjectName("Muted")
        self.progress_label.setWordWrap(True)
        layout.addWidget(self.progress_label)

        self.count_table = QTableWidget()
        configure_table(self.count_table, COUNT_HEADERS, stretch=(0, 7))
        self.count_table.itemSelectionChanged.connect(self._count_selection_changed)
        layout.addWidget(self.count_table, 1)
        return page

    def _build_review_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 8, 0, 0)
        layout.setSpacing(8)

        summary = QHBoxLayout()
        self.rev_counted = StatCard("معدود")
        self.rev_uncounted = StatCard("غير معدود")
        self.rev_gains = StatCard("زيادات")
        self.rev_losses = StatCard("عجوزات")
        self.rev_matches = StatCard("مطابق")
        for card in (
            self.rev_counted,
            self.rev_uncounted,
            self.rev_gains,
            self.rev_losses,
            self.rev_matches,
        ):
            summary.addWidget(card, 1)
        layout.addLayout(summary)

        actions = make_flow_bar()
        self.start_review_button = primary_button("بدء المراجعة")
        self.start_review_button.clicked.connect(self._start_review)
        actions.addWidget(self.start_review_button)
        self.reason_button = ghost_button("تعيين سبب الفرق")
        self.reason_button.clicked.connect(self._set_reason)
        actions.addWidget(self.reason_button)
        self.recount_button = ghost_button("إعادة عد البند")
        self.recount_button.clicked.connect(self._recount_selected)
        actions.addWidget(self.recount_button)
        self.post_button = success_button("ترحيل الجرد")
        self.post_button.clicked.connect(self._post)
        actions.addWidget(self.post_button)
        self.export_button = ghost_button("تصدير CSV")
        self.export_button.clicked.connect(self._export_csv)
        actions.addWidget(self.export_button)
        self.cancel_button = danger_button("إلغاء الجلسة")
        self.cancel_button.clicked.connect(self._cancel)
        actions.addWidget(self.cancel_button)
        actions.addStretch(1)
        layout.addWidget(actions)

        self.review_table = QTableWidget()
        configure_table(self.review_table, REVIEW_HEADERS, stretch=(0, 6))
        layout.addWidget(self.review_table, 1)
        return page

    def _build_attempts_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 8, 0, 0)
        self.attempts_table = QTableWidget()
        configure_table(self.attempts_table, ATTEMPT_HEADERS, stretch=(0, 7))
        layout.addWidget(self.attempts_table, 1)
        return page

    def _build_conflicts_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 8, 0, 0)
        layout.setSpacing(8)
        self.conflict_message = QLabel(
            "لا تُرحّل الجلسة إذا تغيّر رصيد أي تشغيلة بعد اللقطة. "
            "راجع الفروق ثم أعد العد أو ألغِ الجلسة وابدأ جردًا جديدًا."
        )
        self.conflict_message.setWordWrap(True)
        layout.addWidget(self.conflict_message)
        self.conflicts_table = QTableWidget()
        configure_table(self.conflicts_table, CONFLICT_HEADERS, stretch=(0, 6))
        layout.addWidget(self.conflicts_table, 1)
        return page

    # ------------------------------------------------------------------ data
    def refresh(self) -> None:
        self._load_scope_names()
        can_open_stock = self.actor.can(INVENTORY_ADJUST)
        self.opening_button.setVisible(can_open_stock)
        self.opening_button.setEnabled(can_open_stock)
        self.opening_import_button.setVisible(can_open_stock)
        self.opening_import_button.setEnabled(can_open_stock)
        self._update_action_visibility()
        self._update_quick_permissions()
        self._load_sessions()
        self.tabs.setTabVisible(self.review_tab_index, self.actor.can(INVENTORY_STOCKTAKE_POST))
        if self._session_id is not None:
            self._load_detail(self._session_id)

    def _mode_changed(self, index: int) -> None:
        self._update_action_visibility()
        if index == self.quick_mode_index:
            self._focus_quick_input()
            self.notify(
                "وضع الجرد السريع: امسح الباركود لإضافة الأصناف وتوليد التشغيلات تلقائيًا."
            )
        else:
            self.notify("وضع الجرد الصارم: اللقطة المجمّدة والعد الأعمى ومراجعة الفروق كما هي.")

    def _update_action_visibility(self) -> None:
        actor = self.actor
        strict = self.modes.currentIndex() == self.strict_mode_index
        can_stock = actor.can(INVENTORY_STOCKTAKE)
        self.new_button.setVisible(strict and can_stock)
        self.new_button.setEnabled(strict and can_stock)
        self.open_button.setVisible(strict)
        self.refresh_button.setVisible(True)

    def _update_quick_permissions(self) -> None:
        can_adjust = self.actor.can(INVENTORY_ADJUST)
        self.quick_input.setEnabled(can_adjust)
        self.quick_scan_button.setEnabled(can_adjust)
        self.quick_commit_button.setVisible(can_adjust)
        if not can_adjust:
            self.quick_hint.setText(
                "الجرد السريع يتطلب صلاحية تسوية المخزون. "
                "استخدم «جرد صارم» إذا كانت لديك صلاحية الجرد الفعلي."
            )
        self._update_quick_summary()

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

    # ------------------------------------------------------------- quick mode
    def _quick_permission_warning(self) -> None:
        warning(
            self,
            "صلاحية غير كافية",
            "الجرد السريع يتطلب صلاحية تسوية المخزون.",
        )

    def _focus_quick_input(self) -> None:
        if self.modes.currentIndex() == self.quick_mode_index and self.quick_input.isEnabled():
            self.quick_input.setFocus()

    @staticmethod
    def _quick_expiry_default() -> str:
        return QDate.currentDate().addYears(2).toString("yyyy-MM-dd")

    @staticmethod
    def _quick_batch_preview() -> str:
        return f"OPEN-{QDate.currentDate().toString('yyyyMMdd')}"

    @staticmethod
    def _detail_barcode(detail: ProductDetail) -> str:
        for barcode_row in detail.barcodes:
            if barcode_row.is_primary:
                return barcode_row.barcode
        return detail.barcodes[0].barcode if detail.barcodes else ""

    @staticmethod
    def _looks_like_barcode(text: str) -> bool:
        cleaned = text.strip()
        return (
            cleaned.startswith("(")
            or cleaned.startswith("]C1")
            or (cleaned.isdigit() and len(cleaned) >= 4)
            or (cleaned.startswith("01") and cleaned.isdigit() and len(cleaned) >= 16)
        )

    def _quick_submit(self) -> None:
        text = self.quick_input.text().strip()
        if not text:
            return
        self.quick_input.clear()
        self._quick_accept_input(text)
        self._focus_quick_input()

    def _quick_accept_input(self, text: str) -> None:
        code = text.strip()
        if not code:
            return
        if not self.actor.can(INVENTORY_ADJUST):
            self._quick_permission_warning()
            return
        if self._looks_like_barcode(code):
            self._quick_scan_barcode(code)
            return
        ok, results = attempt_value(
            self,
            lambda: self.container.catalog.quick_search(
                actor=self.actor, text=code, limit=1
            ),
        )
        if ok and results:
            suggestion = results[0]
            self._quick_add_product(
                suggestion.product_id, barcode=suggestion.barcode or code
            )
            return
        try:
            match = self.container.catalog.find_by_barcode(code, actor=self.actor)
        except NotFoundError:
            self._quick_unknown_barcode(code)
            return
        except ValidationError:
            warning(self, "لم يتم العثور على صنف", f"لا يوجد صنف مطابق لـ «{code}».")
            return
        except Exception as exc:
            show_exception(self, exc)
            return
        self._quick_add_product(match.product_id, barcode=match.barcode or code)

    def _quick_scan_barcode(self, code: str) -> None:
        try:
            match = self.container.catalog.find_by_barcode(code, actor=self.actor)
        except NotFoundError:
            self._quick_unknown_barcode(code)
            return
        except ValidationError as exc:
            ok, results = attempt_value(
                self,
                lambda: self.container.catalog.quick_search(
                    actor=self.actor, text=code, limit=1
                ),
            )
            if ok and results:
                self._quick_add_product(
                    results[0].product_id, barcode=results[0].barcode or code
                )
                return
            warning(self, "باركود غير صالح", str(exc))
            return
        except Exception as exc:
            show_exception(self, exc)
            return
        self._quick_add_product(match.product_id, barcode=match.barcode or code)

    def _quick_add_product(self, product_id: int, *, barcode: str = "") -> bool:
        if not self.actor.can(INVENTORY_ADJUST):
            self._quick_permission_warning()
            return False
        ok, detail = attempt_value(
            self,
            lambda: self.container.catalog.get_product(product_id, actor=self.actor),
        )
        if not ok or detail is None:
            return False
        self._sync_quick_entries()
        for entry in self._quick_entries:
            if entry.product_id != product_id:
                continue
            entry.quantity = entry.quantity + Quantity("1")
            if entry.qty_edit is not None:
                entry.qty_edit.blockSignals(True)
                entry.qty_edit.set_quantity(entry.quantity)
                entry.qty_edit.blockSignals(False)
            if barcode:
                entry.barcode = barcode
                row = self._quick_entries.index(entry)
                barcode_item = self.quick_table.item(row, 1)
                if barcode_item is not None:
                    barcode_item.setText(barcode)
                    barcode_item.setToolTip(barcode)
            self._update_quick_summary()
            self.notify(
                f"تمت زيادة كمية {detail.name_ar} إلى {qty_text(entry.quantity)}."
            )
            return True
        entry = _QuickEntry(
            product_id=detail.id,
            product_name=detail.name_ar,
            barcode=barcode or self._detail_barcode(detail),
            unit_name=detail.base_unit_name,
            quantity=Quantity("1"),
            expiry_date=self._quick_expiry_default(),
            batch_preview=self._quick_batch_preview(),
        )
        self._quick_entries.append(entry)
        self._render_quick_table()
        self.notify(f"تمت إضافة {detail.name_ar} بكمية 1.")
        return True

    def _sync_quick_entries(self, *, strict: bool = False) -> None:
        for entry in self._quick_entries:
            if entry.qty_edit is not None:
                try:
                    entry.quantity = entry.qty_edit.quantity()
                except Exception as exc:
                    if strict:
                        raise ValueError(
                            f"كمية غير صالحة للصنف «{entry.product_name}»"
                        ) from exc
            if entry.expiry_edit is not None:
                entry.expiry_date = entry.expiry_edit.iso()

    def _render_quick_table(self) -> None:
        table = self.quick_table
        table.setRowCount(0)
        for row, entry in enumerate(self._quick_entries):
            table.insertRow(row)
            values: dict[int, str] = {
                0: entry.product_name,
                1: entry.barcode or "—",
                2: entry.unit_name or "—",
                5: entry.batch_preview,
            }
            for column, text in values.items():
                item = QTableWidgetItem(text)
                item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                item.setToolTip(text)
                table.setItem(row, column, item)
            qty_edit = QuantityEdit()
            qty_edit.set_quantity(entry.quantity)
            qty_edit.setMinimumWidth(64)
            qty_edit.setMaximumWidth(96)
            qty_edit.textChanged.connect(self._update_quick_summary)
            table.setCellWidget(row, 3, qty_edit)
            expiry_edit = IsoDateEdit()
            expiry_edit.setMinimumWidth(112)
            expiry_edit.set_iso(entry.expiry_date)
            expiry_edit.dateChanged.connect(self._update_quick_summary)
            table.setCellWidget(row, 4, expiry_edit)
            remove_button = danger_button("حذف")
            remove_button.setMinimumWidth(64)
            remove_button.clicked.connect(
                lambda _checked=False, item=entry: self._remove_quick_entry(item)
            )
            table.setCellWidget(row, 6, remove_button)
            entry.qty_edit = qty_edit
            entry.expiry_edit = expiry_edit
        fit_table_columns(table, recompute=True)
        self._update_quick_summary()

    def _update_quick_summary(self) -> None:
        entries = self._quick_entries
        if not entries:
            self.quick_summary.setText("لم تُضف أصناف بعد — امسح باركودًا للبدء.")
        else:
            total = Quantity.zero()
            readable = 0
            for entry in entries:
                try:
                    qty = (
                        entry.qty_edit.quantity()
                        if entry.qty_edit is not None
                        else entry.quantity
                    )
                except Exception:
                    continue
                total = total + qty
                readable += 1
            extra = ""
            if readable != len(entries):
                extra = f" — راجع الكميات ({readable}/{len(entries)} مقروءة)"
            self.quick_summary.setText(
                f"{len(entries)} صنف — إجمالي الكمية {qty_text(total)}{extra} — "
                "التشغيلات تلقائية (OPEN-YYYYMMDD)."
            )
        can_adjust = self.actor.can(INVENTORY_ADJUST)
        has_entries = bool(entries)
        self.quick_commit_button.setEnabled(can_adjust and has_entries)
        self.quick_clear_button.setEnabled(can_adjust and has_entries)
        self.quick_empty_label.setVisible(not has_entries)

    def _remove_quick_entry(self, entry: _QuickEntry) -> None:
        if entry not in self._quick_entries:
            return
        self._sync_quick_entries()
        self._quick_entries.remove(entry)
        self._render_quick_table()
        self.notify(f"تم حذف {entry.product_name} من قائمة الجرد السريع.")

    def _clear_quick_entries(self) -> None:
        if not self._quick_entries:
            return
        self._quick_entries.clear()
        self._render_quick_table()
        self._focus_quick_input()
        self.notify("تم تفريغ قائمة الجرد السريع.")

    def _quick_unknown_barcode(self, code: str) -> None:
        dialog = QuickUnknownBarcodeDialog(code, self)
        if dialog.exec() != QDialog.DialogCode.Accepted or dialog.choice is None:
            self._focus_quick_input()
            return
        if dialog.choice == "link":
            self._quick_link_barcode(code)
        elif dialog.choice == "create":
            self._quick_create_product(code)
        self._focus_quick_input()

    def _quick_link_barcode(self, code: str) -> None:
        if not self.actor.can(CATALOGUE_EDIT):
            warning(
                self,
                "صلاحية غير كافية",
                "ربط الباركود بصنف موجود يتطلب صلاحية تعديل الكتالوج.",
            )
            return
        from pharmadesk.ui.pages.pos import ProductPickerDialog

        picker = ProductPickerDialog(
            self.container, parent=self, title="ربط الباركود بصنف موجود"
        )
        if (
            picker.exec() != QDialog.DialogCode.Accepted
            or picker.selected_product_id is None
        ):
            return
        product_id = picker.selected_product_id
        ok, detail = attempt_value(
            self,
            lambda: self.container.catalog.get_product(product_id, actor=self.actor),
        )
        if not ok or detail is None:
            return
        unit_id = picker.selected_unit_id
        if unit_id is None or not any(unit.id == unit_id for unit in detail.units):
            if not detail.units:
                warning(self, "ربط الباركود", "الصنف المختار لا يحتوي على وحدات.")
                return
            default_unit = next(
                (unit for unit in detail.units if unit.is_default_sale), detail.units[0]
            )
            unit_id = default_unit.id
        if not attempt(
            self,
            lambda: self.container.catalog.add_barcode(
                self.actor, product_id=product_id, unit_id=unit_id, code=code
            ),
        ):
            return
        if self._quick_add_product(product_id, barcode=code):
            self.notify(f"تم ربط الباركود {code} وإضافته إلى الجرد السريع.")

    def _quick_create_product(self, code: str) -> None:
        if not self.actor.can(CATALOGUE_EDIT):
            warning(
                self,
                "صلاحية غير كافية",
                "إضافة صنف جديد تتطلب صلاحية تعديل الكتالوج.",
            )
            return
        from pharmadesk.ui.pages.products import ProductDialog

        dialog = ProductDialog(self.container, self, initial_barcode=code)
        if dialog.exec() != QDialog.DialogCode.Accepted or dialog.product_id is None:
            return
        self._quick_add_product(dialog.product_id, barcode=code)

    def _commit_quick_opening(self) -> None:
        if not self.actor.can(INVENTORY_ADJUST):
            self._quick_permission_warning()
            return
        if not self._quick_entries:
            warning(self, "قائمة الجرد السريع فارغة", "امسح باركود صنف واحد على الأقل أولًا.")
            return
        try:
            self._sync_quick_entries(strict=True)
        except Exception as exc:
            warning(self, "كمية غير صالحة", str(exc))
            return
        for entry in self._quick_entries:
            if entry.quantity <= Quantity.zero():
                warning(
                    self,
                    "كمية غير صالحة",
                    f"كمية الصنف «{entry.product_name}» يجب أن تكون أكبر من صفر.",
                )
                return
        lines = [
            QuickOpeningLineInput(
                product_id=entry.product_id,
                quantity=entry.quantity,
                expiry_date=entry.expiry_date,
            )
            for entry in self._quick_entries
        ]
        ok, results = attempt_value(
            self,
            lambda: self.container.inventory.commit_quick_opening(
                self.actor, lines=lines, note="جرد سريع بالباركود"
            ),
        )
        if not ok or results is None:
            return
        count = len(results)
        total = Quantity.sum(result.quantity for result in results)
        preview = "، ".join(f"{result.product_name}: {result.batch_no}" for result in results[:3])
        if count > 3:
            preview += f" … (+{count - 3})"
        self._quick_entries.clear()
        self._render_quick_table()
        self.refresh()
        self._focus_quick_input()
        self.notify(
            f"تم اعتماد {count} صنفًا ({qty_text(total)}) كرصيد أول المدة / تعديل جرد — "
            f"التشغيلات: {preview}"
        )

    def focus_on(self, payload: object) -> None:
        if isinstance(payload, int):
            self.open_session(payload)
        elif isinstance(payload, dict) and "session_id" in payload:
            self.open_session(int(payload["session_id"]))

    def _load_scope_names(self) -> None:
        if not self.actor.can(CATALOGUE_READ):
            return
        ok, categories = attempt_value(
            self, lambda: self.container.catalog.list_categories(self.actor)
        )
        if ok and categories:
            self._scope_names = dict(categories)
        ok, manufacturers = attempt_value(
            self, lambda: self.container.catalog.list_manufacturers(self.actor)
        )
        if ok and manufacturers:
            self._manufacturer_names = dict(manufacturers)

    def _load_sessions(self) -> None:
        status = self.status_filter.currentData()
        started_by = self.user_filter.currentData()
        date_from = self.date_from.iso() if self.date_from_check.isChecked() else ""
        date_to = self.date_to.iso() if self.date_to_check.isChecked() else ""
        ok, rows = attempt_value(
            self,
            lambda: self.service.list_sessions(
                self.actor,
                status=str(status) if status else None,
                text=self.search.text().strip(),
                date_from=date_from,
                date_to=date_to,
                started_by=int(started_by) if started_by else None,
                limit=500,
            ),
        )
        if not ok or rows is None:
            return
        self._sessions = list(rows)
        self._fill_sessions(self._sessions)
        self._update_stats(self._sessions)

    def _fill_sessions(self, rows: list[StocktakeSessionRow]) -> None:
        self._fill_user_filter(rows)
        table_rows: list[list[object]] = []
        for row in rows:
            visible = (
                (not row.is_blind)
                or row.status in {STATUS_POSTED, STATUS_CANCELLED}
                or (row.status == STATUS_REVIEW and self.actor.can(INVENTORY_STOCKTAKE_POST))
            )
            table_rows.append(
                [
                    row.doc_no,
                    _short_time(row.created_at),
                    row.started_by_name,
                    self._scope_text(row.scope_type, row.scope_value),
                    STATUS_AR.get(row.status, row.status),
                    row.line_count,
                    row.counted_count,
                    row.variance_count if visible else "—",
                    _short_time(row.last_activity_at),
                ]
            )
        fill_table(self.table, table_rows, row_ids=[row.id for row in rows])
        self.empty_label.setVisible(not rows)
        self._color_status_column(rows)

    def _color_status_column(self, rows: list[StocktakeSessionRow]) -> None:
        for index, row in enumerate(rows):
            item = self.table.item(index, 4)
            if item is not None:
                item.setForeground(QColor(STATUS_COLOR.get(row.status, "#000000")))

    def _update_stats(self, rows: list[StocktakeSessionRow]) -> None:
        self.stat_total.set_value(str(len(rows)))
        self.stat_counting.set_value(
            str(sum(1 for row in rows if row.status == STATUS_COUNTING)), WARNING
        )
        self.stat_review.set_value(
            str(sum(1 for row in rows if row.status == STATUS_REVIEW)), "#1d4ed8"
        )
        self.stat_posted.set_value(
            str(sum(1 for row in rows if row.status == STATUS_POSTED)), SUCCESS
        )

    def _fill_user_filter(self, rows: list[StocktakeSessionRow]) -> None:
        known = {self.user_filter.itemData(index) for index in range(self.user_filter.count())}
        for row in rows:
            key = row.started_by_id
            if key and key not in known:
                self.user_filter.blockSignals(True)
                self.user_filter.addItem(row.started_by_name or f"مستخدم #{key}", key)
                self.user_filter.blockSignals(False)
                known.add(key)

    def _refresh_if_enabled(self) -> None:
        if self.date_from_check.isChecked() or self.date_to_check.isChecked():
            self.refresh()

    def _clear_filters(self) -> None:
        self.search.clear()
        self.status_filter.setCurrentIndex(0)
        self.user_filter.setCurrentIndex(0)
        self.date_from_check.setChecked(False)
        self.date_to_check.setChecked(False)
        self.refresh()

    def _scope_text(self, scope_type: str, scope_value: str) -> str:
        if scope_type == SCOPE_ALL:
            return "كل المخزون"
        try:
            key = int(scope_value)
        except ValueError:
            return scope_value
        if scope_type == SCOPE_CATEGORY:
            return f"تصنيف: {self._scope_names.get(key, scope_value)}"
        if scope_type == SCOPE_MANUFACTURER:
            return f"مصنّع: {self._manufacturer_names.get(key, scope_value)}"
        return scope_value

    # ------------------------------------------------------------------ open
    def _open_selected(self) -> None:
        session_id = selected_id(self.table)
        if session_id is None:
            warning(self, "لم تُحدد جلسة", "اختر جلسة من القائمة أولًا.")
            return
        self.open_session(session_id)

    def open_session(self, session_id: int) -> None:
        self._session_id = session_id
        self._selected_batch_id = None
        self.batch_picker.setVisible(False)
        self.modes.setCurrentIndex(self.strict_mode_index)
        self.views.setCurrentIndex(1)
        self._load_detail(session_id)

    def _load_detail(self, session_id: int) -> None:
        ok, detail = attempt_value(self, lambda: self.service.get_session(self.actor, session_id))
        if not ok or detail is None:
            return
        self._detail = detail
        self._paint_detail(detail)

    def _paint_detail(self, detail: StocktakeSessionDetail) -> None:
        session = detail.session
        self.detail_title.setText(
            f"{session.doc_no} — {self._scope_text(session.scope_type, session.scope_value)}"
        )
        self.detail_status.setText(STATUS_AR.get(session.status, session.status))
        self.detail_status.setStyleSheet(
            f"font-weight: 700; color: {STATUS_COLOR.get(session.status, '#000000')};"
        )
        self.info_user.setText(f"أنشأها: {session.started_by_name or '—'}")
        self.info_snapshot.setText(f"لقطة: {_short_time(session.snapshot_at)}")
        self.info_scope.setText(
            f"النطاق: {self._scope_text(session.scope_type, session.scope_value)}"
        )
        self.info_lines.setText(
            f"البنود: {session.line_count} — معدود: {session.counted_count}"
            + (" — عد أعمى" if session.is_blind else "")
        )
        self._paint_banner(session)
        self._paint_count_tab(detail)
        if self.actor.can(INVENTORY_STOCKTAKE_POST):
            self._paint_review_tab(detail)
        self._paint_attempts(detail)
        self._paint_conflicts(detail)
        self._paint_permissions(detail)

    def _paint_banner(self, session: StocktakeSessionRow) -> None:
        if session.status == STATUS_POSTED:
            self.banner.setText(
                f"تم ترحيل هذه الجلسة في {_short_time(session.posted_at)}. "
                "السجل للعرض فقط ولا يقبل أي تعديل."
            )
            self.banner.setStyleSheet(f"color: {SUCCESS}; font-weight: 600;")
            self.banner.setVisible(True)
        elif session.status == STATUS_CANCELLED:
            self.banner.setText(
                f"أُلغيت هذه الجلسة في {_short_time(session.cancelled_at)} ولم يتغيّر المخزون. "
                "السجل محفوظ للرجوع إليه."
            )
            self.banner.setStyleSheet(f"color: {DANGER}; font-weight: 600;")
            self.banner.setVisible(True)
        elif session.is_blind and session.status == STATUS_COUNTING:
            self.banner.setText(
                "عد أعمى: الكمية المتوقعة والفرق مخفيان في الخدمة نفسها، وليس في الواجهة فقط. "
                "البيع مستمر أثناء الجرد."
            )
            self.banner.setStyleSheet(f"color: {WARNING}; font-weight: 600;")
            self.banner.setVisible(True)
        else:
            self.banner.setVisible(False)

    def _paint_permissions(self, detail: StocktakeSessionDetail) -> None:
        session = detail.session
        counting = session.status == STATUS_COUNTING
        can_count = self.actor.can(INVENTORY_STOCKTAKE) and counting
        for widget in (
            self.barcode_input,
            self.quantity_input,
            self.notes_input,
            self.count_button,
            self.batch_choice,
            self.batch_confirm,
        ):
            widget.setEnabled(can_count)
        if not can_count:
            self.batch_picker.setVisible(False)

        can_review = self.actor.can(INVENTORY_STOCKTAKE_POST)
        in_review = session.status == STATUS_REVIEW
        self.start_review_button.setVisible(can_review and counting)
        self.start_review_button.setEnabled(can_review and counting)
        self.post_button.setVisible(can_review and in_review)
        self.post_button.setEnabled(can_review and in_review)
        self.reason_button.setEnabled(can_review and in_review)
        self.recount_button.setEnabled(can_review and (counting or in_review))
        self.export_button.setEnabled(detail.expected_visible)
        self.cancel_button.setVisible(
            self.actor.can(INVENTORY_STOCKTAKE_CANCEL)
            and session.status in {STATUS_COUNTING, STATUS_REVIEW}
        )

    def _paint_count_tab(self, detail: StocktakeSessionDetail) -> None:
        rows: list[list[object]] = []
        for line in detail.lines:
            rows.append(
                [
                    line.product_name,
                    line.barcode,
                    line.batch_no,
                    line.expiry_date or "—",
                    line.base_unit_name,
                    "معدود" if line.counted_qty is not None else "غير معدود",
                    qty_text(line.counted_qty) if line.counted_qty is not None else "—",
                    line.counted_by_name or "—",
                ]
            )
        selected = self._selected_batch_id
        fill_table(self.count_table, rows, row_ids=[line.batch_id for line in detail.lines])
        counted = sum(1 for line in detail.lines if line.counted_qty is not None)
        self.progress_label.setText(
            f"تم عد {counted} من {len(detail.lines)} بندًا. "
            "اختر بندًا أو امسح باركوده، ثم أدخل الكمية واضغط Enter."
        )
        if selected is not None:
            self._select_batch_row(selected)

    def _paint_review_tab(self, detail: StocktakeSessionDetail) -> None:
        rows: list[list[object]] = []
        counted = uncounted = gains = losses = matches = 0
        for line in detail.lines:
            if line.counted_qty is None:
                uncounted += 1
                state = "لم يُعد"
                delta_text = "—"
            else:
                counted += 1
                delta = line.variance_qty or Quantity.zero()
                if delta.is_zero():
                    matches += 1
                    state = "مطابق"
                elif delta > Quantity.zero():
                    gains += 1
                    state = "زيادة"
                else:
                    losses += 1
                    state = "عجز"
                delta_text = qty_text(line.variance_qty) if line.variance_qty is not None else "—"
            row: list[object] = [
                line.product_name,
                line.batch_no,
                qty_text(line.expected_qty) if line.expected_qty is not None else "—",
                qty_text(line.counted_qty) if line.counted_qty is not None else "—",
                delta_text,
                reason_label(line.reason_code)
                if line.reason_code
                else ("—" if state == "مطابق" else ""),
                line.notes,
                line.counted_by_name or "—",
                _short_time(line.counted_at),
            ]
            if detail.cost_visible:
                row.append(
                    money_text(line.variance_value) if line.variance_value is not None else "—"
                )
            rows.append(row)
        headers = list(REVIEW_HEADERS)
        if detail.cost_visible:
            headers.append("قيمة الفرق")
        configure_table(self.review_table, headers, stretch=(0, 6))
        fill_table(self.review_table, rows, row_ids=[line.batch_id for line in detail.lines])
        self.rev_counted.set_value(str(counted), SUCCESS)
        self.rev_uncounted.set_value(str(uncounted), WARNING)
        self.rev_gains.set_value(str(gains))
        self.rev_losses.set_value(str(losses))
        self.rev_matches.set_value(str(matches))

    def _paint_attempts(self, detail: StocktakeSessionDetail) -> None:
        rows = [
            [
                attempt.product_name,
                attempt.batch_no,
                attempt.attempt_no,
                qty_text(attempt.counted_qty),
                qty_text(attempt.previous_qty) if attempt.previous_qty is not None else "—",
                attempt.counted_by_name or "—",
                _short_time(attempt.counted_at),
                attempt.notes,
            ]
            for attempt in detail.attempts
        ]
        fill_table(self.attempts_table, rows)

    def _paint_conflicts(self, detail: StocktakeSessionDetail) -> None:
        self._fill_conflicts(detail.conflicts)

    def _fill_conflicts(
        self, conflicts: tuple[StocktakeConflictRow, ...] | list[StocktakeConflictRow]
    ) -> None:
        rows = [
            [
                item.product_name,
                item.batch_no,
                qty_text(item.expected_qty),
                qty_text(item.current_qty),
                qty_text(item.counted_qty),
                qty_text(item.variance_qty),
                item.last_movement or "—",
            ]
            for item in conflicts
        ]
        fill_table(self.conflicts_table, rows)
        if conflicts:
            self.tabs.setCurrentIndex(self.conflicts_tab_index)
            self.conflict_message.setStyleSheet(f"color: {DANGER}; font-weight: 600;")
        else:
            self.conflict_message.setStyleSheet("")

    # --------------------------------------------------------------- counting
    def _selected_line(self) -> StocktakeLineRow | None:
        if self._detail is None:
            return None
        batch_id = selected_id(self.count_table)
        if batch_id is None:
            batch_id = self._selected_batch_id
        if batch_id is None:
            return None
        for line in self._detail.lines:
            if line.batch_id == batch_id:
                return line
        return None

    def _selected_review_line(self) -> StocktakeLineRow | None:
        if self._detail is None:
            return None
        batch_id = selected_id(self.review_table)
        if batch_id is None:
            return None
        for line in self._detail.lines:
            if line.batch_id == batch_id:
                return line
        return None

    def _count_selection_changed(self) -> None:
        batch_id = selected_id(self.count_table)
        if batch_id is not None:
            self._selected_batch_id = batch_id
            if not self.quantity_input.hasFocus():
                self.quantity_input.setFocus()
                self.quantity_input.selectAll()

    def _select_batch_row(self, batch_id: int) -> None:
        for index in range(self.count_table.rowCount()):
            item = self.count_table.item(index, 0)
            if item is not None and item.data(Qt.ItemDataRole.UserRole) == batch_id:
                select_table_row(self.count_table, index)
                self._selected_batch_id = batch_id
                self.quantity_input.setFocus()
                self.quantity_input.selectAll()
                return

    def _submit_barcode(self) -> None:
        code = self.barcode_input.text().strip()
        if not code:
            return
        self._scan(code)

    def handle_scan(self, code: str) -> bool:
        """Route scans to quick mode, or consume while strict counting is open."""
        if self.modes.currentIndex() == self.quick_mode_index:
            if not self.actor.can(INVENTORY_ADJUST):
                return False
            self.quick_input.clear()
            self._quick_accept_input(code)
            return True
        if self.views.currentIndex() != 1 or self._detail is None:
            return False
        if self._detail.session.status != STATUS_COUNTING:
            return False
        if not self.actor.can(INVENTORY_STOCKTAKE):
            return False
        return self._scan(code)

    def _scan(self, code: str) -> bool:
        session_id = self._session_id
        if session_id is None:
            return False
        ok, target = attempt_value(
            self,
            lambda: self.service.resolve_scan(self.actor, session_id, raw=code),
        )
        if not ok or target is None:
            self.barcode_input.clear()
            self.barcode_input.setFocus()
            return True
        self.barcode_input.clear()
        self._apply_scan_target(target)
        return True

    def _apply_scan_target(self, target: StocktakeScanTarget) -> None:
        if target.selected_batch_id is not None:
            self.batch_picker.setVisible(False)
            self._select_batch_row(target.selected_batch_id)
            self.status_message.emit(
                f"تم تحديد {target.product_name} — التشغيلة {target.matches[0].batch_no}. "
                "أدخل الكمية ثم اضغط Enter."
            )
            return
        self.batch_prompt.setText(
            f"{target.product_name} له {len(target.matches)} تشغيلات في هذه الجلسة — اختر التشغيلة:"
        )
        self.batch_choice.clear()
        self.batch_choice.addItem("— اختر التشغيلة —", None)
        for match in target.matches:
            label = f"{match.batch_no} — صلاحية {match.expiry_date or 'غير مسجلة'}"
            self.batch_choice.addItem(label, match.batch_id)
        self.batch_choice.setCurrentIndex(0)
        self.batch_picker.setVisible(True)
        self.batch_choice.setFocus()
        self.status_message.emit("لم يتم تسجيل أي كمية — اختر التشغيلة أولًا.")

    def _confirm_batch_choice(self) -> None:
        batch_id = self.batch_choice.currentData()
        if batch_id is None:
            warning(self, "لم تُحدد تشغيلة", "اختر التشغيلة من القائمة قبل المتابعة.")
            return
        self.batch_picker.setVisible(False)
        self._select_batch_row(int(batch_id))

    def _count_selected(self) -> None:
        line = self._selected_line()
        if line is None:
            warning(self, "لم يُحدد بند", "اختر بندًا من الجدول أو امسح باركوده أولًا.")
            return
        session_id = self._session_id
        if session_id is None:
            return
        quantity = self.quantity_input.quantity()
        notes = self.notes_input.text().strip()
        ok, result = attempt_value(
            self,
            lambda: self.service.count(
                self.actor,
                session_id,
                batch_id=line.batch_id,
                quantity=quantity,
                notes=notes,
            ),
        )
        if not ok or result is None:
            return
        self.notes_input.clear()
        self.quantity_input.clear()
        self._selected_batch_id = line.batch_id
        self.status_message.emit(
            f"تم تسجيل {qty_text(result.counted_qty)} لـ {result.product_name} "
            f"({result.batch_no}) — المحاولة {result.attempt_no}."
        )
        self._load_detail(session_id)
        self._select_batch_row(line.batch_id)

    # ---------------------------------------------------------------- review
    def _start_review(self) -> None:
        session_id = self._session_id
        if session_id is None:
            return
        if not confirm(
            self,
            "بدء المراجعة",
            "سيُغلق العد وتظهر الكميات المتوقعة والفروق للمراجع المصرح له. هل تريد المتابعة؟",
        ):
            return
        if attempt(self, lambda: self.service.start_review(self.actor, session_id)):
            self._load_detail(session_id)
            self.tabs.setCurrentIndex(self.review_tab_index)
            self.status_message.emit("بدأت المراجعة — راجع الفروق وأسند الأسباب قبل الترحيل.")

    def _set_reason(self) -> None:
        line = self._selected_review_line()
        if line is None:
            warning(self, "لم يُحدد بند", "اختر بندًا من جدول المراجعة أولًا.")
            return
        session_id = self._session_id
        if session_id is None:
            return
        dialog = ReasonDialog(self.service.reason_catalogue(), self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        reason_code = str(dialog.reason.currentData())
        note = dialog.note.text().strip()
        if attempt(
            self,
            lambda: self.service.set_line_reason(
                self.actor,
                session_id,
                batch_id=line.batch_id,
                reason_code=reason_code,
                note=note,
            ),
        ):
            self._load_detail(session_id)
            self.status_message.emit(f"تم إسناد سبب «{reason_label(reason_code)}».")

    def _recount_selected(self) -> None:
        line = self._selected_review_line() or self._selected_line()
        if line is None:
            warning(self, "لم يُحدد بند", "اختر بندًا أولًا لإعادة عده.")
            return
        session_id = self._session_id
        if session_id is None:
            return
        dialog = RecountDialog(line, self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        ok, result = attempt_value(
            self,
            lambda: self.service.recount_line(
                self.actor,
                session_id,
                batch_id=line.batch_id,
                quantity=dialog.quantity.quantity(),
                notes=dialog.notes.text().strip(),
            ),
        )
        if not ok or result is None:
            return
        self._load_detail(session_id)
        self._select_batch_row(line.batch_id)
        self.status_message.emit(
            f"أُعيد عد {result.product_name} — المحاولة {result.attempt_no} محفوظة في السجل."
        )

    def _post(self) -> None:
        if self._detail is None or self._session_id is None:
            return
        session = self._detail.session
        counted = sum(1 for line in self._detail.lines if line.counted_qty is not None)
        uncounted = len(self._detail.lines) - counted
        gains = losses = matches = 0
        for line in self._detail.lines:
            if line.variance_qty is None:
                continue
            if line.variance_qty.is_zero():
                matches += 1
            elif line.variance_qty > Quantity.zero():
                gains += 1
            else:
                losses += 1
        summary = (
            f"الجلسة: {session.doc_no}\n"
            f"معدود: {counted} — غير معدود: {uncounted}\n"
            f"زيادات: {gains} — عجوزات: {losses} — مطابق: {matches}\n"
        )
        if self._detail.cost_visible and session.net_value is not None:
            summary += f"صافي قيمة الفروق (تقريرية): {money_text(session.net_value)}\n"
        summary += (
            "\nسيُنشئ الترحيل حركات مخزون فعلية لكل فرق غير صفري، ولا يمكن التراجع عنه.\n"
            "قيمة الفروق تقريرية فقط ولا تعيد حساب WAC أو COGS أو الأرباح التاريخية.\n"
            "هل تريد ترحيل الجلسة الآن؟"
        )
        if not confirm(self, "تأكيد ترحيل الجرد", summary):
            return
        try:
            result = self.service.post(self.actor, self._session_id)
        except StocktakeConflictError as exc:
            self._load_detail(self._session_id)
            self._fill_conflicts(exc.conflicts)
            warning(self, "تعارض في الأرصدة", str(exc))
            return
        except Exception as exc:
            show_exception(self, exc)
            return
        info(
            self,
            "تم ترحيل الجرد",
            f"رقم الجلسة: {result.doc_no}\n"
            f"تاريخ الترحيل: {_short_time(result.posted_at)}\n"
            f"المستخدم: {self.actor.full_name}\n"
            f"عدد الحركات: {result.movements}\n"
            f"زيادات: {result.gain_lines} — عجوزات: {result.loss_lines}",
        )
        self._load_detail(self._session_id)
        self.refresh()
        self.status_message.emit(f"تم ترحيل الجلسة {result.doc_no} — السجل للعرض فقط.")

    def _cancel(self) -> None:
        session_id = self._session_id
        if session_id is None:
            return
        reason, accepted = QInputDialog.getText(self, "إلغاء جلسة الجرد", "سبب الإلغاء (إلزامي):")
        if not accepted:
            return
        if not reason.strip():
            warning(self, "سبب مطلوب", "لا يمكن إلغاء الجلسة دون كتابة سبب.")
            return
        if not confirm(
            self,
            "تأكيد الإلغاء",
            "لن يتغيّر المخزون، وستبقى الجلسة ومحاولات العد في السجل. هل تريد الإلغاء؟",
        ):
            return
        if attempt(self, lambda: self.service.cancel(self.actor, session_id, reason=reason)):
            self._load_detail(session_id)
            self.refresh()
            self.status_message.emit("أُلغيت الجلسة دون تغيير المخزون.")

    def _export_csv(self) -> None:
        if self._detail is None or self._session_id is None:
            return
        session_id = self._session_id
        ok, text = attempt_value(self, lambda: self.service.export_csv(self.actor, session_id))
        if not ok or text is None:
            return
        suggested = f"{self._detail.session.doc_no}.csv"
        path, _selected = QFileDialog.getSaveFileName(self, "تصدير الجرد", suggested, "CSV (*.csv)")
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8-sig", newline="") as handle:
                handle.write(text)
        except OSError as exc:
            warning(self, "تعذر الحفظ", f"لم يتم حفظ الملف: {exc}")
            return
        self.status_message.emit(f"تم تصدير الجرد إلى {path}")

    # ----------------------------------------------------------------- create
    def _create_session(self) -> None:
        if not self.actor.can(INVENTORY_STOCKTAKE):
            warning(self, "صلاحية غير كافية", "إنشاء جلسة جرد يتطلب صلاحية الجرد الفعلي.")
            return
        dialog = CreateStocktakeDialog(self.container, self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        scope_type, scope_value, notes = dialog.selection()
        ok, count = attempt_value(
            self,
            lambda: self.service.preview_scope(
                self.actor, scope_type=scope_type, scope_value=scope_value
            ),
        )
        if not ok:
            return
        scope_text = self._scope_text(scope_type, scope_value)
        if not count:
            warning(
                self,
                "لا توجد تشغيلات",
                "لا توجد تشغيلات بها رصيد في النطاق المحدد. "
                "أضف رصيد أول المدة أو اختر نطاقًا آخر.",
            )
            return
        if not confirm(
            self,
            "تأكيد بدء الجرد",
            f"سيتم تجميد لقطة لـ {count} تشغيلة.\n"
            f"النطاق: {scope_text}\n\n"
            "البيع مستمر أثناء الجرد، وأي تغير في رصيد دفعة بعد اللقطة "
            "سيمنع الترحيل حتى المراجعة.",
        ):
            return
        ok, session_id = attempt_value(
            self,
            lambda: self.service.create_session(
                self.actor,
                scope_type=scope_type,
                scope_value=scope_value,
                is_blind=True,
                notes=notes,
            ),
        )
        if not ok or session_id is None:
            return
        ok, detail = attempt_value(self, lambda: self.service.get_session(self.actor, session_id))
        if not ok or detail is None:
            return
        info(
            self,
            "بدأت جلسة الجرد",
            f"رقم الجلسة: {detail.session.doc_no}\n"
            f"وقت اللقطة: {_short_time(detail.session.snapshot_at)}\n"
            f"عدد البنود: {detail.session.line_count}\n\n"
            "البيع مستمر أثناء الجرد.\n"
            "أي تغير في رصيد دفعة بعد اللقطة قد يمنع ترحيل الجلسة حتى المراجعة.",
        )
        self.refresh()
        self.open_session(session_id)


__all__ = [
    "CreateStocktakeDialog",
    "QuickUnknownBarcodeDialog",
    "ReasonDialog",
    "RecountDialog",
    "StocktakePage",
]
