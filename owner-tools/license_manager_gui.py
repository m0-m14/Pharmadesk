"""Owner-only GUI license manager for MS PharmaDesk (offline Ed25519).

This tool lives outside ``src/pharmadesk`` and is deliberately excluded from
the packaged application, installer and signed update ZIP.  It reuses the
existing signing/verification functions from ``scripts/keygen.py`` and
``pharmadesk.application.licensing`` without duplicating crypto logic.
"""

from __future__ import annotations

import csv
import re
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
SCRIPTS = ROOT / "scripts"
for _path in (SRC, SCRIPTS):
    _text = str(_path)
    if _text not in sys.path:
        sys.path.insert(0, _text)

from keygen import (  # noqa: E402
    DEFAULT_SEED_FILE,
    issue_license_key,
    load_private_seed,
    verify_license_key,
)
from PySide6.QtCore import QDate, Qt  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QAbstractItemView,
    QApplication,
    QComboBox,
    QDateEdit,
    QDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from pharmadesk.application.license_key import PUBLIC_KEY_HEX  # noqa: E402
from pharmadesk.application.licensing import LicensePayload  # noqa: E402

ISSUED_LOG_PATH = ROOT / "owner-tools" / "issued-licenses.csv"
ISSUED_LOG_COLUMNS = (
    "تاريخ الإصدار",
    "اسم الصيدلية",
    "بصمة الجهاز",
    "نوع الخطة",
    "تاريخ الانتهاء",
    "بداية المفتاح",
)
KEY_PREFIX_LENGTH = 24
PERPETUAL_LABEL = "دائم (مدى الحياة)"

PLAN_ANNUAL = "annual"
PLAN_CUSTOM = "custom"
PLAN_LIFETIME = "lifetime"
PLAN_LABELS: dict[str, str] = {
    PLAN_ANNUAL: "سنوي (365 يومًا)",
    PLAN_CUSTOM: "مدة مخصصة (أيام أو تاريخ انتهاء)",
    PLAN_LIFETIME: "دائم (مدى الحياة)",
}

DURATION_DAYS = "days"
DURATION_DATE = "date"

MACHINE_ID_PATTERN = re.compile(r"^PD-[0-9A-F]{4}(?:-[0-9A-F]{4}){3}$")


@dataclass(frozen=True, slots=True)
class IssuedLicense:
    issued_at: str
    pharmacy: str
    machine_id: str
    plan: str
    expires_at: str
    key_prefix: str


def normalize_machine_id(text: str) -> str:
    """Normalize a pasted machine fingerprint (uppercase, no whitespace)."""
    return re.sub(r"\s+", "", text).upper()


def is_valid_machine_id(text: str) -> bool:
    return MACHINE_ID_PATTERN.fullmatch(normalize_machine_id(text)) is not None


def key_prefix(key: str, length: int = KEY_PREFIX_LENGTH) -> str:
    """Return a short identifying prefix that never stores the full key."""
    cleaned = "".join(key.split())
    return cleaned[:length]


