"""Real Qt WebEngine render: measurement, PDF geometry, PNG (slow)."""

from __future__ import annotations

from decimal import Decimal

import pytest

from pharmadesk.application.dto import SaleDetail, SaleLineRow
from pharmadesk.application.printing.paper import PAPER_58MM, PAPER_80MM, PAPER_A4, PaperSpec
from pharmadesk.application.printing.receipt_model import PharmacyInfo, build_receipt_document
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.printing.engine import PdfExport, ReceiptEngine
from pharmadesk.printing.layout import px_to_mm
from pharmadesk.printing.pdf import (
    pdf_page_count,
    pdf_page_size_mm,
    pdf_page_to_png,
    png_pixel_size,
)
from pharmadesk.printing.service import PreparedReceipt, prepare_receipt

pytestmark = pytest.mark.slow


@pytest.fixture(autouse=True)
def _qt_application(qapp: object) -> None:
    """Qt WebEngine is imported lazily after the shared QApplication exists."""
    del qapp


def _line(index: int) -> SaleLineRow:
    return SaleLineRow(
        id=index,
        product_id=100 + index,
        product_name=f"صنف طويل الاسم رقم {index} — شراب 120 مل بتركيز 250 مجم/5 مل",
        unit_name="علبة",
        qty_units=Quantity("2"),
        qty_base=Quantity("2"),
        unit_price=Money("25.00"),
        line_discount=Money("0"),
        line_tax=Money("0"),
        line_total=Money("50.00"),
        unit_cost_wac=Money("10.00"),
        cost_total=Money("20.00"),
        returned_base=Quantity.zero(),
    )


def _detail(lines: int) -> SaleDetail:
    total = Money(Decimal("50.00") * lines)
    return SaleDetail(
        id=1,
        doc_no="SAL-2026-000001",
        uid="sale-uid-1",
        business_date="2026-11-18",
        created_at="2026-11-18T10:15:00+00:00",
        customer_id=None,
        customer_name="",
        cashier_name="مدير النظام",
        type="cash",
        subtotal=total,
        line_discount_total=Money("0"),
        invoice_discount=Money("0"),
        tax_total=Money("0"),
        rounding_adj=Money("0"),
        total=total,
        paid_total=total,
        due_total=Money("0"),
        payment_status="paid",
        status="posted",
        notes="",
        lines=tuple(_line(index) for index in range(1, lines + 1)),
        payments=(("cash", total),),
    )


def _prepared(lines: int, paper: PaperSpec = PAPER_80MM) -> PreparedReceipt:
    document = build_receipt_document(
        _detail(lines),
        pharmacy=PharmacyInfo(name="صيدلية النور", phone="0222222222", address="القاهرة"),
        footer="شكرًا لتعاملكم معنا",
        paper=paper,
    )
    return prepare_receipt(document)


def _assert_not_clipped(export: PdfExport) -> None:
    measured = px_to_mm(export.metrics.height_px)
    assert export.page_height_mm >= measured
    assert export.metrics.overflows_horizontally is False


def _ink_margins(pdf: bytes, page: int = 0) -> tuple[float, float, float, float]:
    """Measure the real ink margins of a rendered PDF page in millimetres.

    The page is rasterised at 8 px/mm (about 203 dpi) and the outermost dark
    pixel is located on each side.  Sampling every second pixel keeps the scan
    fast; the resulting resolution of 0.25 mm is well inside the 0.5 mm
    acceptance tolerance.
    """
    from PySide6.QtCore import QSize
    from PySide6.QtGui import QColor, QImage, QPainter

    from pharmadesk.printing.pdf import open_document

    width_mm, height_mm = pdf_page_size_mm(pdf, page)
    ppm = 8.0
    document = open_document(pdf)
    rendered = document.render(
        page,
        QSize(max(1, int(float(width_mm) * ppm)), max(1, int(float(height_mm) * ppm))),
    )
    canvas = QImage(rendered.size(), QImage.Format.Format_RGB32)
    canvas.fill(QColor("white"))
    painter = QPainter(canvas)
    try:
        painter.drawImage(0, 0, rendered)
    finally:
        painter.end()

    def dark(x: int, y: int) -> bool:
        return canvas.pixelColor(x, y).value() < 200

    columns = [
        x
        for x in range(0, canvas.width(), 2)
        if any(dark(x, y) for y in range(0, canvas.height(), 2))
    ]
    rows = [
        y
        for y in range(0, canvas.height(), 2)
        if any(dark(x, y) for x in range(0, canvas.width(), 2))
    ]
    assert columns and rows, "the rendered page is blank"
    return (
        columns[0] / ppm,
        (canvas.width() - 1 - columns[-1]) / ppm,
        rows[0] / ppm,
        (canvas.height() - 1 - rows[-1]) / ppm,
    )


