"""Measurement payload returned by the in-page JavaScript.

JavaScript only reports element geometry and readiness flags.  It never reads
or computes a monetary value, and Python only converts pixels to millimetres.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from decimal import Decimal

from pharmadesk.printing.errors import ReceiptOverflowError, ReceiptRenderError
from pharmadesk.printing.layout import px_to_mm

#: A sub-pixel difference is layout rounding, not a real overflow.
OVERFLOW_TOLERANCE_PX = 1.0


@dataclass(frozen=True, slots=True)
class ReceiptMetrics:
    """Physical size of the rendered receipt element."""

    width_px: float
    height_px: float
    scroll_width_px: float
    scroll_height_px: float
    client_width_px: float
    client_height_px: float
    overflow_px: float
    fonts_ready: bool
    images_ready: bool

    @property
    def width_mm(self) -> Decimal:
        return px_to_mm(self.width_px)

    @property
    def height_mm(self) -> Decimal:
        return px_to_mm(self.height_px)

    @property
    def overflows_horizontally(self) -> bool:
        return self.overflow_px > OVERFLOW_TOLERANCE_PX or (
            self.scroll_width_px > self.client_width_px + OVERFLOW_TOLERANCE_PX
        )

    @property
    def is_ready(self) -> bool:
        return self.fonts_ready and self.images_ready

    def require_ready(self) -> None:
        """Refuse a measurement taken before fonts and images settled."""
        if not self.fonts_ready:
            raise ReceiptRenderError("لم تكتمل الخطوط بعد؛ تعذر قياس الإيصال بدقة.")
        if not self.images_ready:
            raise ReceiptRenderError("لم تكتمل الصور بعد؛ تعذر قياس الإيصال بدقة.")
        if self.overflows_horizontally:
            raise ReceiptOverflowError(
                "محتوى الإيصال أوسع من عرض الورق وسيُقص. راجع عرض الورق أو بيانات الصنف."
            )
        if self.height_px <= 0 or self.width_px <= 0:
            raise ReceiptRenderError("قياس الإيصال غير صالح.")


_NUMBER_KEYS = (
    "width_px",
    "height_px",
    "scroll_width_px",
    "scroll_height_px",
    "client_width_px",
    "client_height_px",
    "overflow_px",
)
_BOOL_KEYS = ("fonts_ready", "images_ready")


def parse_metrics(payload: object) -> ReceiptMetrics:
    """Parse the JSON string produced by ``templates/measure.js``."""
    if not isinstance(payload, str) or not payload.strip():
        raise ReceiptRenderError("لم يُرجع محرك العرض نتيجة قياس صالحة.")
    try:
        raw = json.loads(payload)
    except json.JSONDecodeError as exc:
        raise ReceiptRenderError("تعذر قراءة نتيجة قياس الإيصال.") from exc
    if not isinstance(raw, dict):
        raise ReceiptRenderError("نتيجة قياس الإيصال غير صالحة.")
    if raw.get("ok") is not True:
        reason = raw.get("error")
        detail = f": {reason}" if isinstance(reason, str) and reason else ""
        raise ReceiptRenderError(f"تعذر قياس عنصر الإيصال داخل الصفحة{detail}.")

    values: dict[str, float] = {}
    for key in _NUMBER_KEYS:
        value = raw.get(key)
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise ReceiptRenderError(f"حقل القياس «{key}» مفقود أو غير رقمي.")
        number = float(value)
        if not math.isfinite(number) or number < 0:
            raise ReceiptRenderError(f"حقل القياس «{key}» غير صالح.")
        values[key] = number

    flags: dict[str, bool] = {}
    for key in _BOOL_KEYS:
        value = raw.get(key)
        if not isinstance(value, bool):
            raise ReceiptRenderError(f"حقل القياس «{key}» مفقود أو غير منطقي.")
        flags[key] = value

    if values["width_px"] <= 0 or values["client_width_px"] <= 0:
        raise ReceiptRenderError("عرض الإيصال المقاس صفر.")
    if values["height_px"] <= 0:
        raise ReceiptRenderError("ارتفاع الإيصال المقاس صفر.")

    return ReceiptMetrics(
        width_px=values["width_px"],
        height_px=values["height_px"],
        scroll_width_px=values["scroll_width_px"],
        scroll_height_px=values["scroll_height_px"],
        client_width_px=values["client_width_px"],
        client_height_px=values["client_height_px"],
        overflow_px=values["overflow_px"],
        fonts_ready=flags["fonts_ready"],
        images_ready=flags["images_ready"],
    )


__all__ = [
    "OVERFLOW_TOLERANCE_PX",
    "ReceiptMetrics",
    "parse_metrics",
]
