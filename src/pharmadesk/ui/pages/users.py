"""Users, roles and permissions, and the signed-in user's password."""

from __future__ import annotations

from PySide6.QtWidgets import (
    QComboBox,
    QFormLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QTableWidget,
    QTabWidget,
    QWidget,
)

from pharmadesk.application.dto import UserRow
from pharmadesk.application.permissions import ADMIN_USERS, Actor
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.ui.pages.base import BasePage
from pharmadesk.ui.responsive import make_flow_bar, set_expanding
from pharmadesk.ui.widgets import (
    Card,
    FormDialog,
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
    selected_id,
    warning,
)


class UserDialog(FormDialog):
    def __init__(self, container: AppContainer, parent: QWidget | None = None) -> None:
        super().__init__("مستخدم جديد", parent)
        self.container = container
        self.saved = False
        form = QFormLayout()
        self.full_name = QLineEdit()
        self.username = QLineEdit()
        self.password = QLineEdit()
        self.password.setEchoMode(QLineEdit.EchoMode.Password)
        self.role = QComboBox()
        ok, roles = attempt_value(self, container.auth.roles)
        if ok and roles:
            for code, name in roles:
                self.role.addItem(name, code)
        form.addRow("الاسم الكامل *", self.full_name)
        form.addRow("اسم الدخول *", self.username)
        form.addRow("كلمة المرور *", self.password)
        form.addRow("الدور", self.role)
        hint = QLabel("كلمة المرور 8 محارف على الأقل، وليست أرقامًا فقط.")
        hint.setObjectName("Muted")
        form.addRow("", hint)
        self.form_host.addLayout(form)
        self.full_name.setFocus()

    def on_accept(self) -> None:
        if not self.full_name.text().strip() or not self.username.text().strip():
            warning(self, "مستخدم جديد", "الاسم الكامل واسم الدخول مطلوبان")
            return
        role_code = self.role.currentData()
        if not isinstance(role_code, str):
            warning(self, "مستخدم جديد", "اختر دورًا للمستخدم")
            return
        ok = attempt(
            self,
            lambda: self.container.auth.create_user(
                self.container.require_actor(),
                username=self.username.text(),
                full_name=self.full_name.text(),
                password=self.password.text(),
                role_code=role_code,
            ),
        )
        if ok:
            self.saved = True
            self.accept()


class ResetPasswordDialog(FormDialog):
    def __init__(
        self, container: AppContainer, user: UserRow, parent: QWidget | None = None
    ) -> None:
        super().__init__(f"إعادة تعيين كلمة المرور — {user.username}", parent)
        self.container = container
        self.user = user
        form = QFormLayout()
        form.addRow("المستخدم", QLabel(f"{user.full_name} ({user.username})"))
        self.password = QLineEdit()
        self.password.setEchoMode(QLineEdit.EchoMode.Password)
        self.confirm_password = QLineEdit()
        self.confirm_password.setEchoMode(QLineEdit.EchoMode.Password)
        form.addRow("كلمة المرور الجديدة", self.password)
        form.addRow("تأكيد كلمة المرور", self.confirm_password)
        self.form_host.addLayout(form)
        self.password.setFocus()

    def on_accept(self) -> None:
        if self.password.text() != self.confirm_password.text():
            warning(self, "كلمة المرور", "كلمتا المرور غير متطابقتين")
            return
        ok = attempt(
            self,
            lambda: self.container.auth.reset_password(
                self.container.require_actor(), self.user.id, self.password.text()
            ),
        )
        if ok:
            info(
                self,
                "إعادة التعيين",
                "تم تعيين كلمة مرور جديدة. سيُطلب من المستخدم تغييرها عند أول دخول.",
            )
            self.accept()


class ChangeOwnPasswordDialog(FormDialog):
    def __init__(self, container: AppContainer, parent: QWidget | None = None) -> None:
        super().__init__("تغيير كلمة المرور", parent)
        self.container = container
        form = QFormLayout()
        self.old = QLineEdit()
        self.old.setEchoMode(QLineEdit.EchoMode.Password)
        self.new = QLineEdit()
        self.new.setEchoMode(QLineEdit.EchoMode.Password)
        self.repeat = QLineEdit()
        self.repeat.setEchoMode(QLineEdit.EchoMode.Password)
        form.addRow("كلمة المرور الحالية", self.old)
        form.addRow("كلمة المرور الجديدة", self.new)
        form.addRow("تأكيد كلمة المرور الجديدة", self.repeat)
        self.form_host.addLayout(form)
        self.old.setFocus()

    def on_accept(self) -> None:
        if self.new.text() != self.repeat.text():
            warning(self, "كلمة المرور", "كلمتا المرور الجديدتان غير متطابقتين")
            return
        ok, updated = attempt_value(
            self,
            lambda: self.container.auth.change_own_password(
                self.container.require_actor(), self.old.text(), self.new.text()
            ),
        )
        if ok and isinstance(updated, Actor):
            self.container.actor = updated
            info(self, "كلمة المرور", "تم تغيير كلمة المرور بنجاح.")
            self.accept()


