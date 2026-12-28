"""Render receipt HTML and print it to PDF with Qt WebEngine.

Qt WebEngine (Chromium) lays out the page exactly as it will be printed once the
PDF page size is derived from the in-page measurement.  Measurement and PDF
generation therefore share one geometry: CSS pixels at the 96 dpi definition.

The engine never computes money.  It only measures the ``#receipt`` element,
rebuilds the physical page size, and asks Chromium for a PDF.  A roll receipt
must fit one page; if Chromium paginates it, the page is grown and retried.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, cast

from pharmadesk.printing.errors import (
    PdfExportError,
    ReceiptRenderError,
    WebEngineUnavailableError,
)
from pharmadesk.printing.html import read_measure_script
from pharmadesk.printing.layout import PAGE_RETRY_STEP_MM, ReceiptLayout
from pharmadesk.printing.metrics import ReceiptMetrics, parse_metrics
from pharmadesk.printing.pdf import pdf_page_count, pdf_page_size_mm
from pharmadesk.printing.service import PreparedReceipt

DEFAULT_TIMEOUT_MS = 30_000
MAX_PAGE_ATTEMPTS = 3
POLL_INTERVAL_MS = 40
BASE_URL = "https://receipt.pharmadesk.invalid/"


@dataclass(frozen=True, slots=True)
class PdfExport:
    """A finished PDF plus the measurement that sized it."""

    pdf: bytes
    metrics: ReceiptMetrics
    page_count: int
    page_width_mm: Decimal
    page_height_mm: Decimal
    layout: ReceiptLayout
    attempts: int = 1

    def describe(self) -> str:
        return f"{self.layout.describe(self.page_height_mm)} — {self.page_count} صفحة"


def _require_application() -> None:
    from PySide6.QtWidgets import QApplication

    if QApplication.instance() is None:
        raise WebEngineUnavailableError(
            "عرض الإيصال يتطلب تشغيل واجهة سطح المكتب (QApplication) أولًا."
        )


def _web_page_class() -> Any:
    try:
        from PySide6.QtWebEngineCore import QWebEnginePage
    except ImportError as exc:  # pragma: no cover - depends on installation
        raise WebEngineUnavailableError(
            "مكوّن Qt WebEngine غير مثبت؛ لا يمكن عرض الإيصال أو إنتاج PDF."
        ) from exc
    return QWebEnginePage


def _page_layout(width_mm: Decimal, height_mm: Decimal, margin_mm: Decimal) -> Any:
    from PySide6.QtCore import QMarginsF, QSizeF
    from PySide6.QtGui import QPageLayout, QPageSize

    margin = float(margin_mm)
    return QPageLayout(
        QPageSize(
            QSizeF(float(width_mm), float(height_mm)),
            QPageSize.Unit.Millimeter,
            "PharmaDesk receipt",
        ),
        QPageLayout.Orientation.Portrait,
        QMarginsF(margin, margin, margin, margin),
        QPageLayout.Unit.Millimeter,
    )


class _Loop:
    """A blocking event-loop helper with a hard timeout."""

    def __init__(self, timeout_ms: int) -> None:
        from PySide6.QtCore import QEventLoop, QTimer

        self.loop = QEventLoop()
        self.timer = QTimer()
        self.timer.setSingleShot(True)
        self.timer.setInterval(timeout_ms)
        self.timer.timeout.connect(self._on_timeout)
        self.error: str | None = None

    def _on_timeout(self) -> None:
        self.error = "انتهت مهلة عرض الإيصال. تحقق من مكوّن Qt WebEngine."
        self.loop.quit()

    def fail(self, message: str) -> None:
        if self.error is None:
            self.error = message
        self.loop.quit()

    def finish(self) -> None:
        self.loop.quit()

    def run(self) -> None:
        self.timer.start()
        self.loop.exec()
        self.timer.stop()


class ReceiptEngine:
    """Measure and export receipts through Qt WebEngine."""

    def __init__(self, *, timeout_ms: int = DEFAULT_TIMEOUT_MS) -> None:
        self._timeout_ms = timeout_ms

    # ------------------------------------------------------------------ measure
    def measure(self, prepared: PreparedReceipt) -> ReceiptMetrics:
        _require_application()
        page_class = _web_page_class()
        page = page_class()
        runner = _Loop(self._timeout_ms)
        state: dict[str, ReceiptMetrics] = {}

        def on_metrics(raw: object) -> None:
            try:
                metrics = parse_metrics(raw)
                metrics.require_ready()
            except ReceiptRenderError as exc:
                runner.fail(exc.message_ar)
                return
            state["metrics"] = metrics
            runner.finish()

        def on_load(ok: bool) -> None:
            if not ok:
                runner.fail("تعذر تحميل صفحة الإيصال داخل مكوّن العرض.")
                return
            request_measurement(page, on_metrics, runner.fail)

        page.loadFinished.connect(on_load)
        page.renderProcessTerminated.connect(
            lambda _status, _code: runner.fail("توقف مكوّن عرض الإيصال أثناء القياس.")
        )
        page.setHtml(prepared.html, _base_url())
        runner.run()
        page.deleteLater()
        if runner.error is not None:
            raise ReceiptRenderError(runner.error)
        return state["metrics"]

    # ------------------------------------------------------------------- export
    def export_pdf(self, prepared: PreparedReceipt) -> PdfExport:
        _require_application()
        extra_height = Decimal(0)
        for attempt in range(1, MAX_PAGE_ATTEMPTS + 1):
            metrics, pdf, _page_height = self._render_once(prepared, extra_height)
            pages = pdf_page_count(pdf)
            width_mm, height_mm = pdf_page_size_mm(pdf)
            if prepared.layout.is_roll:
                needed = prepared.layout.page_height_mm(metrics.height_px)
                if pages > 1 or height_mm + Decimal("0.5") < needed:
                    extra_height += PAGE_RETRY_STEP_MM
                    continue
            return PdfExport(
                pdf=pdf,
                metrics=metrics,
                page_count=pages,
                page_width_mm=width_mm,
                page_height_mm=height_mm,
                layout=prepared.layout,
                attempts=attempt,
            )
        raise PdfExportError(
            "تعذر احتواء الإيصال في صفحة واحدة بعد عدة محاولات. راجع طول الإيصال أو نوع الورق."
        )

    # ------------------------------------------------------------------ internals
    def _render_once(
        self, prepared: PreparedReceipt, extra_height_mm: Decimal
    ) -> tuple[ReceiptMetrics, bytes, Decimal]:
        page_class = _web_page_class()
        page = page_class()
        runner = _Loop(self._timeout_ms)
        state: dict[str, Any] = {}

        def on_pdf(data: bytes, metrics: ReceiptMetrics, height_mm: Decimal) -> None:
            if not data:
                runner.fail("لم يُنتج محرك العرض ملف PDF.")
                return
            state["pdf"] = bytes(data)
            state["metrics"] = metrics
            state["height"] = height_mm
            runner.finish()

        def on_metrics(raw: object) -> None:
            try:
                metrics = parse_metrics(raw)
                metrics.require_ready()
            except ReceiptRenderError as exc:
                runner.fail(exc.message_ar)
                return
            height_mm = prepared.layout.page_height_mm(metrics.height_px) + extra_height_mm
            page.printToPdf(
                lambda data: on_pdf(data, metrics, height_mm),
                _page_layout(
                    prepared.layout.media_width_mm,
                    height_mm,
                    prepared.layout.page_margin_mm,
                ),
            )

        def on_load(ok: bool) -> None:
            if not ok:
                runner.fail("تعذر تحميل صفحة الإيصال داخل مكوّن العرض.")
                return
            request_measurement(page, on_metrics, runner.fail)

        page.loadFinished.connect(on_load)
        page.renderProcessTerminated.connect(
            lambda _status, _code: runner.fail("توقف مكوّن عرض الإيصال أثناء إنتاج PDF.")
        )
        page.setHtml(prepared.html, _base_url())
        runner.run()
        page.deleteLater()

        if runner.error is not None:
            raise ReceiptRenderError(runner.error)
        if "pdf" not in state or "metrics" not in state or "height" not in state:
            raise PdfExportError("لم يكتمل إنتاج ملف PDF للإيصال.")
        return (
            cast(ReceiptMetrics, state["metrics"]),
            cast(bytes, state["pdf"]),
            cast(Decimal, state["height"]),
        )


def _base_url() -> Any:
    from PySide6.QtCore import QUrl

    return QUrl(BASE_URL)


def request_measurement(
    page: Any,
    on_metrics: Callable[[object], None],
    on_error: Callable[[str], None],
    *,
    timeout_ms: int = DEFAULT_TIMEOUT_MS,
) -> None:
    """Start the in-page measurement and poll until fonts/images settle.

    ``runJavaScript`` resolves a Promise to an empty value, so the script
    publishes a readiness flag that Python polls with ``QTimer``.  The page must
    already be loaded.
    """
    from PySide6.QtCore import QTimer

    max_polls = max(1, timeout_ms // POLL_INTERVAL_MS)
    attempts = 0

    def poll() -> None:
        page.runJavaScript("window.__pharmadeskMeasureState || 'waiting'", on_state)

    def on_state(state: object) -> None:
        nonlocal attempts
        if state == "ready":
            page.runJavaScript("window.__pharmadeskMeasureReceipt()", on_metrics)
            return
        if state == "error":
            page.runJavaScript(
                "window.__pharmadeskMeasureError || ''",
                lambda message: on_error(f"تعذر قياس الإيصال: {message or 'خطأ غير معروف'}"),
            )
            return
        attempts += 1
        if attempts >= max_polls:
            on_error("انتهت مهلة قياس الإيصال؛ لم يكتمل تحميل الخطوط أو الصور.")
            return
        QTimer.singleShot(POLL_INTERVAL_MS, poll)

    page.runJavaScript(read_measure_script(), lambda _result: None)
    poll()


__all__ = [
    "DEFAULT_TIMEOUT_MS",
    "PdfExport",
    "ReceiptEngine",
    "request_measurement",
]
