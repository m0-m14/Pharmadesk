"""Dialogs for sharing the daily report and merging branch JSON summaries."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QApplication,
    QDialogButtonBox,
    QFileDialog,
    QLabel,
    QPlainTextEdit,
    QTableWidget,
    QWidget,
)

from pharmadesk.application.daily_report import (
    DailyReport,
    MergedBranchSummary,
    export_branch_summary_file,
    format_daily_report,
    format_merged_summary,
    merge_branch_summaries,
    parse_branch_summary_file,
    whatsapp_report_url,
)
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.domain.formatting import money_text
from pharmadesk.ui.responsive import make_flow_bar
from pharmadesk.ui.widgets import (
    FormDialog,
    SectionTitle,
    attempt,
    attempt_value,
    configure_table,
    fill_table,
    ghost_button,
    primary_button,
    warning,
)


class DailyReportDialog(FormDialog):
    """Preview and share today's management report."""

    def __init__(
        self,
        container: AppContainer,
        parent: QWidget | None = None,
        *,
        report: DailyReport | None = None,
    ) -> None:
        super().__init__("مشاركة التقرير اليومي", parent)
        self.container = container
        self.report: DailyReport | None = report
        if self.report is None:
            ok, loaded = attempt_value(
                self,
                lambda: container.reports.daily_report(container.require_actor()),
            )
            if ok and loaded is not None:
                self.report = loaded
        self.message = format_daily_report(self.report) if self.report is not None else ""

        intro = QLabel(
            "ملخص اليوم للفرع: المبيعات نقدي/فيزا/آجل، المرتجعات، صافي الدرج "
            "والزيادة/النقص للورديات المغلقة، ونواقص المخزون والأصناف قريبة الانتهاء."
        )
        intro.setObjectName("Muted")
        intro.setWordWrap(True)
        self.form_host.addWidget(intro)

        if self.report is not None:
            identity = QLabel(
                f"الفرع: {self.report.branch_name} — التاريخ: {self.report.business_date}"
            )
            identity.setObjectName("StatValue")
            identity.setWordWrap(True)
            self.form_host.addWidget(identity)

        actions = make_flow_bar()
        self.copy_button = ghost_button("نسخ التقرير")
        self.copy_button.clicked.connect(self._copy_report)
        self.whatsapp_button = primary_button("مشاركة واتساب")
        self.whatsapp_button.setToolTip("فتح واتساب برسالة التقرير اليومي عبر wa.me")
        self.whatsapp_button.clicked.connect(self._open_whatsapp)
        self.telegram_button = ghost_button("إرسال Telegram")
        self.telegram_button.setToolTip(
            "إرسال التقرير عبر بوت Telegram بعد ضبط الرمز ومعرّف المحادثة في الإعدادات"
        )
        self.telegram_button.clicked.connect(self._send_telegram)
        actions.addWidget(self.copy_button)
        actions.addWidget(self.whatsapp_button)
        actions.addWidget(self.telegram_button)
        actions.addStretch(1)
        self.form_host.addWidget(actions)

        branch_actions = make_flow_bar()
        self.export_button = ghost_button("تصدير ملخص الفرع (JSON)")
        self.export_button.clicked.connect(self._export_json)
        self.merge_button = ghost_button("دمج ملخصات الفروع")
        self.merge_button.clicked.connect(self._open_merge)
        branch_actions.addWidget(self.export_button)
        branch_actions.addWidget(self.merge_button)
        branch_actions.addStretch(1)
        self.form_host.addWidget(branch_actions)

        self.status_label = QLabel("")
        self.status_label.setObjectName("Muted")
        self.status_label.setWordWrap(True)
        self.form_host.addWidget(self.status_label)

        self.form_host.addWidget(SectionTitle("نص التقرير للمشاركة"))
        self.message_edit = QPlainTextEdit()
        self.message_edit.setReadOnly(True)
        self.message_edit.setPlainText(self.message)
        self.message_edit.setMaximumHeight(280)
        self.message_edit.setMinimumHeight(140)
        self.form_host.addWidget(self.message_edit)

        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setText("إغلاق")
        self.buttons.button(QDialogButtonBox.StandardButton.Cancel).setVisible(False)
        if self.report is None:
            for button in (
                self.copy_button,
                self.whatsapp_button,
                self.telegram_button,
                self.export_button,
            ):
                button.setEnabled(False)

    def _copy_report(self) -> None:
        if not self.message:
            warning(self, "التقرير اليومي", "لا توجد بيانات تقرير للنسخ")
            return
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(self.message)
        self.status_label.setText("تم نسخ التقرير اليومي.")

    def _open_whatsapp(self) -> None:
        if not self.message:
            warning(self, "التقرير اليومي", "لا توجد بيانات تقرير للمشاركة")
            return
        phone = self.container.settings.get_str("daily_report.whatsapp_phone").strip()
        url = whatsapp_report_url(self.message, phone)
        QDesktopServices.openUrl(QUrl(url))
        if phone:
            self.status_label.setText(f"تم فتح واتساب على الرقم: {phone}")
        else:
            self.status_label.setText("تم فتح واتساب لمشاركة التقرير اليومي.")

    def _send_telegram(self) -> None:
        report = self.report
        if report is None:
            warning(self, "التقرير اليومي", "لا توجد بيانات تقرير للإرسال")
            return
        ok = attempt(
            self,
            lambda: self.container.reports.send_daily_report_telegram(
                self.container.require_actor(), report
            ),
        )
        if ok:
            self.status_label.setText("تم إرسال التقرير اليومي إلى Telegram.")

    def _export_json(self) -> None:
        report = self.report
        if report is None:
            warning(self, "التقرير اليومي", "لا توجد بيانات تقرير للتصدير")
            return
        suggested = f"branch-summary-{report.business_date}.json"
        target, _filter = QFileDialog.getSaveFileName(
            self, "تصدير ملخص الفرع (JSON)", suggested, "JSON (*.json)"
        )
        if not target:
            return
        path = Path(target)
        if path.suffix.lower() != ".json":
            path = path.with_suffix(".json")
        ok = attempt(self, lambda: export_branch_summary_file(path, report))
        if ok:
            self.status_label.setText(f"تم تصدير ملخص الفرع إلى: {path}")

    def _open_merge(self) -> None:
        MergeBranchReportsDialog(self.container, self).exec()


