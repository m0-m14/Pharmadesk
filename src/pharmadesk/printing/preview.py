"""Receipt preview dialog: review, measure, save PDF/PNG and print.

The dialog owns no financial logic.  It shows the exact HTML that will be
printed, asks the engine for a PDF only when the cashier requests one, and
turns every pipeline failure into an Arabic message while keeping the receipt
and the sale untouched.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

from PySide6.QtCore import QStandardPaths, Qt, QUrl
from PySide6.QtGui import QShowEvent
from PySide6.QtPrintSupport import QPrintDialog, QPrinter
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QLabel,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from pharmadesk.printing.engine import PdfExport, ReceiptEngine, request_measurement
from pharmadesk.printing.errors import PrintingError, WebEngineUnavailableError
from pharmadesk.printing.layout import format_mm
from pharmadesk.printing.metrics import parse_metrics
from pharmadesk.printing.pdf import export_png_file
from pharmadesk.printing.printer import print_pdf
from pharmadesk.printing.service import (
    PAPER_CHOICES,
    PreparedReceipt,
    prepare_receipt,
)
from pharmadesk.ui.responsive import fit_dialog, make_flow_bar, set_expanding

LOGGER = logging.getLogger("pharmadesk.printing")
BASE_URL = "https://receipt.pharmadesk.invalid/"


def _safe_file_name(doc_no: str) -> str:
    cleaned = re.sub(r"[^0-9A-Za-z\u0600-\u06FF_-]+", "-", doc_no).strip("-")
    return cleaned or "receipt"


def _warn(parent: QWidget, title: str, text: str) -> None:
    QMessageBox.warning(parent, title, text)


def _create_web_view(parent: QWidget) -> QWidget:
    """Create the Chromium view; raises a printable error when unavailable."""
    try:
        from PySide6.QtWebEngineWidgets import QWebEngineView
    except ImportError as exc:  # pragma: no cover - depends on installation
        raise WebEngineUnavailableError(
            "مكوّن عرض HTML (Qt WebEngine) غير مثبت؛ المعاينة غير متاحة، "
            "لكن يمكن إنتاج PDF عبر المحرك عند توفره."
        ) from exc
    view = QWebEngineView(parent)
    view.setContextMenuPolicy(Qt.ContextMenuPolicy.NoContextMenu)
    view.setMinimumHeight(160)
    set_expanding(view, vertical=True)
    return view


class ReceiptPreviewDialog(QDialog):
    """Modal review window for one prepared receipt."""

    def __init__(
        self,
        prepared: PreparedReceipt,
        parent: QWidget | None = None,
        *,
        engine: ReceiptEngine | None = None,
        view_factory: Callable[[QWidget], QWidget] | None = None,
    ) -> None:
        super().__init__(parent)
        self.prepared = prepared
        self._engine = engine or ReceiptEngine()
        self._view_factory = view_factory or _create_web_view
        self._view: QWidget | None = None
        self._page: Any = None
        self._pdf: PdfExport | None = None
        # M-3: a paper change or a close invalidates an in-flight export, so an
        # older result can never replace a newer one or touch a dead window.
        self._generation = 0
        self._exporting = False
        self._closed = False

        self.setWindowTitle(f"معاينة الإيصال — {prepared.document.doc_no}")
        self.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
        self.setModal(True)
        self.resize(940, 800)

        self._build_ui()
        self._refresh_paper_info()
        self._load_preview()
        self._responsive_fitted = False

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        if not self._responsive_fitted:
            fit_dialog(self)
            self._responsive_fitted = True

    # --------------------------------------------------------------------- UI
    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(10)

        heading = QLabel(f"معاينة الإيصال — {self.prepared.document.doc_no}")
        heading.setObjectName("SectionTitle")
        root.addWidget(heading)

        toolbar = make_flow_bar()
        toolbar.addWidget(QLabel("الورق"))
        self.paper_combo = QComboBox()
        for paper in PAPER_CHOICES:
            self.paper_combo.addItem(paper.label_ar, paper.kind.value)
        index = self.paper_combo.findData(self.prepared.document.paper.kind.value)
        if index >= 0:
            self.paper_combo.setCurrentIndex(index)
        self.paper_combo.currentIndexChanged.connect(self._on_paper_changed)
        toolbar.addWidget(self.paper_combo)
        self.paper_note = QLabel("")
        self.paper_note.setObjectName("Muted")
        self.paper_note.setWordWrap(True)
        set_expanding(self.paper_note)
        toolbar.addWidget(self.paper_note)
        root.addWidget(toolbar)

        self.canvas = QFrame()
        self.canvas.setStyleSheet(
            "QFrame { background: #eef1f5; border: 1px solid #d5dbe3; border-radius: 8px; }"
        )
        self.canvas_layout = QVBoxLayout(self.canvas)
        self.canvas_layout.setContentsMargins(8, 8, 8, 8)
        self.view_error: QLabel | None = None
        root.addWidget(self.canvas, 1)

        self.measure_label = QLabel("")
        self.measure_label.setObjectName("Muted")
        self.measure_label.setWordWrap(True)
        root.addWidget(self.measure_label)

        self.status_label = QLabel("")
        self.status_label.setWordWrap(True)
        root.addWidget(self.status_label)

        buttons = make_flow_bar()
        self.print_button = QPushButton("طباعة")
        self.print_button.setObjectName("Primary")
        self.print_button.clicked.connect(self._print)
        self.pdf_button = QPushButton("حفظ PDF")
        self.pdf_button.clicked.connect(self._save_pdf)
        self.png_button = QPushButton("حفظ PNG")
        self.png_button.clicked.connect(self._save_png)
        close_button = QPushButton("إغلاق")
        close_button.clicked.connect(self.accept)
        for button in (self.print_button, self.pdf_button, self.png_button, close_button):
            buttons.addWidget(button)
        buttons.addStretch(1)
        root.addWidget(buttons)

    def _refresh_paper_info(self) -> None:
        layout = self.prepared.layout
        if layout.mode == "page":
            note = "صفحة A4 قياسية 210 \u00d7 297 مم — للطباعة أو الأرشفة."
        elif layout.uses_nominal_width_only:
            note = (
                f"عرض المحتوى {format_mm(layout.content_width_mm)} مم داخل ورق "
                f"{layout.paper.label_ar} — العرض قابل للطباعة لم يُعاير بعد. "
                "اختبر الطابعة فعليًا قبل الاعتماد."
            )
        else:
            note = (
                f"عرض الطباعة المعاير {format_mm(layout.content_width_mm)} مم "
                f"داخل ورق {layout.paper.label_ar}."
            )
        self.paper_note.setText(note)
        self.measure_label.setText("جارٍ قياس الإيصال…")

    # ---------------------------------------------------------------- preview
    def _clear_view(self) -> None:
        if self._view is not None:
            self.canvas_layout.removeWidget(self._view)
            self._view.deleteLater()
        self._view = None
        self._page = None

    def _show_view_error(self, message: str) -> None:
        self._clear_view()
        label = QLabel(f"تعذر تحميل المعاينة: {message}")
        label.setWordWrap(True)
        label.setStyleSheet("color: #b42318;")
        self.view_error = label
        self.canvas_layout.addWidget(label)
        self.measure_label.setText("المعاينة غير متاحة في هذه البيئة.")
        self.status_label.setText("يمكنك حفظ PDF أو الطباعة عند توفر محرك العرض.")

    def _load_preview(self) -> None:
        self._clear_view()
        if self.view_error is not None:
            self.canvas_layout.removeWidget(self.view_error)
            self.view_error.deleteLater()
            self.view_error = None
        try:
            view = self._view_factory(self)
        except WebEngineUnavailableError as exc:
            self._show_view_error(exc.message_ar)
            return
        self._view = view
        view_widget = cast(Any, view)
        view_widget.loadFinished.connect(self._on_load_finished)
        self.canvas_layout.addWidget(view)
        view_widget.setHtml(self.prepared.html, QUrl(BASE_URL))

    def _on_load_finished(self, ok: bool) -> None:
        if not ok:
            self.measure_label.setText("تعذر تحميل صفحة الإيصال داخل المعاينة.")
            self.measure_label.setStyleSheet("color: #b42318;")
            return
        self._page = cast(Any, self._view).page()
        request_measurement(self._page, self._on_measured, self._on_measure_failed)

    def _on_measure_failed(self, message: str) -> None:
        self.measure_label.setText(message)
        self.measure_label.setStyleSheet("color: #b42318;")

    def _on_measured(self, payload: object) -> None:
        try:
            metrics = parse_metrics(payload)
        except PrintingError as exc:
            self.measure_label.setText(exc.message_ar)
            self.measure_label.setStyleSheet("color: #b42318;")
            return
        text = (
            f"المقاس الفعلي: {format_mm(metrics.width_mm)} \u00d7 {format_mm(metrics.height_mm)} مم"
        )
        if metrics.overflows_horizontally:
            text += " — المحتوى يتجاوز عرض الورق وسيُقص."
            self.measure_label.setStyleSheet("color: #b42318;")
        else:
            self.measure_label.setStyleSheet("")
        self.measure_label.setText(text)

    def _on_paper_changed(self) -> None:
        if self._exporting:
            # The combo is disabled during export, but keep the visual choice
            # consistent even if something changes it programmatically.
            self._select_paper(self.prepared.document.paper.kind.value)
            return
        if self._closed:
            return
        kind = self.paper_combo.currentData()
        if not isinstance(kind, str):
            return
        current = self.prepared.document.paper.kind.value
        if kind == current:
            return
        paper = next((item for item in self.prepared.papers if item.kind.value == kind), None)
        if paper is None:
            return
        self._generation += 1
        self._pdf = None
        self.prepared = prepare_receipt(
            self.prepared.document,
            paper=paper,
            utc_offset_minutes=self.prepared.utc_offset_minutes,
            papers=self.prepared.papers,
        )
        self.status_label.setText("")
        self._refresh_paper_info()
        self._load_preview()

    # ----------------------------------------------------------------- output
    def _select_paper(self, kind: str) -> None:
        """Select a paper without firing the change handler."""
        index = self.paper_combo.findData(kind)
        if index < 0 or index == self.paper_combo.currentIndex():
            return
        blocked = self.paper_combo.blockSignals(True)
        try:
            self.paper_combo.setCurrentIndex(index)
        finally:
            self.paper_combo.blockSignals(blocked)

    def _busy(self, active: bool) -> None:
        for button in (self.print_button, self.pdf_button, self.png_button):
            button.setEnabled(not active)
        self.paper_combo.setEnabled(not active)
        if active:
            QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        else:
            QApplication.restoreOverrideCursor()

    def _ensure_pdf(self) -> PdfExport | None:
        """Export the PDF at most once per paper choice.

        The export runs a nested event loop, so the dialog may be closed (or the
        paper changed through code) while it runs.  A stale result is discarded
        instead of becoming the cache, and ``None`` tells the caller that there
        is nothing safe to save or print.
        """
        if self._pdf is not None:
            return self._pdf
        if self._exporting or self._closed:
            return None
        self._exporting = True
        generation = self._generation
        self._busy(True)
        try:
            export = self._engine.export_pdf(self.prepared)
        finally:
            self._exporting = False
            self._busy(False)
        if self._closed or generation != self._generation:
            return None
        self._pdf = export
        return export

    def _default_path(self, suffix: str) -> Path:
        base = QStandardPaths.writableLocation(
            QStandardPaths.StandardLocation.DocumentsLocation
        ) or str(Path.home())
        name = _safe_file_name(self.prepared.document.doc_no)
        return Path(base) / f"receipt-{name}{suffix}"

    def _report(self, message: str) -> None:
        if self._closed:
            return
        self.status_label.setStyleSheet("color: #14532d;")
        self.status_label.setText(message)

    def _fail(self, title: str, message: str) -> None:
        if self._closed:
            return
        self.status_label.setStyleSheet("color: #b42318;")
        self.status_label.setText(message)
        _warn(self, title, message)

    def _print(self) -> None:
        try:
            pdf = self._ensure_pdf()
        except PrintingError as exc:
            self._fail("الطباعة", exc.message_ar)
            return
        except Exception as exc:  # pragma: no cover - defensive
            LOGGER.exception("unexpected print preparation failure")
            self._fail("الطباعة", f"تعذر تجهيز الطباعة: {exc}")
            return
        if pdf is None:
            return

        printer = QPrinter(QPrinter.PrinterMode.HighResolution)
        printer.setDocName(f"receipt-{self.prepared.document.doc_no}")
        dialog = QPrintDialog(printer, self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        try:
            print_pdf(pdf.pdf, printer)
        except PrintingError as exc:
            self._fail("الطباعة", exc.message_ar)
            return
        except Exception as exc:  # pragma: no cover - driver specific
            LOGGER.exception("unexpected printer failure")
            self._fail("الطباعة", f"تعذرت الطباعة: {exc}")
            return
        self._report("تم إرسال الإيصال إلى الطابعة.")

    def _save_pdf(self) -> None:
        try:
            pdf = self._ensure_pdf()
        except PrintingError as exc:
            self._fail("حفظ PDF", exc.message_ar)
            return
        except Exception as exc:  # pragma: no cover - defensive
            LOGGER.exception("unexpected PDF export failure")
            self._fail("حفظ PDF", f"تعذر إنتاج ملف PDF: {exc}")
            return
        if pdf is None:
            return
        path, _filter = QFileDialog.getSaveFileName(
            self,
            "حفظ الإيصال PDF",
            str(self._default_path(".pdf")),
            "PDF (*.pdf)",
        )
        if not path:
            return
        try:
            Path(path).write_bytes(pdf.pdf)
        except OSError as exc:
            LOGGER.exception("could not write receipt PDF to %s", path)
            self._fail("حفظ PDF", f"تعذر حفظ الملف: {exc}")
            return
        self._report(f"تم حفظ PDF: {path}")

    def _save_png(self) -> None:
        try:
            pdf = self._ensure_pdf()
        except PrintingError as exc:
            self._fail("حفظ الصورة", exc.message_ar)
            return
        except Exception as exc:  # pragma: no cover - defensive
            LOGGER.exception("unexpected PNG export failure")
            self._fail("حفظ الصورة", f"تعذر إنتاج صورة الإيصال: {exc}")
            return
        if pdf is None:
            return
        if pdf.page_count != 1:
            # M-5: never save page 1 silently as if it were the whole receipt.
            self._fail(
                "حفظ الصورة",
                "الإيصال يشغل أكثر من صفحة، وصيغة PNG تحفظ صفحة واحدة فقط. "
                "احفظ الإيصال PDF أو اطبعه بدلًا من ذلك.",
            )
            return
        path, _filter = QFileDialog.getSaveFileName(
            self,
            "حفظ صورة الإيصال",
            str(self._default_path(".png")),
            "PNG (*.png)",
        )
        if not path:
            return
        try:
            export_png_file(pdf.pdf, path)
        except PrintingError as exc:
            self._fail("حفظ الصورة", exc.message_ar)
            return
        except Exception as exc:  # pragma: no cover - defensive
            LOGGER.exception("could not write receipt PNG to %s", path)
            self._fail("حفظ الصورة", f"تعذر حفظ الصورة: {exc}")
            return
        self._report(f"تم حفظ الصورة: {path}")

    def done(self, result: int) -> None:
        self._closed = True
        super().done(result)

    def closeEvent(self, event: Any) -> None:
        self._closed = True
        super().closeEvent(event)


__all__ = ["PAPER_CHOICES", "ReceiptPreviewDialog"]
