"""Build printable receipts from persisted sales.

A receipt document is created only from :class:`SaleDetail` (the persisted
snapshot returned by ``SalesService.get_sale``).  The immediate checkout path
may pass the cash change recorded on the checkout result; a reprint uses the
change stored on the sale.  Nothing is invented and no total is recalculated
anywhere in this module.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace

from pharmadesk.application.permissions import SALES_REPRINT, Actor, require
from pharmadesk.application.printing.paper import (
    PAPER_58MM,
    PAPER_80MM,
    PAPER_A4,
    PaperCalibrationError,
    PaperKind,
    PaperSpec,
    parse_printable_width,
)
from pharmadesk.application.printing.receipt_model import (
    PharmacyInfo,
    ReceiptDocument,
    ReceiptKind,
    build_receipt_document,
)
from pharmadesk.application.sales_service import SalesService
from pharmadesk.application.settings_service import SettingsService
from pharmadesk.domain.money import Money
from pharmadesk.printing.html import ReceiptHtmlRenderer
from pharmadesk.printing.layout import ReceiptLayout, layout_for
from pharmadesk.printing.sale_time import sale_time_offset_minutes

LOGGER = logging.getLogger("pharmadesk.printing")

#: Paper choices offered by the preview (OD-02: 80 mm first, A4 optional).
PAPER_CHOICES: tuple[PaperSpec, ...] = (PAPER_80MM, PAPER_58MM, PAPER_A4)

#: One calibration setting per roll width, so 58 mm and 80 mm are independent.
CALIBRATION_KEYS: dict[PaperKind, str] = {
    PaperKind.MM80: "receipt.printable_width_80mm",
    PaperKind.MM58: "receipt.printable_width_58mm",
}


def receipt_papers(settings: SettingsService) -> tuple[PaperSpec, ...]:
    """Paper choices with any saved printable width applied.

    Nothing is inferred: a blank setting leaves the paper uncalibrated, and the
    layout keeps reporting that the width is unverified.  An unreadable stored
    value is ignored (with a log entry) rather than blocking the receipt.
    """
    papers: list[PaperSpec] = []
    for paper in (PAPER_80MM, PAPER_58MM):
        key = CALIBRATION_KEYS[paper.kind]
        try:
            width = parse_printable_width(settings.get_str(key), paper.nominal_width_mm)
        except PaperCalibrationError:
            LOGGER.warning("ignoring invalid printable width in setting %s", key)
            width = None
        papers.append(paper if width is None else paper.with_printable_width(width))
    papers.append(PAPER_A4)
    return tuple(papers)


@dataclass(frozen=True, slots=True)
class PreparedReceipt:
    """Everything the preview and the renderer need, independent of Qt."""

    document: ReceiptDocument
    html: str
    layout: ReceiptLayout
    utc_offset_minutes: int | None = None
    papers: tuple[PaperSpec, ...] = PAPER_CHOICES

    def with_paper(self, paper: PaperSpec) -> PreparedReceipt:
        """Return the same receipt laid out for another paper size."""
        return prepare_receipt(
            self.document,
            paper=paper,
            utc_offset_minutes=self.utc_offset_minutes,
            papers=self.papers,
        )


def prepare_receipt(
    document: ReceiptDocument,
    *,
    paper: PaperSpec | None = None,
    utc_offset_minutes: int | None = None,
    papers: tuple[PaperSpec, ...] | None = None,
    renderer: ReceiptHtmlRenderer | None = None,
) -> PreparedReceipt:
    """Lay out and render one document, optionally on another paper size."""
    choices = papers if papers is not None else PAPER_CHOICES
    if paper is None:
        paper = next(
            (item for item in choices if item.kind is document.paper.kind),
            document.paper,
        )
    resolved = replace(document, paper=paper)
    layout = layout_for(resolved.paper)
    rendered = (renderer or ReceiptHtmlRenderer()).render(
        resolved,
        layout=layout,
        utc_offset_minutes=utc_offset_minutes,
    )
    return PreparedReceipt(
        document=resolved,
        html=rendered.html,
        layout=rendered.layout,
        utc_offset_minutes=utc_offset_minutes,
        papers=choices,
    )


def _settings_bool(settings: SettingsService, key: str, default: bool) -> bool:
    getter = getattr(settings, "get_bool", None)
    if callable(getter):
        return bool(getter(key, default))
    raw = settings.get_str(key, "1" if default else "0")
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def _document_from_sale(
    sales: SalesService,
    settings: SettingsService,
    actor: Actor,
    sale_id: int,
    *,
    kind: ReceiptKind,
    change_amount: Money | None,
    paper: PaperSpec | None,
) -> ReceiptDocument:
    sale = sales.get_sale(sale_id, actor=actor)
    pharmacy = PharmacyInfo.from_settings(settings)
    document = build_receipt_document(
        sale,
        pharmacy=pharmacy,
        footer=settings.get_str("receipt.footer"),
        kind=kind,
        change_amount=change_amount,
        show_tax=_settings_bool(settings, "receipt.show_tax", True),
        show_discount=_settings_bool(settings, "receipt.show_discount", True),
    )
    return document if paper is None else replace(document, paper=paper)


def _offset_for(document: ReceiptDocument, utc_offset_minutes: int | None) -> int | None:
    """Offset of the sale instant, not of the printing moment (L-3)."""
    if utc_offset_minutes is not None:
        return utc_offset_minutes
    return sale_time_offset_minutes(document.sold_at)


def prepare_sale_receipt(
    sales: SalesService,
    settings: SettingsService,
    actor: Actor,
    *,
    sale_id: int,
    change_amount: Money | None = None,
    paper: PaperSpec | None = None,
    utc_offset_minutes: int | None = None,
) -> PreparedReceipt:
    """Prepare the receipt printed right after a successful checkout."""
    document = _document_from_sale(
        sales,
        settings,
        actor,
        sale_id,
        kind=ReceiptKind.SALE,
        change_amount=change_amount,
        paper=paper,
    )
    return prepare_receipt(
        document,
        utc_offset_minutes=_offset_for(document, utc_offset_minutes),
        papers=receipt_papers(settings),
    )


def prepare_reprint_receipt(
    sales: SalesService,
    settings: SettingsService,
    actor: Actor,
    *,
    sale_id: int,
    paper: PaperSpec | None = None,
    utc_offset_minutes: int | None = None,
) -> PreparedReceipt:
    """Prepare a historical reprint; requires the existing ``SALES_REPRINT``.

    The reprint reproduces the cash change stored on the sale's payment
    (``SaleDetail.change_amount``); it never invents an amount.  Each
    successful reprint is recorded in the audit trail.
    """
    require(actor, SALES_REPRINT)
    document = _document_from_sale(
        sales,
        settings,
        actor,
        sale_id,
        kind=ReceiptKind.REPRINT,
        change_amount=None,
        paper=paper,
    )
    prepared = prepare_receipt(
        document,
        utc_offset_minutes=_offset_for(document, utc_offset_minutes),
        papers=receipt_papers(settings),
    )
    sales.record_receipt_reprint(sale_id, actor=actor)
    return prepared


__all__ = [
    "CALIBRATION_KEYS",
    "PAPER_CHOICES",
    "PreparedReceipt",
    "prepare_receipt",
    "prepare_reprint_receipt",
    "prepare_sale_receipt",
    "receipt_papers",
]
