"""Login and first-run administrator creation."""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QShowEvent
from PySide6.QtWidgets import (
    QDialog,
    QFormLayout,
    QFrame,
    QLabel,
    QLineEdit,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from pharmadesk.application.licensing import LicenseStatus
from pharmadesk.application.permissions import Actor
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.ui.license_dialog import LicenseDialog
from pharmadesk.ui.responsive import apply_responsive_fields, apply_responsive_forms, fit_dialog
from pharmadesk.ui.widgets import (
    attempt_value,
    ghost_button,
    info,
    primary_button,
)


class LoginDialog(QDialog):
    """Authenticate a user or create the first administrator."""

    def __init__(self, container: AppContainer, parent: QDialog | None = None) -> None:
        super().__init__(parent)
        self.container = container
        self.actor: Actor | None = None
        self.first_run = container.is_first_run()
        self.setWindowTitle("MS PharmaDesk — تسجيل الدخول")
        self.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
        self.setMinimumWidth(380)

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

        root = QVBoxLayout(content)
        root.setContentsMargins(28, 24, 28, 24)
        root.setSpacing(14)

        brand = QLabel("MS PharmaDesk")
        brand.setObjectName("PageTitle")
        brand.setAlignment(Qt.AlignmentFlag.AlignCenter)
        subtitle = QLabel(
            "إنشاء حساب المدير الأول" if self.first_run else "أدخل بيانات الدخول للمتابعة"
        )
        subtitle.setObjectName("PageSubtitle")
        subtitle.setAlignment(Qt.AlignmentFlag.AlignCenter)
        subtitle.setWordWrap(True)
        root.addWidget(brand)
        root.addWidget(subtitle)

        form = QFormLayout()
        form.setSpacing(10)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        self.full_name = QLineEdit()
        self.full_name.setPlaceholderText("الاسم الكامل")
        self.username = QLineEdit()
        self.username.setPlaceholderText("اسم المستخدم")
        self.password = QLineEdit()
        self.password.setEchoMode(QLineEdit.EchoMode.Password)
        self.password.setPlaceholderText("كلمة المرور")
        self.confirm = QLineEdit()
        self.confirm.setEchoMode(QLineEdit.EchoMode.Password)
        self.confirm.setPlaceholderText("تأكيد كلمة المرور")
        if self.first_run:
            form.addRow("الاسم الكامل", self.full_name)
        form.addRow("اسم المستخدم", self.username)
        form.addRow("كلمة المرور", self.password)
        if self.first_run:
            form.addRow("تأكيد كلمة المرور", self.confirm)
        root.addLayout(form)

        self.error = QLabel("")
        self.error.setObjectName("DangerText")
        self.error.setWordWrap(True)
        self.error.setVisible(False)
        root.addWidget(self.error)

        self.submit = primary_button("إنشاء الحساب" if self.first_run else "دخول")
        self.submit.setMinimumHeight(38)
        self.submit.clicked.connect(self._submit)
        root.addWidget(self.submit)

        self.license_label = QLabel("")
        self.license_label.setObjectName("Muted")
        self.license_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.license_label.setWordWrap(True)
        root.addWidget(self.license_label)

        self.license_button = ghost_button("الترخيص والتفعيل")
        self.license_button.clicked.connect(self._open_license_dialog)
        root.addWidget(self.license_button)
        self._refresh_license_banner()

        self.password.returnPressed.connect(self._submit)
        self.confirm.returnPressed.connect(self._submit)
        self.username.setFocus()
        self._responsive_fitted = False

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        if not self._responsive_fitted:
            apply_responsive_fields(self)
            apply_responsive_forms(self)
            fit_dialog(self, preferred=self.sizeHint())
            self._responsive_fitted = True

    def _refresh_license_banner(self) -> None:
        state = self.container.licensing.status()
        self.license_label.setText(state.message_ar)
        if state.status is LicenseStatus.VALID:
            self.license_label.setObjectName("SuccessText")
        elif state.status is LicenseStatus.TRIAL:
            self.license_label.setObjectName("Muted")
        else:
            self.license_label.setObjectName("DangerText")
        style = self.license_label.style()
        if style is not None:
            style.unpolish(self.license_label)
            style.polish(self.license_label)

    def _open_license_dialog(self) -> None:
        dialog = LicenseDialog(self.container.licensing, actor=self.container.actor, parent=self)
        dialog.exec()
        self._refresh_license_banner()

    def _submit(self) -> None:
        self.error.setVisible(False)
        lic = self.container.licensing.status()
        if not lic.is_allowed:
            self._fail(lic.message_ar)
            self._open_license_dialog()
            if not self.container.licensing.status().is_allowed:
                return
            self.error.setVisible(False)
        username = self.username.text().strip()
        password = self.password.text()
        if not username or not password:
            self._fail("اسم المستخدم وكلمة المرور مطلوبان")
            return
        if self.first_run:
            full_name = self.full_name.text().strip()
            if not full_name:
                self._fail("الاسم الكامل مطلوب")
                return
            if password != self.confirm.text():
                self._fail("كلمتا المرور غير متطابقتين")
                return
            ok, actor = attempt_value(
                self,
                lambda: self.container.create_initial_admin(
                    full_name=full_name, username=username, password=password
                ),
            )
            if not ok or actor is None:
                return
            self.actor = actor
            info(
                self,
                "تم إنشاء الحساب",
                "تم إنشاء حساب المدير بنجاح. مرحبًا بك في MS PharmaDesk.",
            )
            self.accept()
            return
        ok, actor = attempt_value(self, lambda: self.container.login(username, password))
        if not ok or actor is None:
            return
        self.actor = actor
        if actor.must_change_password:
            self._force_password_change()
            return
        self.accept()

    def _force_password_change(self) -> None:
        from pharmadesk.ui.pages.users import ChangeOwnPasswordDialog

        self.error.setText("هذا الحساب يستخدم كلمة مرور مؤقتة. يجب تغييرها قبل الدخول.")
        self.error.setVisible(True)
        while True:
            dialog = ChangeOwnPasswordDialog(self.container, self)
            if not dialog.exec():
                self.container.logout()
                self.actor = None
                self._fail("لم يتم تغيير كلمة المرور المؤقتة، لذلك لم يُفتح النظام.")
                return
            current = self.container.actor
            if current is not None and not current.must_change_password:
                self.actor = current
                self.accept()
                return

    def _fail(self, message: str) -> None:
        self.error.setText(message)
        self.error.setVisible(True)


__all__ = ["LoginDialog"]