class UsersPage(BasePage):
    def __init__(self, container: AppContainer, parent: QWidget | None = None) -> None:
        super().__init__(container, parent)
        self._rows: list[UserRow] = []
        header = PageHeader("المستخدمون والصلاحيات", "إدارة الحسابات والأدوار وكلمات المرور")
        self.add_button = primary_button("مستخدم جديد")
        self.add_button.clicked.connect(self._add)
        self.password_button = ghost_button("إعادة تعيين كلمة المرور")
        self.password_button.clicked.connect(self._reset_password)
        self.toggle_button = danger_button("تعطيل / تنشيط")
        self.toggle_button.clicked.connect(self._toggle_active)
        self.own_password_button = ghost_button("تغيير كلمة مروري")
        self.own_password_button.clicked.connect(self._change_own_password)
        self.refresh_button = ghost_button("تحديث")
        self.refresh_button.clicked.connect(self.refresh)
        for button in (
            self.add_button,
            self.password_button,
            self.toggle_button,
            self.own_password_button,
            self.refresh_button,
        ):
            header.add_action(button)
        self.root.addWidget(header)

        self.tabs = QTabWidget()
        users_card = Card()
        users_card.body.addWidget(SectionTitle("حسابات المستخدمين"))
        self.table = QTableWidget()
        configure_table(
            self.table,
            ["اسم الدخول", "الاسم الكامل", "الدور", "الحالة", "آخر دخول"],
            stretch=(1,),
        )
        self.table.doubleClicked.connect(lambda _index: self._reset_password())
        users_card.body.addWidget(self.table)
        self.tabs.addTab(users_card, "المستخدمون")

        roles_card = Card()
        roles_card.body.addWidget(SectionTitle("الأدوار والصلاحيات"))
        role_row = make_flow_bar()
        role_row.addWidget(QLabel("الدور"))
        self.role_combo = QComboBox()
        self.role_combo.setMinimumWidth(220)
        set_expanding(self.role_combo)
        ok, roles = attempt_value(self, container.auth.roles)
        if ok and roles:
            for code, name in roles:
                self.role_combo.addItem(name, code)
        self.role_combo.currentIndexChanged.connect(lambda _index: self._load_permissions())
        role_row.addWidget(self.role_combo, 1)
        roles_card.body.addWidget(role_row)
        self.permissions_table = QTableWidget()
        configure_table(self.permissions_table, ["الصلاحية", "الوصف"], stretch=(1,))
        roles_card.body.addWidget(self.permissions_table)
        self.tabs.addTab(roles_card, "الأدوار")
        self.root.addWidget(self.tabs, 1)

        can_admin = self.actor.can(ADMIN_USERS)
        self.add_button.setVisible(can_admin)
        self.password_button.setVisible(can_admin)
        self.toggle_button.setVisible(can_admin)

    def refresh(self) -> None:
        if not self.actor.can(ADMIN_USERS):
            fill_table(self.table, [])
            self._load_permissions()
            return
        ok, users = attempt_value(self, lambda: self.container.auth.list_users(self.actor))
        if not ok or users is None:
            return
        self._rows = list(users)
        fill_table(
            self.table,
            [
                [
                    user.username,
                    user.full_name,
                    user.role_name,
                    "نشط" if user.is_active else "معطّل",
                    user.last_login_at or "—",
                ]
                for user in users
            ],
            row_ids=[user.id for user in users],
        )
        self._load_permissions()

    def _selected(self) -> UserRow | None:
        user_id = selected_id(self.table)
        if user_id is None:
            warning(self, "المستخدمون", "اختر مستخدمًا من القائمة")
            return None
        return next((user for user in self._rows if user.id == user_id), None)

    def _load_permissions(self) -> None:
        role_code = self.role_combo.currentData()
        if not isinstance(role_code, str):
            fill_table(self.permissions_table, [])
            return
        ok, permissions = attempt_value(
            self,
            lambda: self.container.auth.list_permissions_for_role(role_code, actor=self.actor),
        )
        labels = self.container.auth.permission_labels()
        if not ok or permissions is None:
            return
        fill_table(
            self.permissions_table,
            [[code, labels.get(code, "")] for code in sorted(permissions)],
        )

    def _add(self) -> None:
        if UserDialog(self.container, self).exec():
            self.refresh()

    def _reset_password(self) -> None:
        user = self._selected()
        if user is None:
            return
        if ResetPasswordDialog(self.container, user, self).exec():
            self.refresh()

    def _toggle_active(self) -> None:
        user = self._selected()
        if user is None:
            return
        action = "تعطيل" if user.is_active else "تنشيط"
        if not confirm(self, f"{action} المستخدم", f"هل تريد {action} حساب {user.username}؟"):
            return
        reason, accepted = QInputDialog.getText(
            self, f"{action} المستخدم", f"اكتب سبب {action} الحساب (للتدقيق):"
        )
        if not accepted or not reason.strip():
            return
        ok = attempt(
            self,
            lambda: self.container.auth.set_active(
                self.container.require_actor(), user.id, not user.is_active, reason
            ),
        )
        if ok:
            self.refresh()

    def _change_own_password(self) -> None:
        ChangeOwnPasswordDialog(self.container, self).exec()


__all__ = ["UsersPage"]
