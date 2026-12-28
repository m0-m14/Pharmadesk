"""Receipt preview dialog with a fake browser: messages, PDF save, failures."""

from __future__ import annotations

import json
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path

import pytest
from PySide6.QtCore import Signal
from PySide6.QtWidgets import QWidget

from pharmadesk.application.dto import SaleDetail, SaleLineRow
from pharmadesk.application.printing.paper import PAPER_58MM
from pharmadesk.application.printing.receipt_model import PharmacyInfo, build_receipt_document
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.printing import preview as preview_module
from pharmadesk.printing.engine import PdfExport
from pharmadesk.printing.errors import PdfExportError, WebEngineUnavailableError
from pharmadesk.printing.metrics import ReceiptMetrics
from pharmadesk.printing.preview import ReceiptPreviewDialog
from pharmadesk.printing.service import PreparedReceipt, prepare_receipt

MEASURE_JSON = json.dumps(
    {
        "ok": True,
        "width_px": 280.0,
        "height_px": 400.0,
        "scroll_width_px": 280.0,
        "scroll_height_px": 400.0,
        "client_width_px": 280.0,
        "client_height_px": 400.0,
        "overflow_px": 0.0,
        "fonts_ready": True,
        "images_ready": True,
    }
)


def _prepared() -> PreparedReceipt:
    detail = SaleDetail(
        id=1,
        doc_no="SAL-2026-000001",
        uid="sale-uid-1",
        business_date="2026-11-18",
        created_at="2026-11-18T10:15:00+00:00",
        customer_id=None,
        customer_name="",
        cashier_name="مدير النظام",
        type="cash",
        subtotal=Money("25.00"),
        line_discount_total=Money("0"),
        invoice_discount=Money("0"),
        tax_total=Money("0"),
        rounding_adj=Money("0"),
        total=Money("25.00"),
        paid_total=Money("25.00"),
        due_total=Money("0"),
        payment_status="paid",
        status="posted",
        notes="",
        lines=(
            SaleLineRow(
                id=1,
                product_id=10,
                product_name="باراسيتامول 500 مجم",
                unit_name="علبة",
                qty_units=Quantity("1"),
                qty_base=Quantity("1"),
                unit_price=Money("25.00"),
                line_discount=Money("0"),
                line_tax=Money("0"),
                line_total=Money("25.00"),
                unit_cost_wac=Money("10.00"),
                cost_total=Money("10.00"),
                returned_base=Quantity.zero(),
            ),
        ),
        payments=(("cash", Money("25.00")),),
    )
    document = build_receipt_document(
        detail, pharmacy=PharmacyInfo(name="صيدلية النور"), footer="شكرًا"
    )
    return prepare_receipt(document)


class FakePage:
    def __init__(self) -> None:
        self.scripts: list[str] = []

    def runJavaScript(self, script: str, callback: Callable[[object], None]) -> None:
        self.scripts.append(script)
        stripped = script.strip()
        if stripped == "window.__pharmadeskMeasureState || 'waiting'":
            callback("ready")
        elif stripped.startswith("window.__pharmadeskMeasureReceipt()"):
            callback(MEASURE_JSON)
        else:
            callback("initialized")


class FakeView(QWidget):
    loadFinished = Signal(bool)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.page_object = FakePage()
        self.loaded: list[str] = []

    def setHtml(self, html: str, base_url: object = None) -> None:
        self.loaded.append(html)
        self.loadFinished.emit(True)

    def page(self) -> FakePage:
        return self.page_object


class FakeEngine:
    def __init__(
        self,
        *,
        error: Exception | None = None,
        page_count: int = 1,
        during: Callable[[], None] | None = None,
    ) -> None:
        self.error = error
        self.page_count = page_count
        self.during = during
        self.calls = 0

    def export_pdf(self, prepared: PreparedReceipt) -> PdfExport:
        self.calls += 1
        if self.error is not None:
            raise self.error
        metrics = ReceiptMetrics(
            width_px=280.0,
            height_px=400.0,
            scroll_width_px=280.0,
            scroll_height_px=400.0,
            client_width_px=280.0,
            client_height_px=400.0,
            overflow_px=0.0,
            fonts_ready=True,
            images_ready=True,
        )
        export = PdfExport(
            pdf=b"%PDF-1.4 fake receipt",
            metrics=metrics,
            page_count=self.page_count,
            page_width_mm=Decimal("80"),
            page_height_mm=Decimal("108"),
            layout=prepared.layout,
        )
        if self.during is not None:
            # Simulates a nested event loop: the dialog can change state while
            # the export is still running.
            self.during()
        return export


def _patch_file_dialog(monkeypatch: pytest.MonkeyPatch, target: Path) -> None:
    class FakeFileDialog:
        @staticmethod
        def getSaveFileName(*_args: object, **_kwargs: object) -> tuple[str, str]:
            return (str(target), "")

    monkeypatch.setattr(preview_module, "QFileDialog", FakeFileDialog)


def _dialog(
    qtbot: object,
    *,
    engine: FakeEngine | None = None,
    factory: object = None,
) -> ReceiptPreviewDialog:
    dialog = ReceiptPreviewDialog(
        _prepared(),
        engine=engine or FakeEngine(),  # type: ignore[arg-type]
        view_factory=factory or FakeView,  # type: ignore[arg-type]
    )
    assert hasattr(qtbot, "addWidget")
    qtbot.addWidget(dialog)  # type: ignore[attr-defined]
    return dialog


def test_preview_measures_the_receipt_and_reports_its_size(qtbot: object) -> None:
    dialog = _dialog(qtbot)

    assert dialog.measure_label.text().startswith("المقاس الفعلي")
    assert "74.08" in dialog.measure_label.text()
    assert "105.83" in dialog.measure_label.text()
    assert "غير معاير" in dialog.paper_note.text() or "لم يُعاير" in dialog.paper_note.text()


