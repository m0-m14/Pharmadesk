"""PDF inspection and rasterisation with QtPdf.

PNG previews are derived from the generated PDF (not from a screenshot of the
visible window), so an archived image always matches the printed document.
QtPdf ships inside the same PySide6 release as the rest of the UI stack.
"""

from __future__ import annotations

from decimal import Decimal

from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QSize
from PySide6.QtGui import QColor, QImage, QPainter
from PySide6.QtPdf import QPdfDocument

from pharmadesk.printing.errors import PdfExportError, PngExportError

POINTS_PER_INCH = Decimal(72)
MM_PER_INCH = Decimal("25.4")
DEFAULT_PNG_DPI = 203
MIN_PNG_DPI = 72
MAX_PNG_DPI = 600


def open_document(pdf: bytes) -> QPdfDocument:
    """Load PDF bytes into a QtPdf document or raise a printable error."""
    if not pdf:
        raise PdfExportError("ملف PDF فارغ.")
    document = QPdfDocument()
    # QtPdf keeps reading from the device while the document lives, so the
    # buffer must stay alive for the lifetime of the document.  The QIODevice
    # overload reports no return value; success is the Ready status.
    buffer = QBuffer(document)
    buffer.setData(QByteArray(pdf))
    buffer.open(QIODevice.OpenModeFlag.ReadOnly)
    document.load(buffer)
    if document.status() != QPdfDocument.Status.Ready:
        raise PdfExportError("ملف PDF الناتج غير صالح ولا يمكن قراءته.")
    count = int(document.pageCount())
    if count <= 0:
        raise PdfExportError("ملف PDF الناتج لا يحتوي صفحات.")
    return document


def pdf_page_count(pdf: bytes) -> int:
    """Number of pages in the PDF, used to detect a paginated roll receipt."""
    return open_document(pdf).pageCount()


def _page_size_mm(document: QPdfDocument, page: int) -> tuple[Decimal, Decimal]:
    size = document.pagePointSize(page)
    if size.width() <= 0 or size.height() <= 0:
        raise PdfExportError("حجم صفحة PDF غير صالح.")
    width = Decimal(str(size.width())) * MM_PER_INCH / POINTS_PER_INCH
    height = Decimal(str(size.height())) * MM_PER_INCH / POINTS_PER_INCH
    return width.quantize(Decimal("0.01")), height.quantize(Decimal("0.01"))


def document_page_size_mm(document: QPdfDocument, page: int = 0) -> tuple[Decimal, Decimal]:
    """Physical size of one page of an already loaded PDF, in millimetres."""
    if page < 0 or page >= document.pageCount():
        raise PdfExportError("رقم صفحة PDF خارج النطاق.")
    return _page_size_mm(document, page)


def pdf_page_size_mm(pdf: bytes, page: int = 0) -> tuple[Decimal, Decimal]:
    """Physical size of one PDF page in millimetres."""
    return document_page_size_mm(open_document(pdf), page)


def png_pixel_size(pdf: bytes, *, dpi: int = DEFAULT_PNG_DPI, page: int = 0) -> tuple[int, int]:
    """Pixel size for a PDF page rendered at ``dpi``."""
    width_mm, height_mm = pdf_page_size_mm(pdf, page)
    clamped = max(MIN_PNG_DPI, min(MAX_PNG_DPI, dpi))
    width = max(1, round(float(width_mm) / 25.4 * clamped))
    height = max(1, round(float(height_mm) / 25.4 * clamped))
    return width, height


def pdf_page_to_png(
    pdf: bytes,
    *,
    dpi: int = DEFAULT_PNG_DPI,
    page: int = 0,
    document: QPdfDocument | None = None,
) -> bytes:
    """Rasterise one PDF page to PNG bytes on a white background."""
    loaded = document if document is not None else open_document(pdf)
    if page < 0 or page >= loaded.pageCount():
        raise PngExportError("رقم صفحة PDF خارج النطاق.")
    width, height = png_pixel_size(pdf, dpi=dpi, page=page)
    image = loaded.render(page, QSize(width, height))
    if image.isNull():
        raise PngExportError("تعذر تحويل صفحة PDF إلى صورة.")

    canvas = QImage(image.size(), QImage.Format.Format_RGB32)
    canvas.fill(QColor("white"))
    painter = QPainter(canvas)
    try:
        painter.drawImage(0, 0, image)
    finally:
        painter.end()

    buffer = QBuffer()
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    # At runtime ``QImage.save`` expects the format as ``str``; the stub only
    # documents ``bytes``, so the call is ignored for the type checker.
    if not canvas.save(buffer, "PNG"):  # type: ignore[call-overload]
        raise PngExportError("تعذر ترميز الصورة بصيغة PNG.")
    return bytes(buffer.data().data())


def export_png_file(pdf: bytes, path: str, *, dpi: int = DEFAULT_PNG_DPI, page: int = 0) -> str:
    """Write one PNG page to ``path`` and return the path."""
    data = pdf_page_to_png(pdf, dpi=dpi, page=page)
    try:
        with open(path, "wb") as handle:
            handle.write(data)
    except OSError as exc:
        raise PngExportError(f"تعذر حفظ ملف الصورة: {exc}") from exc
    return path


__all__ = [
    "DEFAULT_PNG_DPI",
    "MAX_PNG_DPI",
    "MIN_PNG_DPI",
    "document_page_size_mm",
    "export_png_file",
    "open_document",
    "pdf_page_count",
    "pdf_page_size_mm",
    "pdf_page_to_png",
    "png_pixel_size",
]
