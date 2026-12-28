"""Receipt printing foundations: paper definitions and the immutable document."""

from pharmadesk.application.printing.paper import (
    DEFAULT_PAPER,
    PAPER_58MM,
    PAPER_80MM,
    PAPER_A4,
    PaperError,
    PaperKind,
    PaperNotCalibratedError,
    PaperSpec,
    PaperUnsupportedError,
    paper_for,
)
from pharmadesk.application.printing.receipt_model import (
    FormattedMoney,
    FormattedQuantity,
    PharmacyInfo,
    ReceiptDocument,
    ReceiptKind,
    ReceiptLine,
    ReceiptTotals,
    SettingsReader,
    build_receipt_document,
    build_receipt_documents,
)

__all__ = [
    "DEFAULT_PAPER",
    "PAPER_58MM",
    "PAPER_80MM",
    "PAPER_A4",
    "FormattedMoney",
    "FormattedQuantity",
    "PaperError",
    "PaperKind",
    "PaperNotCalibratedError",
    "PaperSpec",
    "PaperUnsupportedError",
    "PharmacyInfo",
    "ReceiptDocument",
    "ReceiptKind",
    "ReceiptLine",
    "ReceiptTotals",
    "SettingsReader",
    "build_receipt_document",
    "build_receipt_documents",
    "paper_for",
]
