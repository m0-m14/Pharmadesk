"""Excel/CSV product import: choose a file, review a staged preview, then commit."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtWidgets import (
    QComboBox,
    QFileDialog,
    QLabel,
    QTableWidget,
    QWidget,
)

from pharmadesk.application.dto import ImportPreview, ImportRowResult
from pharmadesk.application.permissions import IMPORT_COMMIT
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.ui.formatting import status_text
from pharmadesk.ui.pages.base import BasePage
from pharmadesk.ui.responsive import make_flow_bar, set_expanding
from pharmadesk.ui.widgets import (
    Card,
    PageHeader,
    SectionTitle,
    attempt,
    attempt_value,
    configure_table,
    fill_table,
    ghost_button,
    info,
    primary_button,
    warning,
)

_STATUS_TEXT = {
    "valid": "صالح",
    "error": "خطأ",
    "duplicate": "مكرر",
    "staged": "جاهز",
    "created": "أُنشئ",
    "updated": "حُدّث",
    "skipped": "تم تخطيه",
}


class ImportPage(BasePage):
    def __init__(self, container: AppContainer, parent: QWidget | None = None) -> None:
        super().__init__(container, parent)
        self._job_id: int | None = None
        self._preview: ImportPreview | None = None
        self._committed = False
        header = PageHeader("استيراد الأصناف من Excel", "مراجعة ثم اعتماد — لا كتابة قبل التأكيد")
        self.choose_button = primary_button("اختيار ملف")
        self.choose_button.clicked.connect(self._choose_file)
        self.commit_button = primary_button("اعتماد الاستيراد")
        self.commit_button.clicked.connect(self._commit)
        self.errors_button = ghost_button("تصدير تقرير الأخطاء")
        self.errors_button.clicked.connect(self._export_errors)
        self.refresh_button = ghost_button("تحديث السجل")
        self.refresh_button.clicked.connect(self.refresh)
        for button in (
            self.choose_button,
            self.commit_button,
            self.errors_button,
            self.refresh_button,
        ):
            header.add_action(button)
        self.root.addWidget(header)

        options = Card()
        row = make_flow_bar()
        row.addWidget(QLabel("سياسة التعارض"))
        self.policy = QComboBox()
        self.policy.addItem("تخطي الموجود", "skip")
        self.policy.addItem("تحديث الحقول الآمنة فقط", "update_safe_fields")
        self.policy.addItem("إيقاف عند أول تعارض", "fail")
        row.addWidget(self.policy)
        row.addStretch(1)
        self.file_label = QLabel("لم يتم اختيار ملف")
        self.file_label.setObjectName("Muted")
        self.file_label.setWordWrap(True)
        set_expanding(self.file_label)
        row.addWidget(self.file_label)
        options.body.addWidget(row)
        hint = QLabel(
            "الأعمدة المطلوبة: الاسم العربي. أعمدة اختيارية جديدة: طريق الاستخدام، حجم العبوة، "
            "رمز ATC، رقم التسجيل، ظروف التخزين، المواد الفعالة، باركودات إضافية، "
            "عدد الشرائط بالعلبة، عدد الأقراص بالعلبة. "
            "المواد الفعالة تُكتب: «باراسيتامول 500 mg; كافيين 65 mg». "
            "الباركودات الإضافية تفصلها فاصلة منقوطة. يدعم النظام .xlsx و .csv بحد أقصى "
            "20,000 صف، ولا يُعتمد الملف نفسه مرتين بعد استيراده. "
            "سياسة «تحديث الحقول الآمنة» لا تعدّل المواد الفعالة ولا تضيف باركودات."
        )
        hint.setObjectName("Muted")
        hint.setWordWrap(True)
        options.body.addWidget(hint)
        self.root.addWidget(options)

        summary_row = make_flow_bar()
        self.valid_label = QLabel("صالح: 0")
        self.error_label = QLabel("أخطاء: 0")
        self.duplicate_label = QLabel("مكرر: 0")
        for label in (self.valid_label, self.error_label, self.duplicate_label):
            label.setObjectName("StatValue")
            summary_row.addWidget(label)
        summary_row.addStretch(1)
        self.root.addWidget(summary_row)

        card = Card()
        card.body.addWidget(SectionTitle("معاينة الصفوف"))
        self.table = QTableWidget()
        configure_table(
            self.table,
            ["الصف", "الحالة", "الصنف", "الباركود", "الإجراء", "الرسالة"],
            stretch=(5,),
        )
        card.body.addWidget(self.table)
        self.root.addWidget(card, 1)

        jobs_card = Card()
        jobs_card.body.addWidget(SectionTitle("مهام الاستيراد السابقة"))
        self.jobs = QTableWidget()
        configure_table(self.jobs, ["المهمة", "الملف", "الحالة", "التاريخ", "الإجماليات"])
        jobs_card.body.addWidget(self.jobs)
        self.root.addWidget(jobs_card, 1)

        can_import = self.actor.can(IMPORT_COMMIT)
        self.choose_button.setVisible(can_import)
        self.commit_button.setVisible(can_import)
        self.commit_button.setEnabled(False)
        self.refresh()

    def refresh(self) -> None:
        if self._preview is None:
            self._apply_preview()
        ok, jobs = attempt_value(
            self, lambda: self.container.importer.list_jobs(actor=self.actor, limit=30)
        )
        if not ok or jobs is None:
            return
        fill_table(
            self.jobs,
            [[str(job[0]), job[1], status_text(job[2]), job[3][:19], job[4]] for job in jobs],
        )

    def _choose_file(self) -> None:
        target, _filter = QFileDialog.getOpenFileName(
            self,
            "اختيار ملف الأصناف",
            str(self.container.paths.exports),
            "Excel أو CSV (*.xlsx *.csv)",
        )
        if not target:
            return
        path = Path(target)
        self.file_label.setText(path.name)
        ok, preview = attempt_value(
            self,
            lambda: self.container.importer.stage(
                self.container.require_actor(),
                path,
                conflict_policy=str(self.policy.currentData()),
            ),
        )
        if not ok or not isinstance(preview, ImportPreview):
            return
        self._preview = preview
        self._job_id = preview.job_id
        self._committed = preview.created_count > 0
        self._apply_preview()
        self.refresh()

    def _apply_preview(self) -> None:
        preview = self._preview
        if preview is None:
            fill_table(self.table, [])
            self.valid_label.setText("صالح: 0")
            self.error_label.setText("أخطاء: 0")
            self.duplicate_label.setText("مكرر: 0")
            self.commit_button.setEnabled(False)
            return
        fill_table(
            self.table,
            [self._row(row) for row in preview.rows],
        )
        self.valid_label.setText(f"صالح: {preview.valid_count}")
        self.error_label.setText(f"أخطاء: {preview.error_count}")
        self.duplicate_label.setText(f"مكرر: {preview.duplicate_count}")
        if preview.created_count:
            self.valid_label.setText(f"صالح: {preview.valid_count} — أُنشئ: {preview.created_count}")
        self.commit_button.setEnabled(
            self.actor.can(IMPORT_COMMIT) and not self._committed and preview.valid_count > 0
        )

    @staticmethod
    def _row(row: ImportRowResult) -> list[str]:
        return [
            str(row.row_no),
            _STATUS_TEXT.get(row.status, row.status),
            row.name_ar,
            row.barcode,
            _STATUS_TEXT.get(row.action, row.action),
            row.message,
        ]

    def _commit(self) -> None:
        if self._job_id is None:
            warning(self, "الاستيراد", "اختر ملفًا وراجعه أولًا")
            return
        if self._committed:
            warning(self, "الاستيراد", "تم اعتماد هذا الملف بالفعل")
            return
        ok, preview = attempt_value(
            self,
            lambda: self.container.importer.commit(
                self.container.require_actor(), self._job_id or 0
            ),
        )
        if not ok or not isinstance(preview, ImportPreview):
            return
        self._preview = preview
        self._committed = True
        self._apply_preview()
        self.refresh()
        info(
            self,
            "اعتماد الاستيراد",
            f"تم استيراد {preview.created_count} صنفًا. "
            f"الأخطاء: {preview.error_count} — المكرر: {preview.duplicate_count}.",
        )

    def _export_errors(self) -> None:
        if self._job_id is None:
            warning(self, "تقرير الأخطاء", "لا توجد مهمة استيراد محددة")
            return
        target, _filter = QFileDialog.getSaveFileName(
            self,
            "حفظ تقرير الأخطاء",
            str(self.container.paths.exports / f"import-errors-{self._job_id}.csv"),
            "CSV (*.csv)",
        )
        if not target:
            return
        path = Path(target)
        if path.suffix.lower() != ".csv":
            path = path.with_suffix(".csv")
        ok = attempt(
            self,
            lambda: self.container.importer.export_error_report(
                self.container.require_actor(), self._job_id or 0, path
            ),
        )
        if ok:
            info(self, "تقرير الأخطاء", f"تم حفظ التقرير في:\n{path}")


__all__ = ["ImportPage"]
