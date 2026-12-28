"""GS1 DataMatrix element-string parsing: AI 01, 17, 10 and 21."""

from __future__ import annotations

from datetime import date

import pytest

from pharmadesk.application.scanning import FeedResult, ScanAssembler, ScanConfig
from pharmadesk.domain.barcode import BarcodeError, BarcodeSymbology, parse_barcode

GTIN = "06223567890127"
GS = "\x1d"


def test_bracket_notation_extracts_all_required_ais() -> None:
    barcode = parse_barcode(f"(01){GTIN}(17)281231(10)LOT-9(21)SER-001")
    assert barcode.symbology is BarcodeSymbology.GS1_DATAMATRIX
    assert barcode.gtin == GTIN
    assert barcode.expiry_date == date(2028, 12, 31)
    assert barcode.batch_no == "LOT-9"
    assert barcode.serial == "SER-001"
    assert barcode.lookup_keys == (GTIN, "6223567890127")


def test_raw_fnc1_separated_string_extracts_all_required_ais() -> None:
    raw = f"01{GTIN}1728123110LOT-9{GS}21SER-001"
    barcode = parse_barcode(raw)
    assert barcode.gtin == GTIN
    assert barcode.expiry_date == date(2028, 12, 31)
    assert barcode.batch_no == "LOT-9"
    assert barcode.serial == "SER-001"


def test_raw_string_without_optional_ais() -> None:
    barcode = parse_barcode(f"01{GTIN}")
    assert barcode.gtin == GTIN
    assert barcode.expiry_date is None
    assert barcode.batch_no is None
    assert barcode.serial is None


def test_aim_symbology_prefix_is_stripped() -> None:
    barcode = parse_barcode(f"]d201{GTIN}17281231")
    assert barcode.symbology is BarcodeSymbology.GS1_DATAMATRIX
    assert barcode.expiry_date == date(2028, 12, 31)


def test_expiry_day_zero_means_end_of_month() -> None:
    barcode = parse_barcode(f"(01){GTIN}(17)280200")
    assert barcode.expiry_date == date(2028, 2, 29)


@pytest.mark.parametrize(
    "value",
    [
        f"(01){GTIN}(17)2812",
        f"(01){GTIN}(17)2812311",
        f"(01){GTIN[:-1]}8",
        f"(01){GTIN}(17)281331",
        f"(01){GTIN}(17)281232",
        "(01)123",
        "(17)281231",
    ],
)
def test_incomplete_or_invalid_gs1_is_rejected(value: str) -> None:
    with pytest.raises(BarcodeError):
        parse_barcode(value)


def test_unknown_ai_is_ignored_but_gtin_is_kept() -> None:
    barcode = parse_barcode(f"(01){GTIN}(240)ABC-123")
    assert barcode.gtin == GTIN
    assert barcode.batch_no is None


def test_wedge_assembler_keeps_gs1_group_separator_inside_the_scan() -> None:
    assembler = ScanAssembler(ScanConfig(max_gap_ms=60))
    raw = f"01{GTIN}1728123110LOT-9{GS}21SER-001"
    results: list[FeedResult] = []
    now = 0
    for character in raw:
        results.append(assembler.feed(character, now))
        now += 5
    assert all(result.consume for result in results)
    done = assembler.feed("\r", now)
    assert done.consume is True
    assert done.scan == raw
