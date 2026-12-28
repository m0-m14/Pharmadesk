"""Page geometry for receipt paper: roll growth, A4 and px/mm conversion."""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal

import pytest

from pharmadesk.application.printing.paper import (
    PAPER_58MM,
    PAPER_80MM,
    PAPER_A4,
    PaperKind,
    paper_for,
)
from pharmadesk.printing.layout import (
    A4_HEIGHT_MM,
    A4_MARGIN_MM,
    A4_WIDTH_MM,
    MIN_ROLL_PAGE_HEIGHT_MM,
    PX_TO_MM,
    ROLL_SIDE_MARGIN_MM,
    ReceiptLayout,
    format_mm,
    layout_for,
    mm_to_px,
    px_to_mm,
)


def test_css_pixel_round_trip_is_exactly_25_4_mm_per_96_px() -> None:
    assert Decimal("25.4") / Decimal(96) == PX_TO_MM
    assert px_to_mm(96) == Decimal("25.4")
    assert px_to_mm(Decimal("96")) == Decimal("25.4")
    assert mm_to_px(Decimal("25.4")).quantize(Decimal("0.000001")) == Decimal("96.000000")
    assert px_to_mm(48) == Decimal("12.7")
    assert px_to_mm(1.5) == Decimal("1.5") * PX_TO_MM


def test_80mm_layout_uses_nominal_width_minus_side_margins_when_uncalibrated() -> None:
    layout = layout_for(PAPER_80MM)

    assert layout.mode == "roll"
    assert layout.is_roll is True
    assert layout.media_width_mm == Decimal("80")
    assert layout.media_height_mm is None
    assert layout.content_width_mm == Decimal("80") - 2 * ROLL_SIDE_MARGIN_MM
    assert layout.width_verified is False
    assert layout.uses_nominal_width_only is True


def test_58mm_layout_keeps_its_own_nominal_width() -> None:
    layout = layout_for(PAPER_58MM)

    assert layout.media_width_mm == Decimal("58")
    assert layout.content_width_mm == Decimal("58") - 2 * ROLL_SIDE_MARGIN_MM
    assert layout.width_verified is False


def test_calibrated_printable_width_is_used_and_marked_verified() -> None:
    calibrated = PAPER_80MM.with_printable_width("72")
    layout = layout_for(calibrated)

    assert layout.content_width_mm == Decimal("72")
    assert layout.width_verified is True
    assert layout.uses_nominal_width_only is False


def test_roll_page_height_grows_with_content_and_adds_the_safety_margin() -> None:
    layout = layout_for(PAPER_80MM)

    height = layout.page_height_mm(900)

    assert height == Decimal("240.2")
    assert height > px_to_mm(900)


def test_roll_page_height_never_shrinks_below_the_minimum_ticket() -> None:
    layout = layout_for(PAPER_58MM)

    assert layout.page_height_mm(10) == MIN_ROLL_PAGE_HEIGHT_MM
    assert layout.page_height_mm(0) == MIN_ROLL_PAGE_HEIGHT_MM


def test_roll_page_height_rounds_up_to_a_tenth_of_a_millimetre() -> None:
    layout = layout_for(PAPER_80MM)

    # 200 px = 52.916666... mm; + 2 mm = 54.916666..., rounded up to 55.0.
    assert layout.page_height_mm(200) == Decimal("55.0")


def test_a4_keeps_a_fixed_page_size_and_ignores_measured_height() -> None:
    layout = layout_for(PAPER_A4)

    assert layout.mode == "page"
    assert layout.is_roll is False
    assert layout.media_width_mm == A4_WIDTH_MM == Decimal("210")
    assert layout.media_height_mm == A4_HEIGHT_MM == Decimal("297")
    assert layout.content_width_mm == A4_WIDTH_MM - 2 * A4_MARGIN_MM
    assert layout.width_verified is True
    assert layout.page_height_mm(1) == A4_HEIGHT_MM
    assert layout.page_height_mm(100_000) == A4_HEIGHT_MM


