"""Backup and restore: verified snapshots, integrity checks and guarded restore."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QFormLayout,
    QLabel,
    QLineEdit,
    QSizePolicy,
    QTableWidget,
    QWidget,
)

from pharmadesk.application.backup_service import RESTORE_PHRASE, BackupInfo
from pharmadesk.application.permissions import ADMIN_BACKUP, ADMIN_RESTORE
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.ui.pages.base import BasePage
from pharmadesk.ui.theme import SUCCESS, WARNING
from pharmadesk.ui.widgets import (
    Card,
    FormDialog,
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
    selected_row,
    warning,
)


def _size_text(size_bytes: int) -> str:
    if size_bytes >= 1024 * 1024:
        return f"{size_bytes / (1024 * 1024):.1f} م.ب"
    return f"{max(1, size_bytes // 1024)} ك.ب"


class CreateBackupDialog(FormDialog):
    def __init__(self, container: AppContainer, parent: QWidget | None = None) -> None:
        super().__init__("إنشاء نسخة احتياطية", parent)
        self.container = container
        self.saved = False
        form = QFormLayout()
        self.note = QLineEdit()
        self.note.setPlaceholderText("ملاحظة اختيارية")
        form.addRow("ملاحظة", self.note)
        self.form_host.addLayout(form)
        note = QLabel(
            "تُنشأ النسخة داخل مجلد النسخ الاحتياطي، ثم تُعاد قراءتها والتحقق من بصمتها "
            "وسلامة قاعدة البيانات قبل اعتبارها ناجحة."
        )
        note.setWordWrap(True)
        note.setObjectName("Muted")
        self.form_host.addWidget(note)
        self.note.setFocus()

    def on_accept(self) -> None:
        ok = attempt(
            self,
            lambda: self.container.backup.create_backup(
                self.container.require_actor(), note=self.note.text().strip()
            ),
        )
        if ok:
            self.saved = True
            self.accept()


class RestoreDialog(FormDialog):
    def __init__(
        self, container: AppContainer, backup: BackupInfo, parent: QWidget | None = None
    ) -> None:
        super().__init__("استعادة نسخة احتياطية", parent)
        self.container = container
        self.backup = backup
        self.restored = False
        form = QFormLayout()
        # Backup identifiers are long unbroken ASCII strings; a read-only line
        # edit scrolls internally instead of forcing a horizontal scrollbar on
        # the whole dialog at narrow widths.
        self.file_name_edit = QLineEdit(backup.file_name)
        self.file_name_edit.setReadOnly(True)
        self.file_name_edit.setToolTip(backup.file_name)
        self.file_name_edit.setCursorPosition(0)
        form.addRow("النسخة", self.file_name_edit)
        self.created_at_edit = QLineEdit(backup.created_at)
        self.created_at_edit.setReadOnly(True)
        self.created_at_edit.setToolTip(backup.created_at)
        self.created_at_edit.setCursorPosition(0)
        form.addRow("تاريخها", self.created_at_edit)
        self.confirm = QLineEdit()
        self.confirm.setPlaceholderText(RESTORE_PHRASE)
        form.addRow(f"اكتب «{RESTORE_PHRASE}» للتأكيد", self.confirm)
        self.form_host.addLayout(form)
        note = QLabel(
            "ستُستبدل قاعدة البيانات الحالية بالكامل. تُنشأ نسخة تلقائية قبل الاستعادة، "
            "ثم يُطلب تسجيل الدخول من جديد."
        )
        note.setWordWrap(True)
        note.setObjectName("WarningText")
        self.form_host.addWidget(note)
        self.confirm.setFocus()

    def on_accept(self) -> None:
        if self.confirm.text().strip() != RESTORE_PHRASE:
            warning(self, "استعادة", f"اكتب كلمة التأكيد «{RESTORE_PHRASE}» كما هي")
            return
        ok = attempt(
            self,
            lambda: self.container.backup.restore_backup(
                self.container.require_actor(),
                self.backup.path,
                confirmation=self.confirm.text().strip(),
            ),
        )
        if ok:
            self.restored = True
            self.accept()


class BackupPage(BasePage):
    restore_completed = Signal()

    def __init__(self, container: AppContainer, parent: QWidget | None = None) -> None:
        super().__init__(container, parent)
        self._rows: list[BackupInfo] = []
        header = PageHeader("النسخ الاحتياطي والاستعادة", "نسخ موثقة وسلامة قاعدة البيانات")
        self.create_button = primary_button("إنشاء نسخة الآن")
        self.create_button.clicked.connect(self._create)
        self.verify_button = ghost_button("التحقق من النسخة")
        self.verify_button.clicked.connect(self._verify)
        self.external_button = ghost_button("نسخ لمجلد خارجي")
        self.external_button.clicked.connect(self._copy_external)
        self.retention_button = ghost_button("تطبيق الاحتفاظ")
        self.retention_button.clicked.connect(self._apply_retention)
        self.restore_button = danger_button("استعادة النسخة")
        self.restore_button.clicked.connect(self._restore)
        self.folder_button = ghost_button("فتح مجلد النسخ")
        self.folder_button.clicked.connect(self._open_folder)
        self.refresh_button = ghost_button("تحديث")
        self.refresh_button.clicked.connect(self.refresh)
        for button in (
            self.create_button,
            self.verify_button,
            self.external_button,
            self.retention_button,
            self.restore_button,
            self.folder_button,
            self.refresh_button,
        ):
            header.add_action(button)
        self.root.addWidget(header)

        self.health_label = QLabel("")
        self.health_label.setWordWrap(True)
        self.root.addWidget(self.health_label)

        self.path_label = QLabel(str(container.paths.backups))
        self.path_label.setObjectName("Muted")
        self.path_label.setWordWrap(True)
        # A long workspace path must wrap instead of forcing a horizontal scrollbar.
        self.path_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.root.addWidget(self.path_label)

        card = Card()
        card.body.addWidget(SectionTitle("النسخ المتاحة"))
        self.table = QTableWidget()
        configure_table(
            self.table,
            ["الملف", "التاريخ", "النوع", "الحجم", "إصدار المخطط", "إصدار البرنامج", "الحالة"],
            stretch=(0,),
        )
        self.table.doubleClicked.connect(lambda _index: self._verify())
        card.body.addWidget(self.table)
        self.root.addWidget(card, 1)

        self.note_label = QLabel(
            "النسخ تُحفظ داخل مجلد المشروع فقط، والاستعادة تتطلب كتابة كلمة التأكيد."
        )
        self.note_label.setObjectName("Muted")
        self.note_label.setWordWrap(True)
        self.root.addWidget(self.note_label)

        can_backup = self.actor.can(ADMIN_BACKUP)
        self.create_button.setVisible(can_backup)
        self.external_button.setVisible(can_backup)
        self.retention_button.setVisible(can_backup)
        self.restore_button.setVisible(self.actor.can(ADMIN_RESTORE))

    def refresh(self) -> None:
        ok_health, health = attempt_value(
            self, lambda: self.container.backup.health_status(self.actor)
        )
        if ok_health and health is not None:
            overdue = health.local_overdue or health.external_overdue
            color = WARNING if overdue else SUCCESS
            self.health_label.setText(health.message_ar)
            self.health_label.setStyleSheet(f"color: {color}; font-weight: 600;")
        else:
            self.health_label.setText("")
        ok, backups = attempt_value(self, lambda: self.container.backup.list_backups(self.actor))
        if not ok or backups is None:
            fill_table(self.table, [])
            return
        self._rows = list(backups)
        fill_table(
            self.table,
            [
                [
                    backup.file_name,
                    backup.created_at[:19].replace("T", " "),
                    backup.kind,
                    _size_text(backup.size_bytes),
                    str(backup.schema_version),
                    backup.app_version,
                    "سليمة" if backup.verified else "غير موثقة",
                ]
                for backup in backups
            ],
            row_ids=list(range(len(backups))),
        )

    def _selected(self) -> BackupInfo | None:
        row = selected_row(self.table)
        if row is None or row >= len(self._rows):
            warning(self, "النسخ الاحتياطي", "اختر نسخة من القائمة")
            return None
        return self._rows[row]

    def _create(self) -> None:
        if CreateBackupDialog(self.container, self).exec():
            self.refresh()
            ext_dir = self.container.settings.get_str("backup.external_dir").strip()
            if ext_dir and self._rows:
                ok, dest = attempt_value(
                    self,
                    lambda: self.container.backup.copy_to_external(
                        self.actor, self._rows[0].path, external_dir=ext_dir
                    ),
                )
                self.refresh()
                if ok and dest is not None:
                    info(
                        self,
                        "النسخ الاحتياطي",
                        f"تم إنشاء النسخة والتحقق منها ونسخها إلى:\n{dest}",
                    )
                    return
                warning(
                    self,
                    "نسخة خارجية",
                    "حُفظت النسخة المحلية بنجاح، لكن تعذر النسخ إلى المجلد الخارجي.",
                )
                return
            info(self, "النسخ الاحتياطي", "تم إنشاء النسخة والتحقق منها بنجاح.")

    def _copy_external(self) -> None:
        backup = self._selected()
        if backup is None:
            return
        ok, dest = attempt_value(
            self, lambda: self.container.backup.copy_to_external(self.actor, backup.path)
        )
        if ok and dest is not None:
            self.refresh()
            info(self, "النسخة الخارجية", f"تم نسخ الملف والتحقق من بصمته إلى:\n{dest}")

    def _apply_retention(self) -> None:
        ok, report = attempt_value(self, lambda: self.container.backup.apply_retention(self.actor))
        if not ok or report is None:
            return
        self.refresh()
        if report.blocked_reason:
            warning(self, "سياسة الاحتفاظ", report.blocked_reason)
            return
        info(
            self,
            "سياسة الاحتفاظ",
            f"تم الإبقاء على {report.kept} نسخة وحذف {len(report.deleted)} نسخة قديمة.",
        )

    def _verify(self) -> None:
        backup = self._selected()
        if backup is None:
            return
        ok, result = attempt_value(
            self, lambda: self.container.backup.verify_backup(backup.path, actor=self.actor)
        )
        if not ok or result is None:
            return
        valid, message = result
        if valid:
            info(self, "التحقق من النسخة", message)
        else:
            warning(self, "التحقق من النسخة", message)

    def _restore(self) -> None:
        backup = self._selected()
        if backup is None:
            return
        dialog = RestoreDialog(self.container, backup, self)
        if not dialog.exec() or not dialog.restored:
            return
        info(
            self,
            "تمت الاستعادة",
            "تمت استعادة قاعدة البيانات بنجاح. سيُطلب تسجيل الدخول من جديد.",
        )
        self.restore_completed.emit()

    def _open_folder(self) -> None:
        path = Path(self.container.paths.backups)
        if not path.exists():
            warning(self, "مجلد النسخ", "مجلد النسخ الاحتياطي غير موجود بعد")
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))


__all__ = ["BackupPage"]
