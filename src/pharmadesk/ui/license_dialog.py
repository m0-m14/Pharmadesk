"""Offline license status and activation dialog (OD-25)."""

from __future__ import annotations

from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QVBoxLayout,
    QWidget,
)

from pharmadesk.application.errors import AppError
from pharmadesk.application.licensing import LicenseService, LicenseStatus
from pharmadesk.application.permissions import Actor
from pharmadesk.ui.theme import DANGER, SUCCESS, WARNING
from pharmadesk.ui.widgets import ghost_button, info, primary_button, warning


class LicenseDialog(QDialog):
    """Display the machine ID, license/trial state and accept an activation key."""

    def __init__(
        self,
        licensing: LicenseService,
        *,
        actor: Actor | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._licensing = licensing
        self._actor = actor
        self.setWindowTitle("الترخيص والتفعيل — PharmaDesk")
        self.setMinimumWidth(520)

        layout = QVBoxLayout(self)
        layout.setSpacing(12)

        self.status_label = QLabel()
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)

        form = QFormLayout()
        mid_row = QHBoxLayout()
        self.machine_id_edit = QLineEdit(self._licensing.machine_id)
        self.machine_id_edit.setReadOnly(True)
        copy_btn = ghost_button("نسخ البصمة")
        copy_btn.clicked.connect(self._copy_machine_id)
        mid_row.addWidget(self.machine_id_edit, 1)
        mid_row.addWidget(copy_btn)
        form.addRow("بصمة هذا الجهاز", mid_row)

        self.customer_label = QLabel("—")
        form.addRow("العميل المرخّص له", self.customer_label)

        self.expiry_label = QLabel("—")
        form.addRow("تاريخ الانتهاء", self.expiry_label)

        self.key_input = QPlainTextEdit()
        self.key_input.setPlaceholderText("الصق مفتاح التفعيل (يبدأ بـ PD1.) هنا")
        self.key_input.setMaximumHeight(96)
        form.addRow("مفتاح التفعيل", self.key_input)
        layout.addLayout(form)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        self.activate_button = primary_button("تفعيل")
        self.activate_button.clicked.connect(self._activate)
        self.close_button = ghost_button("إغلاق")
        self.close_button.clicked.connect(self.reject)
        buttons.addWidget(self.activate_button)
        buttons.addWidget(self.close_button)
        layout.addLayout(buttons)

        self._refresh()

    def _refresh(self) -> None:
        state = self._licensing.status()
        color = SUCCESS if state.status is LicenseStatus.VALID else WARNING
        if state.status in (
            LicenseStatus.EXPIRED,
            LicenseStatus.INVALID,
            LicenseStatus.MACHINE_MISMATCH,
        ):
            color = DANGER
        self.status_label.setText(state.message_ar)
        self.status_label.setStyleSheet(f"color: {color}; font-weight: 600; font-size: 13px;")
        self.customer_label.setText(state.customer or "نسخة تجريبية")
        self.expiry_label.setText(state.expires_at or "دائم")

    def _copy_machine_id(self) -> None:
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(self._licensing.machine_id)
        info(self, "الترخيص", "تم نسخ بصمة الجهاز.")

    def _activate(self) -> None:
        key_text = self.key_input.toPlainText().strip()
        if not key_text:
            warning(self, "الترخيص", "أدخل مفتاح التفعيل أولًا.")
            return
        try:
            state = self._licensing.activate(key_text, actor=self._actor)
        except AppError as exc:
            warning(self, "فشل التفعيل", str(exc))
            return
        self._refresh()
        info(self, "تم التفعيل", state.message_ar)
        self.accept()


__all__ = ["LicenseDialog"]
