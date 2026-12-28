"""Receipt printing: HTML rendering, WebEngine measurement, PDF and PNG.

The Qt-facing modules (``engine``, ``pdf``, ``printer``, ``preview``) are left
out of this package's imports so the HTML/layout layer stays usable without a
display.  Import them explicitly when a preview or an export is needed.
"""

from pharmadesk.printing.errors import (
    PdfExportError,
    PngExportError,
    PrinterError,
    PrintingError,
    ReceiptOverflowError,
    ReceiptRenderError,
    WebEngineUnavailableError,
)
from pharmadesk.printing.html import (
    ReceiptHtmlRenderer,
    RenderedReceiptHtml,
    read_measure_script,
    render_receipt_html,
)
from pharmadesk.printing.layout import (
    ReceiptLayout,
    format_mm,
    layout_for,
    mm_to_px,
    px_to_mm,
)
from pharmadesk.printing.metrics import ReceiptMetrics, parse_metrics
from pharmadesk.printing.service import (
    PreparedReceipt,
    prepare_receipt,
    prepare_reprint_receipt,
    prepare_sale_receipt,
)

__all__ = [
    "PdfExportError",
    "PngExportError",
    "PreparedReceipt",
    "PrinterError",
    "PrintingError",
    "ReceiptHtmlRenderer",
    "ReceiptLayout",
    "ReceiptMetrics",
    "ReceiptOverflowError",
    "ReceiptRenderError",
    "RenderedReceiptHtml",
    "WebEngineUnavailableError",
    "format_mm",
    "layout_for",
    "mm_to_px",
    "parse_metrics",
    "prepare_receipt",
    "prepare_reprint_receipt",
    "prepare_sale_receipt",
    "px_to_mm",
    "read_measure_script",
    "render_receipt_html",
]