def test_a4_stays_layoutable_even_though_od02_keeps_it_out_of_the_roll_target() -> None:
    # OD-02 keeps `printing_enabled` False for A4, but the page layout is a
    # documented, supported export; only non-A4 disabled paper is rejected.
    assert PAPER_A4.printing_enabled is False
    assert layout_for(PAPER_A4).mode == "page"


def test_a4_uses_the_documented_15mm_page_margin() -> None:
    layout = layout_for(PAPER_A4)

    assert layout.page_margin_mm == A4_MARGIN_MM == Decimal("15")
    assert layout.media_width_mm == A4_WIDTH_MM
    assert layout.media_height_mm == A4_HEIGHT_MM
    # 210 - 15 - 15 = 180 mm of content, as printed.
    assert layout.content_width_mm == Decimal("180")
    assert layout.content_width_mm + 2 * layout.page_margin_mm == A4_WIDTH_MM


def test_roll_layout_has_no_page_margin_so_centring_stays_in_css() -> None:
    assert layout_for(PAPER_80MM).page_margin_mm == Decimal(0)
    assert layout_for(PAPER_58MM).page_margin_mm == Decimal(0)


def test_disabled_roll_paper_is_rejected() -> None:
    disabled = replace(PAPER_80MM, printing_enabled=False)

    with pytest.raises(ValueError, match="not enabled"):
        layout_for(disabled)


def test_layout_rejects_impossible_geometry() -> None:
    with pytest.raises(ValueError, match="positive"):
        ReceiptLayout(
            paper=PAPER_80MM,
            mode="roll",
            media_width_mm=Decimal("80"),
            media_height_mm=None,
            content_width_mm=Decimal("0"),
            content_padding_mm=Decimal("2"),
            width_verified=False,
        )
    with pytest.raises(ValueError, match="fit inside"):
        ReceiptLayout(
            paper=PAPER_80MM,
            mode="roll",
            media_width_mm=Decimal("80"),
            media_height_mm=None,
            content_width_mm=Decimal("81"),
            content_padding_mm=Decimal("2"),
            width_verified=False,
        )
    with pytest.raises(ValueError, match="fixed height"):
        ReceiptLayout(
            paper=PAPER_A4,
            mode="page",
            media_width_mm=Decimal("210"),
            media_height_mm=None,
            content_width_mm=Decimal("180"),
            content_padding_mm=Decimal("0"),
            width_verified=True,
        )


def test_layout_rejects_a_page_margin_that_does_not_fit_the_media() -> None:
    with pytest.raises(ValueError, match="must not be negative"):
        ReceiptLayout(
            paper=PAPER_A4,
            mode="page",
            media_width_mm=Decimal("210"),
            media_height_mm=Decimal("297"),
            content_width_mm=Decimal("180"),
            content_padding_mm=Decimal("0"),
            width_verified=True,
            page_margin_mm=Decimal("-1"),
        )
    with pytest.raises(ValueError, match="page margins"):
        ReceiptLayout(
            paper=PAPER_A4,
            mode="page",
            media_width_mm=Decimal("210"),
            media_height_mm=Decimal("297"),
            content_width_mm=Decimal("200"),
            content_padding_mm=Decimal("0"),
            width_verified=True,
            page_margin_mm=Decimal("15"),
        )


def test_describe_reports_the_physical_size_and_paper_label() -> None:
    layout = layout_for(PAPER_80MM)

    text = layout.describe(Decimal("81.9"))

    assert "80" in text
    assert "81.9" in text
    assert PAPER_80MM.label_ar in text
    assert "\u00d7" in text


def test_format_mm_drops_noise_and_trailing_zeros() -> None:
    assert format_mm(Decimal("52")) == "52"
    assert format_mm(Decimal("52.50")) == "52.5"
    assert format_mm(Decimal("73.99651692708333")) == "74"
    assert format_mm(Decimal("0.10")) == "0.1"


def test_paper_for_resolves_every_supported_kind() -> None:
    assert paper_for("80mm") is PAPER_80MM
    assert paper_for(PaperKind.MM58) is PAPER_58MM
    assert paper_for("a4") is PAPER_A4
    with pytest.raises(ValueError):
        paper_for("letter")
