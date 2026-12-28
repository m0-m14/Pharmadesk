"""Audit trail: append-only entries, hash-chain verification and limits."""

from __future__ import annotations

from PySide6.QtWidgets import QLabel, QTableWidget, QWidget

from pharmadesk.application.dto import AuditRow
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.ui.pages.base import BasePage
from pharmadesk.ui.widgets import (
    Card,
    PageHeader,
    SectionTitle,
    attempt_value,
    configure_table,
    fill_table,
    ghost_button,
    info,
    primary_button,
    warning,
)


class AuditPage(BasePage):
    def __init__(self, container: AppContainer, parent: QWidget | None = None) -> None:
        super().__init__(container, parent)
        header = PageHeader("سجل التدقيق", "سلسلة تجزئة تمنع التعديل الصامت وتُتحقق عند البدء")
        self.verify_button = primary_button("تحقق من السلسلة")
        self.verify_button.clicked.connect(self._verify)
        self.refresh_button = ghost_button("تحديث")
        self.refresh_button.clicked.connect(self.refresh)
        header.add_action(self.verify_button)
        header.add_action(self.refresh_button)
        self.root.addWidget(header)

        self.status = QLabel("")
        self.status.setWordWrap(True)
        self.root.addWidget(self.status)

        card = Card()
        card.body.addWidget(SectionTitle("أحدث 300 عملية"))
        self.table = QTableWidget()
        configure_table(
            self.table,
            ["#", "الوقت", "المستخدم", "الإجراء", "النوع", "المرجع", "السبب"],
            stretch=(6,),
        )
        card.body.addWidget(self.table)
        self.root.addWidget(card, 1)

        note = QLabel(
            "الحماية داخل SQLite تمنع UPDATE/DELETE عبر التطبيق أو أي اتصال عادي، "
            "لكن من يملك ملف قاعدة البيانات مباشرة يمكنه إسقاط القيود أو إعادة كتابة الملف. "
            "لذلك تُتحقق سلسلة التجزئة عند كل بدء وعند فتح هذه الشاشة، ويجب الاحتفاظ "
            "بنسخ احتياطية دورية خارج الجهاز لكشف أي عبث خارجي."
        )
        note.setWordWrap(True)
        note.setObjectName("Muted")
        self.root.addWidget(note)

    def refresh(self) -> None:
        ok, rows = attempt_value(self, lambda: self.container.audit.entries(self.actor))
        if not ok or rows is None:
            fill_table(self.table, [])
            return
        fill_table(
            self.table,
            [
                [
                    str(row.id),
                    row.ts[:19].replace("T", " "),
                    row.username,
                    row.action,
                    row.entity_type,
                    row.entity_uid,
                    row.reason,
                ]
                for row in rows
                if isinstance(row, AuditRow)
            ],
        )
        self._show_status(self.container.audit_chain_ok, self.container.audit_chain_message)

    def _verify(self) -> None:
        ok, result = attempt_value(self, lambda: self.container.audit.verify(self.actor))
        if not ok or result is None:
            return
        valid, message = result
        self.container.audit_chain_ok = valid
        self.container.audit_chain_message = message
        self._show_status(valid, message)
        (info if valid else warning)(self, "سجل التدقيق", message)

    def _show_status(self, valid: bool, message: str) -> None:
        if valid:
            self.status.setText("سلسلة التدقيق سليمة عند آخر تحقق.")
            self.status.setObjectName("SuccessText")
        else:
            self.status.setText(f"تحذير: {message}. راجع النسخ الاحتياطية قبل المتابعة.")
            self.status.setObjectName("DangerText")
        self.status.style().unpolish(self.status)
        self.status.style().polish(self.status)


__all__ = ["AuditPage"]