def append_issued_license(path: Path | str, row: IssuedLicense) -> None:
    """Append one row to the local issued-license audit CSV (UTF-8 BOM)."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    values = {
        ISSUED_LOG_COLUMNS[0]: row.issued_at,
        ISSUED_LOG_COLUMNS[1]: row.pharmacy,
        ISSUED_LOG_COLUMNS[2]: row.machine_id,
        ISSUED_LOG_COLUMNS[3]: row.plan,
        ISSUED_LOG_COLUMNS[4]: row.expires_at,
        ISSUED_LOG_COLUMNS[5]: row.key_prefix,
    }
    is_new = not target.exists() or target.stat().st_size == 0
    if is_new:
        with target.open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(ISSUED_LOG_COLUMNS))
            writer.writeheader()
            writer.writerow(values)
        return
    with target.open("a", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(ISSUED_LOG_COLUMNS))
        writer.writerow(values)


def load_issued_licenses(path: Path | str) -> list[IssuedLicense]:
    """Read the local issued-license CSV; missing or corrupt rows are skipped."""
    target = Path(path)
    if not target.is_file():
        return []
    rows: list[IssuedLicense] = []
    try:
        with target.open("r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            for raw in reader:
                pharmacy = (raw.get(ISSUED_LOG_COLUMNS[1]) or "").strip()
                machine_id = (raw.get(ISSUED_LOG_COLUMNS[2]) or "").strip()
                if not pharmacy and not machine_id:
                    continue
                rows.append(
                    IssuedLicense(
                        issued_at=(raw.get(ISSUED_LOG_COLUMNS[0]) or "").strip(),
                        pharmacy=pharmacy,
                        machine_id=machine_id,
                        plan=(raw.get(ISSUED_LOG_COLUMNS[3]) or "").strip(),
                        expires_at=(raw.get(ISSUED_LOG_COLUMNS[4]) or "").strip(),
                        key_prefix=(raw.get(ISSUED_LOG_COLUMNS[5]) or "").strip(),
                    )
                )
    except (OSError, csv.Error, UnicodeDecodeError):
        return []
    return rows


def build_whatsapp_message(
    *,
    customer: str,
    machine_id: str,
    plan: str,
    expires_at: str | None,
    key: str,
) -> str:
    """Build a ready-to-send WhatsApp activation message."""
    plan_label = PLAN_LABELS.get(plan, plan)
    expiry_label = expires_at if expires_at else PERPETUAL_LABEL
    cleaned_key = "".join(key.split())
    return (
        f"مرحبًا {customer}،\n\n"
        "تم إصدار ترخيص MS PharmaDesk لصيدليتكم:\n"
        f"• الصيدلية: {customer}\n"
        f"• نوع الترخيص: {plan_label}\n"
        f"• تاريخ الانتهاء: {expiry_label}\n"
        f"• بصمة الجهاز: {machine_id}\n\n"
        "مفتاح التفعيل:\n"
        f"{cleaned_key}\n\n"
        "خطوات التفعيل السريعة:\n"
        "1. افتح برنامج MS PharmaDesk.\n"
        "2. من شاشة الدخول اضغط زر «الترخيص والتفعيل».\n"
        "3. الصق المفتاح في خانة «مفتاح الترخيص» ثم اضغط «تفعيل».\n"
        "4. بعد ظهور رسالة النجاح يمكنك تسجيل الدخول واستخدام البرنامج.\n\n"
        "ملاحظة: التفعيل لا يحتاج إلى إنترنت، والمفتاح مرتبط ببصمة هذا الجهاز "
        "ولا يعمل على جهاز آخر."
    )


class VerifyLicenseDialog(QDialog):
    """Verify any ``PD1...`` license key and show its decoded fields."""

    def __init__(
        self,
        public_key_hex: str = PUBLIC_KEY_HEX,
        *,
        initial_key: str = "",
        today_provider: Callable[[], date] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._public_key_hex = public_key_hex
        self._today_provider = today_provider or date.today
        self.verification_result: LicensePayload | None = None
        self.is_expired = False
        self.setWindowTitle("التحقق من مفتاح ترخيص")
        self.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
        self.setMinimumWidth(480)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(10)
        layout.addWidget(QLabel("الصق أي مفتاح ترخيص (يبدأ بـ PD1.) للتحقق من توقيعه وبياناته:"))
        self.key_input = QPlainTextEdit()
        self.key_input.setPlaceholderText("PD1.....")
        self.key_input.setMaximumHeight(110)
        if initial_key:
            self.key_input.setPlainText(initial_key)
        layout.addWidget(self.key_input)

        self.verify_button = QPushButton("تحقق من المفتاح")
        self.verify_button.setDefault(True)
        self.verify_button.setMinimumHeight(36)
        self.verify_button.clicked.connect(self.verify)
        layout.addWidget(self.verify_button)

        self.result_label = QLabel("لم يتم التحقق بعد.")
        self.result_label.setWordWrap(True)
        layout.addWidget(self.result_label)

        self.details_label = QLabel("")
        self.details_label.setWordWrap(True)
        self.details_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.details_label.setStyleSheet("color: #374151;")
        layout.addWidget(self.details_label)

        close_row = QHBoxLayout()
        close_row.addStretch(1)
        close_button = QPushButton("إغلاق")
        close_button.clicked.connect(self.accept)
        close_row.addWidget(close_button)
        layout.addLayout(close_row)

    def verify(self) -> LicensePayload | None:
        key_text = self.key_input.toPlainText().strip()
        if not key_text:
            self.verification_result = None
            self.is_expired = False
            self.result_label.setText("أدخل مفتاح ترخيص أولًا.")
            self.result_label.setStyleSheet("color: #b91c1c; font-weight: 600;")
            self.details_label.setText("")
            return None
        payload = verify_license_key(key_text, self._public_key_hex)
        if payload is None:
            self.verification_result = None
            self.is_expired = False
            self.result_label.setText("مفتاح غير صالح: التوقيع أو الصيغة غير صحيحة.")
            self.result_label.setStyleSheet("color: #b91c1c; font-weight: 600;")
            self.details_label.setText("")
            return None
        self.verification_result = payload
        expired = False
        expiry_note = ""
        if payload.expires_at:
            expiry = date.fromisoformat(payload.expires_at)
            days_left = (expiry - self._today_provider()).days
            if days_left < 0:
                expired = True
                expiry_note = f" (منتهي منذ {-days_left} يوم)"
            elif days_left == 0:
                expiry_note = " (ينتهي اليوم)"
            else:
                expiry_note = f" (متبقي {days_left} يوم)"
        self.is_expired = expired
        if expired:
            self.result_label.setText("التوقيع صحيح لكن الترخيص منتهي الصلاحية.")
            self.result_label.setStyleSheet("color: #b91c1c; font-weight: 600;")
        else:
            self.result_label.setText("المفتاح صالح وموقّع بشكل صحيح.")
            self.result_label.setStyleSheet("color: #166534; font-weight: 600;")
        expiry_display = (
            f"{payload.expires_at}{expiry_note}" if payload.expires_at else PERPETUAL_LABEL
        )
        self.details_label.setText(
            f"اسم الصيدلية / العميل: {payload.customer}\n"
            f"بصمة الجهاز: {payload.machine_id}\n"
            f"الفئة (tier): {payload.tier}\n"
            f"تاريخ الإصدار: {payload.issued_at}\n"
            f"تاريخ الانتهاء: {expiry_display}"
        )
        return payload


class LicenseManagerWindow(QMainWindow):
    """Main owner window: issue licenses, copy activation text and browse log."""

    def __init__(
        self,
        *,
        seed_path: Path | str | None = None,
        issued_log_path: Path | str | None = None,
        public_key_hex: str | None = None,
        today_provider: Callable[[], date] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.seed_path = Path(seed_path) if seed_path is not None else DEFAULT_SEED_FILE
        self.issued_log_path = (
            Path(issued_log_path) if issued_log_path is not None else ISSUED_LOG_PATH
        )
        self.public_key_hex = public_key_hex or PUBLIC_KEY_HEX
        self._today_provider = today_provider or date.today
        self.last_key = ""
        self.last_customer = ""
        self.last_machine_id = ""
        self.last_plan = ""
        self.last_expires_at: str | None = None
        self._log_rows: list[IssuedLicense] = []

        self.setWindowTitle("MS PharmaDesk — مدير التراخيص (للمالك فقط)")
        self.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
        self.resize(900, 720)
        self.setMinimumSize(760, 560)
        self._build_ui()
        self._update_plan_fields()
        self.refresh_log()

    def _today(self) -> date:
        return self._today_provider()

    # ------------------------------------------------------------------ UI
    def _build_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)

        banner = QLabel(
            "أداة خاصة بالمالك فقط — تولّد تراخيص MS PharmaDesk أوفلاين باستخدام مفتاحك "
            "الخاص. هذه الأداة لا تُشحن مع نسخة العميل."
        )
        banner.setWordWrap(True)
        banner.setStyleSheet(
            "background: #eef2ff; color: #1e3a8a; border: 1px solid #c7d2fe; "
            "border-radius: 6px; padding: 8px;"
        )
        root.addWidget(banner)

        self.tabs = QTabWidget()
        root.addWidget(self.tabs, 1)
        self.tabs.addTab(self._build_issue_tab(), "إصدار ترخيص")
        self.tabs.addTab(self._build_log_tab(), "سجل التراخيص الصادرة")

    def _build_issue_tab(self) -> QWidget:
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(10)

        form_box = QGroupBox("بيانات الترخيص")
        form = QFormLayout(form_box)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)

        machine_row = QWidget()
        machine_layout = QHBoxLayout(machine_row)
        machine_layout.setContentsMargins(0, 0, 0, 0)
        self.machine_id_input = QLineEdit()
        self.machine_id_input.setPlaceholderText("PD-XXXX-XXXX-XXXX-XXXX")
        self.machine_id_input.setMinimumWidth(260)
        self.paste_button = QPushButton("لصق")
        self.paste_button.setToolTip("لصق بصمة الجهاز من الحافظة")
        self.paste_button.clicked.connect(self.paste_machine_id)
        machine_layout.addWidget(self.machine_id_input, 1)
        machine_layout.addWidget(self.paste_button)
        form.addRow("بصمة جهاز العميل (Machine ID):", machine_row)

        self.customer_input = QLineEdit()
        self.customer_input.setPlaceholderText("صيدلية النور - فرع المنصورة")
        form.addRow("اسم العميل / الصيدلية:", self.customer_input)

        self.plan_combo = QComboBox()
        for plan_key in (PLAN_ANNUAL, PLAN_CUSTOM, PLAN_LIFETIME):
            self.plan_combo.addItem(PLAN_LABELS[plan_key], plan_key)
        self.plan_combo.currentIndexChanged.connect(self._update_plan_fields)
        form.addRow("نوع الترخيص:", self.plan_combo)

        self.plan_hint = QLabel("")
        self.plan_hint.setWordWrap(True)
        self.plan_hint.setStyleSheet("color: #4b5563;")
        form.addRow("", self.plan_hint)

        self.duration_mode_label = QLabel(
            "طريقة حساب المدة المخصصة:"
        )
        self.duration_mode_combo = QComboBox()
        self.duration_mode_combo.addItem("عدد الأيام", DURATION_DAYS)
        self.duration_mode_combo.addItem("تاريخ انتهاء محدد", DURATION_DATE)
        self.duration_mode_combo.currentIndexChanged.connect(self._update_custom_fields)
        form.addRow(self.duration_mode_label, self.duration_mode_combo)

        self.days_label = QLabel("عدد الأيام:")
        self.days_input = QSpinBox()
        self.days_input.setRange(1, 36500)
        self.days_input.setValue(365)
        self.days_input.setSuffix(" يوم")
        form.addRow(self.days_label, self.days_input)

        today = self._today()
        self.expiry_label = QLabel("تاريخ الانتهاء:")
        self.expiry_input = QDateEdit()
        self.expiry_input.setCalendarPopup(True)
        self.expiry_input.setDisplayFormat("yyyy-MM-dd")
        today_qdate = QDate(today.year, today.month, today.day)
        self.expiry_input.setMinimumDate(today_qdate)
        self.expiry_input.setDate(today_qdate.addDays(365))
        form.addRow(self.expiry_label, self.expiry_input)

        self.tier_combo = QComboBox()
        self.tier_combo.setEditable(True)
        self.tier_combo.addItems(["standard", "annual", "lifetime"])
        self.tier_combo.setCurrentText("standard")
        self.tier_combo.setToolTip("فئة اختيارية تظهر داخل المفتاح (standard / annual / lifetime)")
        form.addRow("الفئة (tier) — اختياري:", self.tier_combo)

        layout.addWidget(form_box)

        generate_row = QHBoxLayout()
        generate_row.addStretch(1)
        self.generate_button = QPushButton("توليد المفتاح")
        self.generate_button.setMinimumHeight(40)
        self.generate_button.setMinimumWidth(180)
        self.generate_button.setStyleSheet(
            "QPushButton { background-color: #2563eb; color: white; font-weight: 600; "
            "padding: 8px 18px; border-radius: 6px; }"
            "QPushButton:hover { background-color: #1d4ed8; }"
        )
        self.generate_button.clicked.connect(self.generate_key)
        generate_row.addWidget(self.generate_button)
        layout.addLayout(generate_row)

        result_box = QGroupBox("المفتاح الناتج")
        result_layout = QVBoxLayout(result_box)
        result_layout.setSpacing(8)
        self.key_output = QPlainTextEdit()
        self.key_output.setReadOnly(True)
        self.key_output.setMaximumHeight(86)
        self.key_output.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        self.key_output.setPlaceholderText(
            "سيظهر المفتاح الموقّع هنا بعد الضغط على «توليد المفتاح»."
        )
        result_layout.addWidget(self.key_output)

        self.result_label = QLabel("لم يتم توليد مفتاح بعد.")
        self.result_label.setWordWrap(True)
        self.result_label.setStyleSheet("color: #374151;")
        result_layout.addWidget(self.result_label)

        buttons_row = QHBoxLayout()
        self.copy_key_button = QPushButton("نسخ المفتاح")
        self.copy_key_button.setEnabled(False)
        self.copy_key_button.clicked.connect(self.copy_key)
        self.copy_whatsapp_button = QPushButton("نسخ رسالة جاهزة لواتساب")
        self.copy_whatsapp_button.setEnabled(False)
        self.copy_whatsapp_button.clicked.connect(self.copy_whatsapp_message)
        self.verify_button = QPushButton("تحقق من مفتاح")
        self.verify_button.clicked.connect(self.open_verify_dialog)
        buttons_row.addWidget(self.copy_key_button)
        buttons_row.addWidget(self.copy_whatsapp_button)
        buttons_row.addWidget(self.verify_button)
        buttons_row.addStretch(1)
        result_layout.addLayout(buttons_row)
        layout.addWidget(result_box)

        self.feedback_label = QLabel("")
        self.feedback_label.setWordWrap(True)
        layout.addWidget(self.feedback_label)
        layout.addStretch(1)
        return tab

    def _build_log_tab(self) -> QWidget:
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(8)

        search_row = QHBoxLayout()
        self.log_search = QLineEdit()
        self.log_search.setPlaceholderText("بحث سريع باسم الصيدلية أو بصمة الجهاز...")
        self.log_search.textChanged.connect(self._apply_log_filter)
        self.refresh_log_button = QPushButton("تحديث")
        self.refresh_log_button.clicked.connect(self.refresh_log)
        search_row.addWidget(self.log_search, 1)
        search_row.addWidget(self.refresh_log_button)
        layout.addLayout(search_row)

        self.log_count_label = QLabel("")
        self.log_count_label.setStyleSheet("color: #4b5563;")
        layout.addWidget(self.log_count_label)

        self.log_table = QTableWidget(0, len(ISSUED_LOG_COLUMNS))
        self.log_table.setHorizontalHeaderLabels(list(ISSUED_LOG_COLUMNS))
        self.log_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.log_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.log_table.setAlternatingRowColors(True)
        self.log_table.verticalHeader().setVisible(False)
        header = self.log_table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        layout.addWidget(self.log_table, 1)
        return tab

    # -------------------------------------------------------------- actions
    def _set_feedback(self, text: str, *, error: bool = False) -> None:
        self.feedback_label.setText(text)
        color = "#b91c1c" if error else "#166534"
        self.feedback_label.setStyleSheet(f"color: {color}; font-weight: 600;")

    def paste_machine_id(self) -> None:
        clipboard = QApplication.clipboard()
        text = clipboard.text() if clipboard is not None else ""
        normalized = normalize_machine_id(text)
        if not normalized:
            self._set_feedback("الحافظة فارغة. انسخ بصمة الجهاز من نافذة الترخيص أولًا.", error=True)
            return
        self.machine_id_input.setText(normalized)
        self._set_feedback("تم لصق بصمة الجهاز.")

    def _update_plan_fields(self) -> None:
        plan = str(self.plan_combo.currentData() or PLAN_ANNUAL)
        if plan == PLAN_ANNUAL:
            self.plan_hint.setText("ينتهي الترخيص بعد 365 يومًا من تاريخ الإصدار.")
            self.tier_combo.setCurrentText("annual")
        elif plan == PLAN_LIFETIME:
            self.plan_hint.setText("ترخيص دائم بدون تاريخ انتهاء.")
            self.tier_combo.setCurrentText("lifetime")
        else:
            self.plan_hint.setText("اختر مدة مخصصة بعدد الأيام أو بتاريخ انتهاء محدد.")
            self.tier_combo.setCurrentText("standard")
        self._update_custom_fields()

    def _update_custom_fields(self) -> None:
        plan = str(self.plan_combo.currentData() or PLAN_ANNUAL)
        is_custom = plan == PLAN_CUSTOM
        self.duration_mode_label.setVisible(is_custom)
        self.duration_mode_combo.setVisible(is_custom)
        use_days = str(self.duration_mode_combo.currentData() or DURATION_DAYS) == DURATION_DAYS
        self.days_label.setVisible(is_custom and use_days)
        self.days_input.setVisible(is_custom and use_days)
        self.expiry_label.setVisible(is_custom and not use_days)
        self.expiry_input.setVisible(is_custom and not use_days)

    def generate_key(self) -> None:
        customer = self.customer_input.text().strip()
        machine_id = normalize_machine_id(self.machine_id_input.text())
        self.machine_id_input.setText(machine_id)
        if not customer:
            self._set_feedback("أدخل اسم العميل / الصيدلية.", error=True)
            self.customer_input.setFocus()
            return
        if not machine_id:
            self._set_feedback("أدخل بصمة جهاز العميل (Machine ID).", error=True)
            self.machine_id_input.setFocus()
            return
        if not is_valid_machine_id(machine_id):
            self._set_feedback(
                "بصمة الجهاز يجب أن تكون بالشكل PD-XXXX-XXXX-XXXX-XXXX.", error=True
            )
            self.machine_id_input.setFocus()
            return

        plan = str(self.plan_combo.currentData() or PLAN_ANNUAL)
        today = self._today()
        days: int | None = None
        expires_arg: str | None = None
        if plan == PLAN_ANNUAL:
            days = 365
        elif plan == PLAN_CUSTOM:
            if str(self.duration_mode_combo.currentData() or DURATION_DAYS) == DURATION_DAYS:
                days = int(self.days_input.value())
            else:
                expires_arg = self.expiry_input.date().toString("yyyy-MM-dd")
        tier = self.tier_combo.currentText().strip() or "standard"

        try:
            seed = load_private_seed(self.seed_path)
            key, expires_at = issue_license_key(
                seed,
                customer=customer,
                machine_id=machine_id,
                issued=today,
                days=days,
                expires=expires_arg,
                tier=tier,
            )
        except (OSError, ValueError) as exc:
            self._set_feedback(f"تعذر توليد المفتاح: {exc}", error=True)
            return

        self.last_key = key
        self.last_customer = customer
        self.last_machine_id = machine_id
        self.last_plan = plan
        self.last_expires_at = expires_at
        self.key_output.setPlainText(key)
        self.copy_key_button.setEnabled(True)
        self.copy_whatsapp_button.setEnabled(True)
        expiry_display = expires_at or PERPETUAL_LABEL
        self.result_label.setText(
            f"الصيدلية: {customer} — الخطة: {PLAN_LABELS.get(plan, plan)} — "
            f"الانتهاء: {expiry_display} — الفئة: {tier}"
        )

        row = IssuedLicense(
            issued_at=today.isoformat(),
            pharmacy=customer,
            machine_id=machine_id,
            plan=plan,
            expires_at=expires_at or "دائم",
            key_prefix=key_prefix(key),
        )
        try:
            append_issued_license(self.issued_log_path, row)
        except OSError as exc:
            self._set_feedback(
                f"تم توليد المفتاح لكن تعذر حفظ سجل التراخيص: {exc}", error=True
            )
        else:
            self._set_feedback(f"تم توليد المفتاح وحفظه في السجل: {self.issued_log_path.name}")
        self.refresh_log()

    def copy_key(self) -> None:
        if not self.last_key:
            self._set_feedback("ولّد مفتاحًا أولًا.", error=True)
            return
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(self.last_key)
        self._set_feedback("تم نسخ المفتاح إلى الحافظة.")

    def copy_whatsapp_message(self) -> None:
        if not self.last_key:
            self._set_feedback("ولّد مفتاحًا أولًا.", error=True)
            return
        message = build_whatsapp_message(
            customer=self.last_customer,
            machine_id=self.last_machine_id,
            plan=self.last_plan,
            expires_at=self.last_expires_at,
            key=self.last_key,
        )
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(message)
        self._set_feedback("تم نسخ رسالة واتساب الجاهزة إلى الحافظة.")

    def create_verify_dialog(self) -> VerifyLicenseDialog:
        return VerifyLicenseDialog(
            self.public_key_hex,
            initial_key=self.last_key,
            today_provider=self._today_provider,
            parent=self,
        )

    def open_verify_dialog(self) -> None:
        self.create_verify_dialog().exec()

    def refresh_log(self) -> None:
        self._log_rows = load_issued_licenses(self.issued_log_path)
        self._apply_log_filter()

    def _apply_log_filter(self) -> None:
        query = self.log_search.text().strip().casefold()
        rows = [
            row
            for row in reversed(self._log_rows)
            if not query
            or query in row.pharmacy.casefold()
            or query in row.machine_id.casefold()
        ]
        self.log_table.setRowCount(0)
        self.log_table.setRowCount(len(rows))
        for index, row in enumerate(rows):
            values = (
                row.issued_at,
                row.pharmacy,
                row.machine_id,
                PLAN_LABELS.get(row.plan, row.plan),
                row.expires_at,
                row.key_prefix,
            )
            for column, value in enumerate(values):
                item = QTableWidgetItem(value)
                if column != 1:
                    item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                self.log_table.setItem(index, column, item)
        self.log_count_label.setText(
            f"عرض {len(rows)} من أصل {len(self._log_rows)} ترخيص صادر"
        )


def main(argv: Sequence[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    app = QApplication(list(argv) if argv is not None else sys.argv)
    app.setApplicationName("MS PharmaDesk License Manager")
    app.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
    window = LicenseManagerWindow()
    window.show()
    return app.exec()


__all__ = [
    "ISSUED_LOG_COLUMNS",
    "ISSUED_LOG_PATH",
    "PERPETUAL_LABEL",
    "PLAN_ANNUAL",
    "PLAN_CUSTOM",
    "PLAN_LABELS",
    "PLAN_LIFETIME",
    "IssuedLicense",
    "LicenseManagerWindow",
    "VerifyLicenseDialog",
    "append_issued_license",
    "build_whatsapp_message",
    "is_valid_machine_id",
    "key_prefix",
    "load_issued_licenses",
    "main",
    "normalize_machine_id",
]


if __name__ == "__main__":
    raise SystemExit(main())