def test_switching_paper_rebuilds_the_preview(qtbot: object) -> None:
    dialog = _dialog(qtbot)
    view = dialog._view
    assert isinstance(view, FakeView)

    index = dialog.paper_combo.findData(PAPER_58MM.kind.value)
    assert index >= 0
    dialog.paper_combo.setCurrentIndex(index)

    assert dialog.prepared.layout.paper is PAPER_58MM
    assert 'data-paper="58mm"' in dialog.prepared.html
    assert len(view.loaded) == 1
    assert isinstance(dialog._view, FakeView)
    assert dialog._view is not view
    assert len(dialog._view.loaded) == 1


def test_webengine_failure_shows_a_clear_message_without_crashing(qtbot: object) -> None:
    def unavailable(_parent: QWidget) -> QWidget:
        raise WebEngineUnavailableError("مكوّن عرض HTML غير مثبت.")

    dialog = _dialog(qtbot, factory=unavailable)

    assert dialog.view_error is not None
    assert "تعذر تحميل المعاينة" in dialog.view_error.text()
    assert "غير مثبت" in dialog.view_error.text()
    assert "PDF" in dialog.status_label.text()


def test_saving_pdf_writes_the_exported_bytes(
    qtbot: object, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dialog = _dialog(qtbot)
    target = tmp_path / "receipt.pdf"
    _patch_file_dialog(monkeypatch, target)

    dialog._save_pdf()

    assert target.read_bytes() == b"%PDF-1.4 fake receipt"
    assert "تم حفظ PDF" in dialog.status_label.text()


def test_pdf_failure_is_reported_and_writes_no_file(
    qtbot: object, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dialog = _dialog(qtbot, engine=FakeEngine(error=PdfExportError("فشل إنتاج PDF")))
    target = tmp_path / "receipt.pdf"
    _patch_file_dialog(monkeypatch, target)
    warnings: list[str] = []
    monkeypatch.setattr(
        preview_module, "_warn", lambda _parent, _title, text: warnings.append(text)
    )

    dialog._save_pdf()

    assert not target.exists()
    assert warnings == ["فشل إنتاج PDF"]
    assert "فشل إنتاج PDF" in dialog.status_label.text()


def test_print_failure_before_the_dialog_is_reported(
    qtbot: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    dialog = _dialog(qtbot, engine=FakeEngine(error=PdfExportError("فشل إنتاج PDF")))
    warnings: list[str] = []
    monkeypatch.setattr(
        preview_module, "_warn", lambda _parent, _title, text: warnings.append(text)
    )

    dialog._print()

    assert warnings == ["فشل إنتاج PDF"]


def test_pdf_is_generated_lazily_only_once(
    qtbot: object, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = FakeEngine()
    dialog = _dialog(qtbot, engine=engine)
    target = tmp_path / "receipt.pdf"
    _patch_file_dialog(monkeypatch, target)

    dialog._save_pdf()
    dialog._save_pdf()

    assert engine.calls == 1


def test_paper_cannot_change_while_a_pdf_is_exporting(qtbot: object) -> None:
    dialog = _dialog(qtbot)
    seen: dict[str, object] = {}

    def during() -> None:
        seen["combo_enabled"] = dialog.paper_combo.isEnabled()
        seen["exporting"] = dialog._exporting
        index = dialog.paper_combo.findData(PAPER_58MM.kind.value)
        dialog.paper_combo.setCurrentIndex(index)
        seen["paper"] = dialog.prepared.layout.paper.kind.value

    dialog._engine.during = during  # type: ignore[attr-defined]

    dialog._ensure_pdf()

    assert seen == {"combo_enabled": False, "exporting": True, "paper": "80mm"}
    assert dialog.paper_combo.isEnabled() is True
    assert dialog.paper_combo.currentData() == "80mm"
    assert dialog.prepared.layout.paper.kind.value == "80mm"


def test_a_result_from_an_older_generation_is_discarded(qtbot: object) -> None:
    dialog = _dialog(qtbot)

    def during() -> None:
        dialog._generation += 1

    dialog._engine.during = during  # type: ignore[attr-defined]

    assert dialog._ensure_pdf() is None
    assert dialog._pdf is None


def test_closing_during_export_discards_the_result(
    qtbot: object, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dialog = _dialog(qtbot)

    def during() -> None:
        dialog.close()

    dialog._engine.during = during  # type: ignore[attr-defined]
    warnings: list[str] = []
    monkeypatch.setattr(
        preview_module, "_warn", lambda _parent, _title, text: warnings.append(text)
    )
    target = tmp_path / "receipt.pdf"
    _patch_file_dialog(monkeypatch, target)

    dialog._save_pdf()

    assert dialog._pdf is None
    assert warnings == []
    assert not target.exists()


def test_multipage_pdf_is_not_silently_saved_as_a_single_png(
    qtbot: object, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dialog = _dialog(qtbot, engine=FakeEngine(page_count=3))
    target = tmp_path / "receipt.png"
    dialog_requests: list[str] = []

    class FakeFileDialog:
        @staticmethod
        def getSaveFileName(*_args: object, **_kwargs: object) -> tuple[str, str]:
            dialog_requests.append("asked")
            return (str(target), "")

    monkeypatch.setattr(preview_module, "QFileDialog", FakeFileDialog)
    warnings: list[str] = []
    monkeypatch.setattr(
        preview_module, "_warn", lambda _parent, _title, text: warnings.append(text)
    )

    dialog._save_png()

    assert warnings and "أكثر من صفحة" in warnings[0]
    assert dialog_requests == []
    assert not target.exists()
