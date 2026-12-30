"""Offline license status and activation dialog (OD-25)."""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QShowEvent
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFormLayout,
    QFrame,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from pharmadesk.application.errors import AppError
from pharmadesk.application.licensing import LicenseService, LicenseStatus
from pharmadesk.application.permissions import Actor
from pharmadesk.ui.responsive import (
    apply_responsive_fields,
    apply_responsive_forms,
    fit_dialog,
    make_flow_bar,
    set_expanding,
)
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
        self.setMinimumWidth(380)
        self.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
        self._responsive_fitted = False

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        content = QWidget()
        scroll.setWidget(content)
        outer.addWidget(scroll)

        layout = QVBoxLayout(content)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(12)

        self.status_label = QLabel()
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)

        form = QFormLayout()
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        mid_row = make_flow_bar()
        self.machine_id_edit = QLineEdit(self._licensing.machine_id)
        self.machine_id_edit.setReadOnly(True)
        self.machine_id_edit.setMinimumWidth(180)
        set_expanding(self.machine_id_edit)
        copy_btn = ghost_button("نسخ البصمة")
        copy_btn.clicked.connect(self._copy_machine_id)
        mid_row.addWidget(self.machine_id_edit, 1)
        mid_row.addWidget(copy_btn)
        form.addRow("بصمة هذا الجهاز", mid_row)

        self.customer_label = QLabel("—")
        self.customer_label.setWordWrap(True)
        form.addRow("العميل المرخّص له", self.customer_label)

        self.expiry_label = QLabel("—")
        self.expiry_label.setWordWrap(True)
        form.addRow("تاريخ الانتهاء", self.expiry_label)

        self.key_input = QPlainTextEdit()
        self.key_input.setPlaceholderText("الصق مفتاح التفعيل (يبدأ بـ PD1.) هنا")
        self.key_input.setMaximumHeight(96)
        form.addRow("مفتاح التفعيل", self.key_input)
        layout.addLayout(form)

        buttons = make_flow_bar()
        buttons.addStretch(1)
        self.activate_button = primary_button("تفعيل")
        self.activate_button.clicked.connect(self._activate)
        self.close_button = ghost_button("إغلاق")
        self.close_button.clicked.connect(self.reject)
        buttons.addWidget(self.activate_button)
        buttons.addWidget(self.close_button)
        layout.addWidget(buttons)

        self._refresh()

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        if not self._responsive_fitted:
            apply_responsive_fields(self)
            apply_responsive_forms(self)
            fit_dialog(self)
            self._responsive_fitted = True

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
        self.status_label.setStyleSheet(f"color: {color}; font-weight: 600; font-size: 11pt;")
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
