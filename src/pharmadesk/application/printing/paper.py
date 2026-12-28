"""Paper definitions for receipts.

A receipt roll is sold by its *nominal* width (58 mm or 80 mm), but a printer can
only place dots inside a narrower *printable* area.  The nominal width is never
treated as the printable width here: ``printable_width_mm`` starts as ``None``
and is filled only after a physical calibration of the target printer.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
from enum import StrEnum


class PaperKind(StrEnum):
    """Stable identifiers stored in settings and printed in diagnostics."""

    MM80 = "80mm"
    MM58 = "58mm"
    A4 = "a4"


class PaperError(Exception):
    """Base error for paper definitions."""


class PaperUnsupportedError(PaperError):
    """The paper size is known but not supported for printing yet."""


class PaperNotCalibratedError(PaperError):
    """A print layout was requested before the printer was calibrated."""


class PaperCalibrationError(PaperError):
    """A stored calibration value cannot be used as a printable width."""


@dataclass(frozen=True, slots=True)
class PaperSpec:
    """A paper size with an explicit nominal/printable separation.

    ``reference_printable_width_mm`` is an engineering starting point (72 mm on
    an 80 mm roll, 48 mm on a 58 mm roll at 203 dpi).  It is deliberately not
    used for layout: only ``printable_width_mm``, set through
    :meth:`with_printable_width` after measuring the real printer, may be used.
    """

    kind: PaperKind
    label_ar: str
    nominal_width_mm: Decimal
    reference_printable_width_mm: Decimal | None = None
    printable_width_mm: Decimal | None = None
    printing_enabled: bool = True

    def __post_init__(self) -> None:
        if self.nominal_width_mm <= 0:
            raise ValueError("nominal paper width must be positive")
        if self.reference_printable_width_mm is not None and not (
            Decimal(0) < self.reference_printable_width_mm <= self.nominal_width_mm
        ):
            raise ValueError("reference printable width must be inside the nominal width")
        if self.printable_width_mm is not None:
            if not self.printing_enabled:
                raise ValueError("an unsupported paper size cannot be calibrated")
            if not Decimal(0) < self.printable_width_mm <= self.nominal_width_mm:
                raise ValueError("printable width must be inside the nominal width")

    @property
    def is_calibrated(self) -> bool:
        return self.printable_width_mm is not None

    @property
    def is_print_ready(self) -> bool:
        return self.printing_enabled and self.is_calibrated

    def require_printable_width(self) -> Decimal:
        """Return the calibrated printable width or refuse to lay out a receipt."""
        if not self.printing_enabled:
            raise PaperUnsupportedError(f"paper {self.kind.value} does not support printing yet")
        if self.printable_width_mm is None:
            raise PaperNotCalibratedError(
                f"paper {self.kind.value} needs a physical calibration first"
            )
        return self.printable_width_mm

    def with_printable_width(self, printable_width_mm: Decimal | float) -> PaperSpec:
        """Return a calibrated copy; the original spec is never mutated."""
        if isinstance(printable_width_mm, float):
            raise TypeError("float is forbidden in paper measurements")
        return replace(self, printable_width_mm=Decimal(printable_width_mm))


def parse_printable_width(text: str | None, nominal_width_mm: Decimal) -> Decimal | None:
    """Parse a stored calibration value; empty or missing means *not calibrated*.

    Nothing is inferred: a blank setting never becomes the nominal width, so an
    uncalibrated printer keeps the documented conservative fallback layout.
    """
    cleaned = (text or "").strip().replace(",", ".")
    if not cleaned:
        return None
    try:
        value = Decimal(cleaned)
    except (InvalidOperation, ValueError) as exc:
        raise PaperCalibrationError("عرض الطباعة يجب أن يكون رقمًا بالمليمتر.") from exc
    if not value.is_finite() or not (Decimal(0) < value <= nominal_width_mm):
        raise PaperCalibrationError(
            f"عرض الطباعة يجب أن يكون أكبر من صفر ولا يزيد عن {nominal_width_mm} مم."
        )
    return value


PAPER_80MM = PaperSpec(
    kind=PaperKind.MM80,
    label_ar="80 مم",
    nominal_width_mm=Decimal("80"),
    reference_printable_width_mm=Decimal("72"),
)

PAPER_58MM = PaperSpec(
    kind=PaperKind.MM58,
    label_ar="58 مم",
    nominal_width_mm=Decimal("58"),
    reference_printable_width_mm=Decimal("48"),
)

# Owner decision OD-02 keeps A4 as an optional second format; it is not a
# receipt printer target in this phase, so printing is explicitly disabled.
PAPER_A4 = PaperSpec(
    kind=PaperKind.A4,
    label_ar="A4",
    nominal_width_mm=Decimal("210"),
    printing_enabled=False,
)

DEFAULT_PAPER = PAPER_80MM

_PAPERS_BY_KIND: dict[PaperKind, PaperSpec] = {
    spec.kind: spec for spec in (PAPER_80MM, PAPER_58MM, PAPER_A4)
}


def paper_for(kind: PaperKind | str) -> PaperSpec:
    """Resolve a stable paper key to its definition."""
    try:
        resolved = PaperKind(kind)
    except ValueError as exc:
        raise ValueError(f"unknown paper size: {kind}") from exc
    return _PAPERS_BY_KIND[resolved]


__all__ = [
    "DEFAULT_PAPER",
    "PAPER_58MM",
    "PAPER_80MM",
    "PAPER_A4",
    "PaperCalibrationError",
    "PaperError",
    "PaperKind",
    "PaperNotCalibratedError",
    "PaperSpec",
    "PaperUnsupportedError",
    "paper_for",
    "parse_printable_width",
]
