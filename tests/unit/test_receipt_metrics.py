"""Parsing and validation of the measurement returned by the browser."""

from __future__ import annotations

import json
from decimal import Decimal

import pytest

from pharmadesk.printing.errors import ReceiptOverflowError, ReceiptRenderError
from pharmadesk.printing.metrics import OVERFLOW_TOLERANCE_PX, ReceiptMetrics, parse_metrics


def _payload(**overrides: object) -> str:
    values: dict[str, object] = {
        "ok": True,
        "width_px": 280.0,
        "height_px": 400.0,
        "scroll_width_px": 280.0,
        "scroll_height_px": 400.0,
        "client_width_px": 280.0,
        "client_height_px": 400.0,
        "overflow_px": 0.0,
        "fonts_ready": True,
        "images_ready": True,
    }
    values.update(overrides)
    return json.dumps(values)


def test_valid_payload_is_parsed_and_converted_to_millimetres() -> None:
    metrics = parse_metrics(_payload())

    assert isinstance(metrics, ReceiptMetrics)
    assert metrics.width_px == 280.0
    assert metrics.height_px == 400.0
    assert metrics.width_mm.quantize(Decimal("0.001")) == Decimal("74.083")
    assert metrics.height_mm.quantize(Decimal("0.001")) == Decimal("105.833")
    assert metrics.is_ready is True
    assert metrics.overflows_horizontally is False
    metrics.require_ready()


def test_minor_sub_pixel_difference_is_not_an_overflow() -> None:
    metrics = parse_metrics(_payload(overflow_px=OVERFLOW_TOLERANCE_PX))

    assert metrics.overflows_horizontally is False


def test_reported_overflow_is_detected() -> None:
    metrics = parse_metrics(_payload(overflow_px=4.5))

    assert metrics.overflows_horizontally is True
    # L-5: horizontal overflow has its own documented error type.
    with pytest.raises(ReceiptOverflowError, match="أوسع من عرض الورق"):
        metrics.require_ready()


def test_scroll_width_larger_than_client_width_is_an_overflow() -> None:
    metrics = parse_metrics(_payload(overflow_px=0.0, scroll_width_px=300.0, client_width_px=280.0))

    assert metrics.overflows_horizontally is True
    with pytest.raises(ReceiptOverflowError):
        metrics.require_ready()


def test_measurement_before_fonts_are_ready_is_refused() -> None:
    metrics = parse_metrics(_payload(fonts_ready=False))

    assert metrics.is_ready is False
    with pytest.raises(ReceiptRenderError, match="الخطوط"):
        metrics.require_ready()


def test_measurement_before_images_are_ready_is_refused() -> None:
    metrics = parse_metrics(_payload(images_ready=False))

    with pytest.raises(ReceiptRenderError, match="الصور"):
        metrics.require_ready()


@pytest.mark.parametrize(
    "payload",
    [
        "",
        "   ",
        None,
        42,
        "not json",
        "[]",
        json.dumps({"ok": False, "error": "missing_receipt_element"}),
        json.dumps({"ok": False}),
    ],
)
def test_invalid_payloads_are_rejected_with_a_printable_error(payload: object) -> None:
    with pytest.raises(ReceiptRenderError):
        parse_metrics(payload)


def test_missing_numeric_field_is_rejected() -> None:
    raw = json.loads(_payload())
    del raw["height_px"]

    with pytest.raises(ReceiptRenderError, match="height_px"):
        parse_metrics(json.dumps(raw))


@pytest.mark.parametrize("value", ["400", True, None, [1]])
def test_non_numeric_geometry_values_are_rejected(value: object) -> None:
    with pytest.raises(ReceiptRenderError):
        parse_metrics(_payload(width_px=value))


def test_missing_boolean_flag_is_rejected() -> None:
    with pytest.raises(ReceiptRenderError, match="fonts_ready"):
        parse_metrics(_payload(fonts_ready="yes"))


def test_negative_or_infinite_geometry_is_rejected() -> None:
    with pytest.raises(ReceiptRenderError):
        parse_metrics(_payload(overflow_px=-1))
    with pytest.raises(ReceiptRenderError):
        parse_metrics(_payload(height_px=1e309))


def test_zero_sized_receipt_is_rejected() -> None:
    with pytest.raises(ReceiptRenderError, match="عرض"):
        parse_metrics(_payload(width_px=0.0))
    with pytest.raises(ReceiptRenderError, match="ارتفاع"):
        parse_metrics(_payload(height_px=0.0))


def test_require_ready_refuses_zero_dimensions_even_if_flags_are_true() -> None:
    metrics = ReceiptMetrics(
        width_px=0.0,
        height_px=10.0,
        scroll_width_px=0.0,
        scroll_height_px=10.0,
        client_width_px=0.0,
        client_height_px=10.0,
        overflow_px=0.0,
        fonts_ready=True,
        images_ready=True,
    )

    with pytest.raises(ReceiptRenderError, match="غير صالح"):
        metrics.require_ready()