class MergeBranchReportsDialog(FormDialog):
    """Load exported branch JSON files and show combined totals on any device."""

    def __init__(self, container: AppContainer, parent: QWidget | None = None) -> None:
        super().__init__("دمج ملخصات الفروع", parent)
        self.container = container
        self.reports: list[DailyReport] = []
        self.merged: MergedBranchSummary | None = None

        intro = QLabel(
            "اختر ملفات JSON المصدَّرة من الفروع (يمكن اختيار أكثر من ملف). "
            "تُجمع المبيعات والمرتجعات والزيادة/النقص والنواقص والقرب من الانتهاء "
            "لكل الفروع المختارة، مع رفض الملخصات المكررة لنفس الفرع والتاريخ."
        )
        intro.setObjectName("Muted")
        intro.setWordWrap(True)
        self.form_host.addWidget(intro)

        actions = make_flow_bar()
        self.choose_button = primary_button("اختيار ملفات JSON")
        self.choose_button.clicked.connect(self._choose_files)
        self.clear_button = ghost_button("مسح القائمة")
        self.clear_button.clicked.connect(self._clear)
        actions.addWidget(self.choose_button)
        actions.addWidget(self.clear_button)
        actions.addStretch(1)
        self.form_host.addWidget(actions)

        self.status_label = QLabel("لم يتم اختيار ملخصات بعد.")
        self.status_label.setObjectName("Muted")
        self.status_label.setWordWrap(True)
        self.form_host.addWidget(self.status_label)

        self.table = QTableWidget()
        configure_table(
            self.table,
            [
                "الفرع",
                "التاريخ",
                "إجمالي المبيعات",
                "نقدي",
                "فيزا",
                "آجل",
                "المرتجعات",
                "الزيادة/النقص",
                "نواقص المخزون",
                "قرب الانتهاء",
            ],
            stretch=(0, 1),
        )
        self.form_host.addWidget(self.table)

        self.form_host.addWidget(SectionTitle("الإجمالي المجمّع"))
        self.totals_label = QLabel("لا توجد ملخصات محمّلة.")
        self.totals_label.setObjectName("StatValue")
        self.totals_label.setWordWrap(True)
        self.form_host.addWidget(self.totals_label)

        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setText("إغلاق")
        self.buttons.button(QDialogButtonBox.StandardButton.Cancel).setVisible(False)

    def _choose_files(self) -> None:
        paths, _filter = QFileDialog.getOpenFileNames(
            self, "اختر ملخصات الفروع", "", "JSON (*.json)"
        )
        if not paths:
            return
        ok, parsed = attempt_value(
            self,
            lambda: [parse_branch_summary_file(Path(path)) for path in paths],
        )
        if not ok or parsed is None:
            return
        combined = [*self.reports, *parsed]
        ok, merged = attempt_value(self, lambda: merge_branch_summaries(combined))
        if not ok or merged is None:
            return
        self._apply_merged(merged)

    def _apply_merged(self, merged: MergedBranchSummary) -> None:
        self.merged = merged
        self.reports = list(merged.branches)
        fill_table(
            self.table,
            [
                [
                    report.branch_name,
                    report.business_date,
                    money_text(report.sales_total),
                    money_text(report.cash_sales),
                    money_text(report.visa_sales),
                    money_text(report.credit_sales),
                    money_text(report.returns_total),
                    money_text(report.over_short_total),
                    str(report.low_stock_count),
                    str(report.expiring_count),
                ]
                for report in merged.branches
            ],
        )
        self.totals_label.setText(format_merged_summary(merged))
        self.status_label.setText(f"تم تحميل {merged.branch_count} ملخص فرع.")

    def _clear(self) -> None:
        self.reports = []
        self.merged = None
        self.table.setRowCount(0)
        self.totals_label.setText("لا توجد ملخصات محمّلة.")
        self.status_label.setText("تم مسح القائمة.")


__all__ = ["DailyReportDialog", "MergeBranchReportsDialog"]
