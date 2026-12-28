"""Printing a PDF through QPrinter's PDF device (not a real printer)."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest
from PySide6.QtCore import QSize, QSizeF
from PySide6.QtGui import QColor, QImage, QPageLayout, QPageSize, QPainter, QPdfWriter
from PySide6.QtPrintSupport import QPrinter

from pharmadesk.printing import printer as printer_module
from pharmadesk.printing.errors import PdfExportError, PrinterError
from pharmadesk.printing.pdf import open_document, pdf_page_count, pdf_page_size_mm
from pharmadesk.printing.printer import ensure_page_size, print_pdf

PAGE_WIDTH_MM = 80.0
PAGE_HEIGHT_MM = 60.0


def _page_size() -> QPageSize:
    return QPageSize(QSizeF(PAGE_WIDTH_MM, PAGE_HEIGHT_MM), QPageSize.Unit.Millimeter)


def _source_pdf(path: Path, pages: int) -> bytes:
    writer = QPdfWriter(str(path))
    writer.setPageSize(_page_size())
    writer.setResolution(300)
    painter = QPainter(writer)
    try:
        for page in range(pages):
            if page:
                writer.newPage()
            rect = writer.pageLayout().paintRectPixels(300)
            painter.fillRect(rect.x(), rect.y(), rect.width(), rect.height() // 2, QColor("black"))
    finally:
        painter.end()
    return path.read_bytes()


def _pdf_printer(path: Path) -> QPrinter:
    printer = QPrinter(QPrinter.PrinterMode.HighResolution)
    printer.setOutputFormat(QPrinter.OutputFormat.PdfFormat)
    printer.setOutputFileName(str(path))
    printer.setPageSize(_page_size())
    printer.setResolution(203)
    return printer


@pytest.fixture(autouse=True)
def _qt_application(qapp: object) -> None:
    del qapp


@pytest.mark.parametrize("pages", [1, 2])
def test_print_pdf_writes_every_page_to_the_output_device(tmp_path: Path, pages: int) -> None:
    source = _source_pdf(tmp_path / "source.pdf", pages)
    target = tmp_path / "printed.pdf"

    printed = print_pdf(source, _pdf_printer(target))

    assert printed == pages
    assert target.is_file() and target.stat().st_size > 0
    output = target.read_bytes()
    assert pdf_page_count(output) == pages
    width, height = pdf_page_size_mm(output)
    assert abs(float(width) - PAGE_WIDTH_MM) <= 1.0
    assert abs(float(height) - PAGE_HEIGHT_MM) <= 1.0


def test_print_pdf_draws_the_page_content(tmp_path: Path) -> None:
    source = _source_pdf(tmp_path / "source.pdf", 1)
    target = tmp_path / "printed.pdf"

    print_pdf(source, _pdf_printer(target))

    document = open_document(target.read_bytes())
    rendered = document.render(0, QSize(80, 60))
    assert not rendered.isNull()
    # QtPdf renders transparent PDF areas as black; compose on white like the
    # PNG export path so the sampled colours reflect the printed content.
    image = QImage(rendered.size(), QImage.Format.Format_RGB32)
    image.fill(QColor("white"))
    painter = QPainter(image)
    try:
        painter.drawImage(0, 0, rendered)
    finally:
        painter.end()
    colors = {image.pixelColor(x, y).name() for x in range(0, 80, 7) for y in range(0, 60, 7)}
    assert "#000000" in colors
    assert "#ffffff" in colors


def test_invalid_pdf_fails_before_the_print_device_is_used(tmp_path: Path) -> None:
    target = tmp_path / "printed.pdf"

    with pytest.raises(PdfExportError):
        print_pdf(b"not a pdf", _pdf_printer(target))

    assert not target.exists() or target.stat().st_size == 0


def test_a4_printer_default_is_replaced_by_the_receipt_size(tmp_path: Path) -> None:
    # M-4: the driver default must never shrink the receipt into an A4 corner.
    source = _source_pdf(tmp_path / "source.pdf", 1)
    target = tmp_path / "printed.pdf"
    printer = _pdf_printer(target)
    printer.setPageSize(QPageSize(QPageSize.PageSizeId.A4))

    print_pdf(source, printer)

    width, height = pdf_page_size_mm(target.read_bytes())
    assert abs(float(width) - PAGE_WIDTH_MM) <= 1.0
    assert float(height) >= PAGE_HEIGHT_MM - 1.0


def test_ensure_page_size_accepts_a_custom_roll_size(tmp_path: Path) -> None:
    printer = _pdf_printer(tmp_path / "probe.pdf")

    ensure_page_size(printer, Decimal("80"), Decimal("100"))

    rect = printer.pageLayout().fullRect(QPageLayout.Unit.Millimeter)
    assert abs(rect.width() - 80.0) <= 1.0
    assert rect.height() >= 99.0


def test_ensure_page_size_uses_a_driver_supported_size(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    printer = _pdf_printer(tmp_path / "probe.pdf")
    state: dict[str, tuple[Decimal, Decimal]] = {"size": (Decimal("210"), Decimal("297"))}

    def fake_actual(_printer: QPrinter) -> tuple[Decimal, Decimal]:
        return state["size"]

    def fake_supported(_printer: QPrinter, _width: Decimal, _height: Decimal) -> QPageSize:
        state["size"] = (Decimal("80"), Decimal("120"))
        return QPageSize(QSizeF(80.0, 120.0), QPageSize.Unit.Millimeter)

    monkeypatch.setattr(printer_module, "_actual_size_mm", fake_actual)
    monkeypatch.setattr(printer_module, "_supported_size", fake_supported)

    ensure_page_size(printer, Decimal("80"), Decimal("100"))

    assert state["size"] == (Decimal("80"), Decimal("120"))


def test_ensure_page_size_refuses_a_printer_that_cannot_match(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    printer = _pdf_printer(tmp_path / "probe.pdf")
    monkeypatch.setattr(
        printer_module, "_actual_size_mm", lambda _printer: (Decimal("210"), Decimal("297"))
    )
    monkeypatch.setattr(printer_module, "_supported_size", lambda *_args: None)

    with pytest.raises(PrinterError, match="Custom Paper Size"):
        ensure_page_size(printer, Decimal("80"), Decimal("100"))
