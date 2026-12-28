"""Geometry of a receipt page in millimetres.

CSS defines the pixel as exactly 1/96 inch, so a CSS pixel maps to
``25.4 / 96`` millimetres.  That conversion lets the browser measurement drive
the physical PDF page size without any financial or layout guesswork.

The nominal paper width is *not* the printable width.  For receipt rolls the
content column uses the calibrated ``printable_width_mm`` when the printer has
been measured; otherwise it falls back to the nominal width minus a documented
side margin and the layout is reported as **unverified**.  A4 is a fixed page
format: 210 x 297 mm with 15 mm margins, so no calibration is involved.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal
from typing import Literal

from pharmadesk.application.printing.paper import PaperKind, PaperSpec

CSS_PX_PER_INCH = Decimal(96)
MM_PER_INCH = Decimal("25.4")
PX_TO_MM = MM_PER_INCH / CSS_PX_PER_INCH

#: Minimum physical height of a roll receipt page, so a two-line receipt is
#: still a normal ticket instead of a sliver.
MIN_ROLL_PAGE_HEIGHT_MM = Decimal("40")

#: Added to the measured content height so sub-pixel rounding can never cut the
#: bottom rule of the receipt.
PAGE_HEIGHT_SAFETY_MM = Decimal("2")

#: Extra height added on each print retry when Chromium paginates a roll.
PAGE_RETRY_STEP_MM = Decimal("5")

#: Space kept free on both sides of the printable area before calibration.
ROLL_SIDE_MARGIN_MM = Decimal("3")

#: Standard A4 margins used for the page layout.
A4_MARGIN_MM = Decimal("15")
A4_WIDTH_MM = Decimal("210")
A4_HEIGHT_MM = Decimal("297")

PaperMode = Literal["roll", "page"]


def px_to_mm(pixels: Decimal | float | int) -> Decimal:
    """Convert CSS pixels to millimetres using the 96 dpi CSS definition."""
    if isinstance(pixels, float):
        return Decimal(str(pixels)) * PX_TO_MM
    return Decimal(pixels) * PX_TO_MM


def mm_to_px(millimetres: Decimal | float | int) -> Decimal:
    """Convert millimetres to CSS pixels using the 96 dpi CSS definition."""
    if isinstance(millimetres, float):
        return Decimal(str(millimetres)) / PX_TO_MM
    return Decimal(millimetres) / PX_TO_MM


def format_mm(value: Decimal) -> str:
    """Render a millimetre value without exponent notation and trailing zeros."""
    text = format(value.quantize(Decimal("0.01")).normalize(), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


@dataclass(frozen=True, slots=True)
class ReceiptLayout:
    """Resolved page geometry for one receipt document."""

    paper: PaperSpec
    mode: PaperMode
    media_width_mm: Decimal
    media_height_mm: Decimal | None
    content_width_mm: Decimal
    content_padding_mm: Decimal
    width_verified: bool
    #: Physical page margin, applied by the PDF page layout to every page.
    #: Zero for rolls; ``A4_MARGIN_MM`` for A4.
    page_margin_mm: Decimal = Decimal(0)

    def __post_init__(self) -> None:
        if self.content_width_mm <= 0:
            raise ValueError("content width must be positive")
        if self.content_width_mm > self.media_width_mm:
            raise ValueError("content width must fit inside the media width")
        if self.media_height_mm is not None and self.media_height_mm <= 0:
            raise ValueError("media height must be positive")
        if self.mode == "page" and self.media_height_mm is None:
            raise ValueError("a page layout needs a fixed height")
        if self.page_margin_mm < 0:
            raise ValueError("page margin must not be negative")
        if self.content_width_mm + 2 * self.page_margin_mm > self.media_width_mm:
            raise ValueError("content width and page margins must fit inside the media width")

    @property
    def is_roll(self) -> bool:
        return self.mode == "roll"

    @property
    def uses_nominal_width_only(self) -> bool:
        """True when no calibrated printable width was available."""
        return not self.width_verified

    def page_height_mm(self, content_height_px: Decimal | float) -> Decimal:
        """Physical page height for the measured content.

        A page format keeps its fixed height; a roll grows with its content,
        never shrinks below :data:`MIN_ROLL_PAGE_HEIGHT_MM`, and is rounded up
        to a tenth of a millimetre after adding the safety margin.
        """
        if self.media_height_mm is not None:
            return self.media_height_mm
        raw = px_to_mm(content_height_px) + PAGE_HEIGHT_SAFETY_MM
        tenths = (raw * 10).to_integral_value(rounding=ROUND_CEILING)
        height = (tenths / 10).quantize(Decimal("0.1"))
        return max(MIN_ROLL_PAGE_HEIGHT_MM, height)

    def describe(self, height_mm: Decimal) -> str:
        """Human readable physical size, used by the preview information line."""
        return (
            f"{format_mm(self.media_width_mm)} \u00d7 {format_mm(height_mm)} مم"
            f" ({self.paper.label_ar})"
        )


def layout_for(paper: PaperSpec) -> ReceiptLayout:
    """Resolve the page geometry of a paper definition.

    A4 is handled as a standard page because sheet margins are known and no
    printer calibration applies; the owner decision ``OD-02`` still keeps it
    outside the thermal-receipt target.
    """
    if paper.kind is PaperKind.A4:
        content = A4_WIDTH_MM - 2 * A4_MARGIN_MM
        return ReceiptLayout(
            paper=paper,
            mode="page",
            media_width_mm=A4_WIDTH_MM,
            media_height_mm=A4_HEIGHT_MM,
            content_width_mm=content,
            content_padding_mm=Decimal(0),
            width_verified=True,
            page_margin_mm=A4_MARGIN_MM,
        )
    if not paper.printing_enabled:
        raise ValueError(f"paper {paper.kind.value} is not enabled for printing")

    nominal = paper.nominal_width_mm
    if paper.printable_width_mm is not None:
        content = paper.printable_width_mm
        verified = True
    else:
        content = nominal - 2 * ROLL_SIDE_MARGIN_MM
        verified = False
    if content <= 0:
        raise ValueError("computed content width must be positive")
    return ReceiptLayout(
        paper=paper,
        mode="roll",
        media_width_mm=nominal,
        media_height_mm=None,
        content_width_mm=content,
        content_padding_mm=Decimal(2),
        width_verified=verified,
    )


__all__ = [
    "A4_HEIGHT_MM",
    "A4_MARGIN_MM",
    "A4_WIDTH_MM",
    "CSS_PX_PER_INCH",
    "MIN_ROLL_PAGE_HEIGHT_MM",
    "MM_PER_INCH",
    "PAGE_HEIGHT_SAFETY_MM",
    "PAGE_RETRY_STEP_MM",
    "PX_TO_MM",
    "ROLL_SIDE_MARGIN_MM",
    "PaperMode",
    "ReceiptLayout",
    "format_mm",
    "layout_for",
    "mm_to_px",
    "px_to_mm",
]