def test_single_item_roll_receipt_is_one_page_pdf_and_png() -> None:
    prepared = _prepared(1)
    export = ReceiptEngine().export_pdf(prepared)

    assert export.page_count == 1
    assert export.pdf.startswith(b"%PDF")
    assert pdf_page_count(export.pdf) == 1
    width_mm, height_mm = pdf_page_size_mm(export.pdf)
    assert abs(width_mm - PAPER_80MM.nominal_width_mm) <= Decimal("0.5")
    assert height_mm == export.page_height_mm
    assert export.metrics.width_mm > 0
    _assert_not_clipped(export)

    png = pdf_page_to_png(export.pdf)
    assert png.startswith(b"\x89PNG\r\n\x1a\n")
    expected = png_pixel_size(export.pdf, dpi=203)
    assert expected[0] > 0 and expected[1] > 0


def test_many_items_grow_the_page_instead_of_clipping() -> None:
    short = ReceiptEngine().export_pdf(_prepared(1))
    long = ReceiptEngine().export_pdf(_prepared(40))

    assert long.page_count == 1
    assert long.page_height_mm > short.page_height_mm
    assert long.metrics.height_px > short.metrics.height_px
    _assert_not_clipped(long)


def test_58mm_receipt_keeps_the_narrow_paper_width() -> None:
    export = ReceiptEngine().export_pdf(_prepared(5, PAPER_58MM))

    assert export.page_count == 1
    width_mm, height_mm = pdf_page_size_mm(export.pdf)
    assert abs(width_mm - PAPER_58MM.nominal_width_mm) <= Decimal("0.5")
    assert height_mm == export.page_height_mm
    _assert_not_clipped(export)


def test_a4_receipt_keeps_the_standard_page() -> None:
    export = ReceiptEngine().export_pdf(_prepared(10, PAPER_A4))

    assert export.page_count == 1
    width_mm, height_mm = pdf_page_size_mm(export.pdf)
    assert abs(width_mm - Decimal("210")) <= Decimal("0.5")
    assert abs(height_mm - Decimal("297")) <= Decimal("0.5")
    assert export.layout.page_height_mm(0) == Decimal("297")


def test_a4_long_content_paginates_instead_of_being_cut() -> None:
    export = ReceiptEngine().export_pdf(_prepared(80, PAPER_A4))

    assert export.page_count > 1
    for page in range(export.page_count):
        width_mm, height_mm = pdf_page_size_mm(export.pdf, page)
        assert abs(width_mm - Decimal("210")) <= Decimal("0.5")
        assert abs(height_mm - Decimal("297")) <= Decimal("0.5")


def test_measured_width_matches_the_layout_column() -> None:
    prepared = _prepared(3)
    metrics = ReceiptEngine().measure(prepared)

    assert metrics.width_mm.quantize(Decimal("0.1")) == prepared.layout.content_width_mm
    assert metrics.fonts_ready is True
    assert metrics.images_ready is True
    assert metrics.overflows_horizontally is False


@pytest.mark.parametrize("paper", [PAPER_80MM, PAPER_58MM], ids=["80mm", "58mm"])
def test_roll_receipt_content_is_centred_in_the_real_pdf(paper: PaperSpec) -> None:
    export = ReceiptEngine().export_pdf(_prepared(3, paper))

    left, right, top, _bottom = _ink_margins(export.pdf)

    assert left > 1.0 and right > 1.0
    assert abs(left - right) <= 0.5
    assert top > 0.5
    assert export.metrics.overflows_horizontally is False


def test_a4_content_starts_at_the_documented_15mm_margin() -> None:
    export = ReceiptEngine().export_pdf(_prepared(10, PAPER_A4))

    left, right, top, _bottom = _ink_margins(export.pdf)

    assert abs(left - 15.0) <= 0.8
    assert abs(right - 15.0) <= 0.8
    assert top >= 14.5


def test_every_a4_page_respects_the_15mm_margins() -> None:
    export = ReceiptEngine().export_pdf(_prepared(80, PAPER_A4))

    assert export.page_count > 1
    for page in range(export.page_count):
        left, right, top, _bottom = _ink_margins(export.pdf, page)
        assert left >= 14.5, f"page {page} content crossed the left margin"
        assert right >= 14.5, f"page {page} content crossed the right margin"
        assert top >= 14.5, f"page {page} content crossed the top margin"

    first_left, first_right, _, _ = _ink_margins(export.pdf, 0)
    assert abs(first_left - 15.0) <= 0.8
    assert abs(first_right - 15.0) <= 0.8
