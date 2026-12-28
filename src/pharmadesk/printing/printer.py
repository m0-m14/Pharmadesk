"""Send the generated PDF to an operating-system printer.

The PDF is the print artefact: every page is rasterised at the printer
resolution and drawn on its own page, keeping the receipt aspect ratio.

A receipt roll has no page frame, so the paper size must follow the document.
The driver is never trusted to keep its own default: :func:`ensure_page_size`
forces the PDF page size and refuses to print when the driver cannot expose a
paper at least as wide and as tall, because a silent A4 default would scale the
receipt down into a corner of the page.
"""

from __future__ import annotations

from decimal import Decimal

from PySide6.QtCore import QRectF, QSize, QSizeF
from PySide6.QtGui import QPageLayout, QPageSize, QPainter
from PySide6.QtPrintSupport import QPrinter, QPrinterInfo

from pharmadesk.printing.errors import PrinterError
from pharmadesk.printing.pdf import document_page_size_mm, open_document

#: Rendering cap: 203-300 dpi is what receipt printers resolve, and a higher
#: raster only costs memory and time.  Geometry never depends on it because the
#: scale is computed from the raster size and the page paint rect.
MAX_PRINT_DPI = 300
PAGE_SIZE_TOLERANCE_MM = Decimal("1.0")


def printer_name() -> str:
    """Default printer name, or an empty string when none is configured."""
    info = QPrinterInfo.defaultPrinter()
    return info.printerName() if not info.isNull() else ""


def _actual_size_mm(printer: QPrinter) -> tuple[Decimal, Decimal]:
    rect = printer.pageLayout().fullRect(QPageLayout.Unit.Millimeter)
    return Decimal(str(rect.width())), Decimal(str(rect.height()))


def _width_matches(actual_mm: Decimal, wanted_mm: Decimal) -> bool:
    return abs(actual_mm - wanted_mm) <= PAGE_SIZE_TOLERANCE_MM


def _size_fits(
    actual_width_mm: Decimal,
    actual_height_mm: Decimal,
    wanted_width_mm: Decimal,
    wanted_height_mm: Decimal,
) -> bool:
    """A page fits when it is the right width and not shorter than the receipt.

    A longer page is acceptable on a roll: the image is top-aligned and keeps
    its width, so nothing is scaled or cut.  A shorter page would force the
    receipt to shrink, which is exactly what must never happen silently.
    """
    return _width_matches(actual_width_mm, wanted_width_mm) and (
        actual_height_mm + PAGE_SIZE_TOLERANCE_MM >= wanted_height_mm
    )


def _supported_size(printer: QPrinter, width_mm: Decimal, height_mm: Decimal) -> QPageSize | None:
    """Closest driver-declared page size that fits the receipt, if any."""
    try:
        info = QPrinterInfo(printer)
    except (TypeError, AttributeError):  # pragma: no cover - Qt binding guard
        return None
    for size in info.supportedPageSizes():
        millimetres = size.size(QPageSize.Unit.Millimeter)
        if _size_fits(
            Decimal(str(millimetres.width())),
            Decimal(str(millimetres.height())),
            width_mm,
            height_mm,
        ):
            return size
    return None


def ensure_page_size(printer: QPrinter, width_mm: Decimal, height_mm: Decimal) -> None:
    """Make the printer paper match the receipt, or raise a printable error.

    Called after the print dialog, so a user-selected A4 is replaced by the
    document size instead of shrinking the receipt.
    """
    custom = QPageSize(
        QSizeF(float(width_mm), float(height_mm)),
        QPageSize.Unit.Millimeter,
        "PharmaDesk receipt",
    )
    printer.setPageSize(custom)
    actual_width, actual_height = _actual_size_mm(printer)
    if _size_fits(actual_width, actual_height, width_mm, height_mm):
        return

    supported = _supported_size(printer, width_mm, height_mm)
    if supported is not None:
        printer.setPageSize(supported)
        actual_width, actual_height = _actual_size_mm(printer)
        if _size_fits(actual_width, actual_height, width_mm, height_mm):
            return

    raise PrinterError(
        "مقاس ورق الطابعة "
        f"({actual_width.normalize():f} x {actual_height.normalize():f} مم) "
        "لا يطابق مقاس الإيصال "
        f"({width_mm.normalize():f} x {height_mm.normalize():f} مم). "
        "أضف مقاس الورق هذا في تعريف الطابعة (Custom Paper Size) ثم أعد المحاولة."
    )


def print_pdf(pdf: bytes, printer: QPrinter) -> int:
    """Print every PDF page on ``printer``; returns the page count."""
    document = open_document(pdf)
    width_mm, height_mm = document_page_size_mm(document)
    ensure_page_size(printer, width_mm, height_mm)

    painter = QPainter()
    if not painter.begin(printer):
        raise PrinterError("تعذر بدء الطباعة على الطابعة المحددة.")
    dpi = max(72, min(MAX_PRINT_DPI, printer.resolution()))
    try:
        for index in range(document.pageCount()):
            if index:
                printer.newPage()
            rect = printer.pageLayout().paintRectPixels(printer.resolution())
            point_size = document.pagePointSize(index)
            page_width_mm = float(point_size.width()) * 25.4 / 72.0
            page_height_mm = float(point_size.height()) * 25.4 / 72.0
            pixel_size = (
                max(1, round(page_width_mm / 25.4 * dpi)),
                max(1, round(page_height_mm / 25.4 * dpi)),
            )
            image = document.render(index, QSize(*pixel_size))
            if image.isNull():
                raise PrinterError("تعذر تجهيز صفحة PDF للطباعة.")
            scale = min(rect.width() / image.width(), rect.height() / image.height())
            width = image.width() * scale
            height = image.height() * scale
            target = QRectF(
                rect.x() + (rect.width() - width) / 2,
                rect.y(),
                width,
                height,
            )
            painter.drawImage(target, image)
    finally:
        painter.end()
    return document.pageCount()


__all__ = [
    "MAX_PRINT_DPI",
    "PAGE_SIZE_TOLERANCE_MM",
    "ensure_page_size",
    "print_pdf",
    "printer_name",
]
