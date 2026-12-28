"""Paper definitions: nominal width is never silently used as printable width."""

from __future__ import annotations

from decimal import Decimal

import pytest

from pharmadesk.application.printing.paper import (
    DEFAULT_PAPER,
    PAPER_58MM,
    PAPER_80MM,
    PAPER_A4,
    PaperCalibrationError,
    PaperKind,
    PaperNotCalibratedError,
    PaperSpec,
    PaperUnsupportedError,
    paper_for,
    parse_printable_width,
)


def test_eighty_millimetres_is_the_default_and_starts_uncalibrated() -> None:
    assert DEFAULT_PAPER is PAPER_80MM
    assert PAPER_80MM.kind is PaperKind.MM80
    assert PAPER_80MM.nominal_width_mm == Decimal("80")
    assert PAPER_80MM.reference_printable_width_mm == Decimal("72")
    assert PAPER_80MM.printable_width_mm is None
    assert PAPER_80MM.is_calibrated is False
    assert PAPER_80MM.is_print_ready is False
    assert PAPER_80MM.printing_enabled is True


def test_fifty_eight_millimetres_is_an_additional_size() -> None:
    assert PAPER_58MM.kind is PaperKind.MM58
    assert PAPER_58MM.nominal_width_mm == Decimal("58")
    assert PAPER_58MM.reference_printable_width_mm == Decimal("48")
    assert PAPER_58MM.printable_width_mm is None
    assert PAPER_58MM.is_calibrated is False


def test_a4_is_known_but_not_print_enabled() -> None:
    assert PAPER_A4.kind is PaperKind.A4
    assert PAPER_A4.nominal_width_mm == Decimal("210")
    assert PAPER_A4.printing_enabled is False
    assert PAPER_A4.is_print_ready is False
    with pytest.raises(PaperUnsupportedError):
        PAPER_A4.require_printable_width()


def test_layout_is_refused_before_calibration() -> None:
    with pytest.raises(PaperNotCalibratedError):
        PAPER_80MM.require_printable_width()
    with pytest.raises(PaperNotCalibratedError):
        PaperSpec(
            kind=PaperKind.MM80,
            label_ar="80 مم",
            nominal_width_mm=Decimal("80"),
        ).require_printable_width()


def test_calibration_returns_a_new_spec_and_keeps_the_original_untouched() -> None:
    calibrated = PAPER_58MM.with_printable_width(Decimal("47.5"))

    assert calibrated is not PAPER_58MM
    assert calibrated.printable_width_mm == Decimal("47.5")
    assert calibrated.is_calibrated is True
    assert calibrated.is_print_ready is True
    assert calibrated.require_printable_width() == Decimal("47.5")
    assert calibrated.nominal_width_mm == Decimal("58")

    # The module-level definition stays uncalibrated for every other printer.
    assert PAPER_58MM.printable_width_mm is None
    assert PAPER_58MM.is_calibrated is False


def test_calibration_rejects_floats_and_out_of_range_widths() -> None:
    with pytest.raises(TypeError):
        PAPER_80MM.with_printable_width(72.0)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        PAPER_80MM.with_printable_width(Decimal("0"))
    with pytest.raises(ValueError):
        PAPER_80MM.with_printable_width(Decimal("-1"))
    with pytest.raises(ValueError):
        PAPER_80MM.with_printable_width(Decimal("80.5"))
    with pytest.raises(ValueError):
        PAPER_A4.with_printable_width(Decimal("200"))


def test_specs_validate_their_own_reference_width() -> None:
    with pytest.raises(ValueError):
        PaperSpec(
            kind=PaperKind.MM80,
            label_ar="80 مم",
            nominal_width_mm=Decimal("80"),
            reference_printable_width_mm=Decimal("0"),
        )
    with pytest.raises(ValueError):
        PaperSpec(
            kind=PaperKind.MM58,
            label_ar="58 مم",
            nominal_width_mm=Decimal("58"),
            reference_printable_width_mm=Decimal("60"),
        )
    with pytest.raises(ValueError):
        PaperSpec(
            kind=PaperKind.MM80,
            label_ar="80 مم",
            nominal_width_mm=Decimal("0"),
        )


def test_paper_lookup_accepts_keys_and_rejects_unknown_sizes() -> None:
    assert paper_for(PaperKind.MM80) is PAPER_80MM
    assert paper_for("80mm") is PAPER_80MM
    assert paper_for("58mm") is PAPER_58MM
    assert paper_for("a4") is PAPER_A4
    with pytest.raises(ValueError):
        paper_for("112mm")


def test_blank_or_missing_calibration_never_becomes_the_nominal_width() -> None:
    assert parse_printable_width("", PAPER_80MM.nominal_width_mm) is None
    assert parse_printable_width("   ", PAPER_80MM.nominal_width_mm) is None
    assert parse_printable_width(None, PAPER_80MM.nominal_width_mm) is None


def test_calibration_parsing_accepts_a_decimal_comma_and_trims() -> None:
    assert parse_printable_width(" 72.5 ", PAPER_80MM.nominal_width_mm) == Decimal("72.5")
    assert parse_printable_width("47,5", PAPER_58MM.nominal_width_mm) == Decimal("47.5")
    assert parse_printable_width("58", PAPER_58MM.nominal_width_mm) == Decimal("58")


@pytest.mark.parametrize("text", ["abc", "0", "-1", "80.1", "1e9", "nan", "inf"])
def test_invalid_calibration_values_are_rejected_with_a_printable_error(text: str) -> None:
    with pytest.raises(PaperCalibrationError):
        parse_printable_width(text, PAPER_80MM.nominal_width_mm)
