"""Failures raised by the receipt printing pipeline.

Every error carries an Arabic message that can be shown to the cashier as-is.
The sale itself is always committed before printing starts, so none of these
errors may be used to roll a sale back.
"""

from __future__ import annotations

from pharmadesk.application.errors import AppError


class PrintingError(AppError):
    """Base error for the printing pipeline, safe to show as-is."""

    code = "printing"


class WebEngineUnavailableError(PrintingError):
    """Qt WebEngine cannot render HTML in this environment."""


class ReceiptRenderError(PrintingError):
    """The HTML could not be loaded or measured."""


class ReceiptOverflowError(ReceiptRenderError):
    """Content is wider than the receipt column and would be cut horizontally."""


class PdfExportError(PrintingError):
    """Qt WebEngine did not produce a usable PDF."""


class PngExportError(PrintingError):
    """The PDF could not be rasterised to PNG."""


class PrinterError(PrintingError):
    """Sending the PDF to the operating-system printer failed."""


__all__ = [
    "PdfExportError",
    "PngExportError",
    "PrinterError",
    "PrintingError",
    "ReceiptOverflowError",
    "ReceiptRenderError",
    "WebEngineUnavailableError",
]
