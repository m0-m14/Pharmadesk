"""Barcode value object, symbology detection and check-digit validation.

The module is intentionally free of Qt, SQLAlchemy and I/O so scanner handling
and checkout can be tested without hardware or a database.

Supported value formats:

* ``EAN-13`` / ``GTIN-13`` with a validated modulo-10 check digit.
* ``EAN-8`` with a validated modulo-10 check digit.
* ``UPC-A`` with a validated modulo-10 check digit.
* ``GS1 DataMatrix`` element strings (``(01)`` GTIN plus optional AI 10/17/30)
  and raw FNC1-separated element strings.
* ``Code 128`` printable data (the scanner normally strips the symbol check
  character; the value is accepted as text and never coerced to an integer).
* ``INTERNAL`` short numeric codes used by small Egyptian pharmacies.

Barcodes are always stored as text: leading zeros are significant.
"""

from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import date
from enum import StrEnum

from pharmadesk.domain.errors import DomainError
from pharmadesk.domain.text import normalize_digits, normalize_numeric_text

_GS1_SEPARATOR = "\x1d"
_GS1_AIM_PREFIX = "]d2"
_GS1_FIXED_WIDTH = {"01": 14, "11": 6, "17": 6}
_GS1_VARIABLE = {"10", "21", "30"}


class BarcodeError(DomainError, ValueError):
    """A scanned or typed value is not an acceptable barcode."""


class BarcodeSymbology(StrEnum):
    """Recognised barcode families."""

    EAN13 = "EAN-13"
    EAN8 = "EAN-8"
    UPCA = "UPC-A"
    GS1_DATAMATRIX = "GS1 DataMatrix"
    CODE128 = "Code 128"
    INTERNAL = "INTERNAL"


def _mod10_check_digit(body: str) -> str:
    total = 0
    for index, character in enumerate(reversed(body)):
        weight = 3 if index % 2 == 0 else 1
        total += int(character) * weight
    return str((10 - total % 10) % 10)


def is_valid_ean13(value: str) -> bool:
    return len(value) == 13 and value.isdigit() and _mod10_check_digit(value[:12]) == value[12]


def is_valid_ean8(value: str) -> bool:
    return len(value) == 8 and value.isdigit() and _mod10_check_digit(value[:7]) == value[7]


def is_valid_upca(value: str) -> bool:
    return len(value) == 12 and value.isdigit() and _mod10_check_digit(value[:11]) == value[11]


def is_valid_gtin14(value: str) -> bool:
    return len(value) == 14 and value.isdigit() and _mod10_check_digit(value[:13]) == value[13]


def ean13_check_digit(body: str) -> str:
    """Return the check digit for the first twelve digits of an EAN-13."""
    if len(body) != 12 or not body.isdigit():
        raise BarcodeError("حساب رقم التحقق يتطلب 12 رقمًا")
    return _mod10_check_digit(body)


def _parse_gs1_expiry(text: str) -> date:
    """Parse GS1 AI 17 (YYMMDD); day ``00`` means the last day of the month."""
    if len(text) != 6 or not text.isdigit():
        raise BarcodeError("تاريخ انتهاء GS1 غير صالح")
    year = 2000 + int(text[0:2])
    month = int(text[2:4])
    day = int(text[4:6])
    if not 1 <= month <= 12:
        raise BarcodeError("تاريخ انتهاء GS1 غير صالح")
    if day == 0:
        day = calendar.monthrange(year, month)[1]
    try:
        return date(year, month, day)
    except ValueError as exc:
        raise BarcodeError("تاريخ انتهاء GS1 غير صالح") from exc


def _parse_bracket_fields(text: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    position = 0
    while position < len(text):
        if text[position] != "(":
            raise BarcodeError("صيغة GS1 غير صحيحة")
        close = text.find(")", position)
        if close < 0:
            raise BarcodeError("صيغة GS1 غير صحيحة")
        ai = text[position + 1 : close]
        position = close + 1
        if ai in _GS1_FIXED_WIDTH:
            width = _GS1_FIXED_WIDTH[ai]
            value = text[position : position + width]
            if len(value) != width:
                raise BarcodeError(f"قيمة GS1 غير مكتملة للمعرّف {ai}")
            position += width
        elif ai in _GS1_VARIABLE:
            next_open = text.find("(", position)
            value = text[position:] if next_open < 0 else text[position:next_open]
            position = len(text) if next_open < 0 else next_open
        else:
            # Unknown AI: skip its value to the next field without discarding
            # the identifiers already parsed (the GTIN remains usable).
            next_open = text.find("(", position)
            position = len(text) if next_open < 0 else next_open
            continue
        fields[ai] = value.strip()
    return fields


def _parse_raw_fields(text: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    position = 0
    while position < len(text):
        if text[position] == _GS1_SEPARATOR:
            position += 1
            continue
        if position + 2 > len(text):
            break
        ai = text[position : position + 2]
        position += 2
        if ai in _GS1_FIXED_WIDTH:
            width = _GS1_FIXED_WIDTH[ai]
            value = text[position : position + width]
            if len(value) != width or not value.isdigit():
                raise BarcodeError(f"قيمة GS1 غير مكتملة للمعرّف {ai}")
            position += width
        elif ai in _GS1_VARIABLE:
            end = text.find(_GS1_SEPARATOR, position)
            if end < 0:
                value = text[position:]
                position = len(text)
            else:
                value = text[position:end]
                position = end
        else:
            # An unsupported AI makes the rest ambiguous; stop but keep what
            # has already been parsed.
            break
        if value:
            fields[ai] = value
    return fields


def _extract_gtin(element_string: str) -> tuple[str, date | None, str | None, str | None]:
    """Return ``(gtin14, expiry, batch, serial)`` from a GS1 element string.

    Bracket notation such as ``(01)06223567890123(17)271231(10)LOT(21)SER`` and
    raw FNC1/GS-separated strings are both accepted.  AI 01 (GTIN), 17 (expiry),
    10 (batch/lot) and 21 (serial) are extracted; other AIs are ignored safely.
    """
    text = element_string.strip()
    if text.startswith(_GS1_AIM_PREFIX):
        text = text[len(_GS1_AIM_PREFIX) :]
    fields = _parse_bracket_fields(text) if text.startswith("(") else _parse_raw_fields(text)
    gtin = fields.get("01", "")
    expiry_text = fields.get("17", "")
    if len(gtin) != 14 or not gtin.isdigit() or not is_valid_gtin14(gtin):
        raise BarcodeError("رقم GTIN غير صالح")
    expiry = _parse_gs1_expiry(expiry_text) if expiry_text else None
    batch = fields.get("10") or None
    serial = fields.get("21") or None
    return gtin, expiry, batch, serial


@dataclass(frozen=True, slots=True)
class Barcode:
    """A validated barcode with its lookup keys and interpreted metadata."""

    raw: str
    value: str
    symbology: BarcodeSymbology
    gtin: str | None = None
    expiry_date: date | None = None
    batch_no: str | None = None
    serial: str | None = None

    @property
    def lookup_keys(self) -> tuple[str, ...]:
        """Keys to try against the catalogue, most specific first.

        GS1 DataMatrix usually encodes a GTIN-14 whose leading ``0`` is omitted
        on the printed EAN-13.  Both forms are therefore tried so a pack can be
        registered once with the normal EAN-13.
        """
        keys: list[str] = [self.value]
        if self.gtin is not None:
            keys.append(self.gtin)
            if self.gtin.startswith("0"):
                keys.append(self.gtin[1:])
            if self.gtin.startswith("00"):
                keys.append(self.gtin[2:])
        return tuple(dict.fromkeys(keys))

    @property
    def is_gs1(self) -> bool:
        return self.symbology is BarcodeSymbology.GS1_DATAMATRIX


def normalize_barcode_text(value: str) -> str:
    """Normalise scanner/typed input without discarding leading zeros."""
    if not isinstance(value, str):
        raise BarcodeError("الباركود يجب أن يكون نصًا")
    text = value.strip().strip("\r\n\t")
    # Keep only horizontal content; scanners sometimes send a trailing FNC1.
    return normalize_numeric_text(text) if text.isdigit() else normalize_digits(text).strip()


def parse_barcode(value: str) -> Barcode:
    """Validate ``value`` and detect its symbology.

    Invalid values raise :class:`BarcodeError`; every result is a valid code for
    its declared symbology.
    """
    raw = value
    if not isinstance(raw, str):
        raise BarcodeError("الباركود يجب أن يكون نصًا")
    text = normalize_barcode_text(raw)
    if not text:
        raise BarcodeError("الباركود فارغ")
    if len(text) > 128:
        raise BarcodeError("الباركود أطول من الحد المسموح")

    if text.startswith("("):
        if not text.startswith("(01)"):
            raise BarcodeError("صيغة GS1 غير صحيحة: معرّف GTIN (01) مطلوب أولًا")
        gtin, expiry, batch, serial = _extract_gtin(text)
        return Barcode(
            raw=raw,
            value=gtin,
            symbology=BarcodeSymbology.GS1_DATAMATRIX,
            gtin=gtin,
            expiry_date=expiry,
            batch_no=batch,
            serial=serial,
        )
    if (
        _GS1_SEPARATOR in text
        or text.startswith(_GS1_AIM_PREFIX)
        or (text.startswith("01") and len(text) >= 16 and text.isdigit())
    ):
        gtin, expiry, batch, serial = _extract_gtin(text)
        return Barcode(
            raw=raw,
            value=gtin,
            symbology=BarcodeSymbology.GS1_DATAMATRIX,
            gtin=gtin,
            expiry_date=expiry,
            batch_no=batch,
            serial=serial,
        )

    if text.isdigit():
        if len(text) == 13:
            if not is_valid_ean13(text):
                raise BarcodeError("باركود EAN-13 غير صالح: رقم التحقق خاطئ")
            return Barcode(raw=raw, value=text, symbology=BarcodeSymbology.EAN13, gtin="0" + text)
        if len(text) == 8:
            if not is_valid_ean8(text):
                raise BarcodeError("باركود EAN-8 غير صالح: رقم التحقق خاطئ")
            return Barcode(raw=raw, value=text, symbology=BarcodeSymbology.EAN8)
        if len(text) == 12:
            if not is_valid_upca(text):
                raise BarcodeError("باركود UPC-A غير صالح: رقم التحقق خاطئ")
            return Barcode(raw=raw, value=text, symbology=BarcodeSymbology.UPCA)
        if 4 <= len(text) <= 20:
            return Barcode(raw=raw, value=text, symbology=BarcodeSymbology.INTERNAL)
        raise BarcodeError("طول الباركود الرقمي غير مدعوم")

    if all(32 <= ord(character) <= 126 for character in text):
        return Barcode(raw=raw, value=text, symbology=BarcodeSymbology.CODE128)
    raise BarcodeError("الباركود يحتوي على محارف غير مدعومة")


def validate_barcode(value: str) -> str:
    """Validate and return the canonical text stored in the database."""
    return parse_barcode(value).value


def barcode_kind_label(symbology: BarcodeSymbology) -> str:
    labels = {
        BarcodeSymbology.EAN13: "EAN-13",
        BarcodeSymbology.EAN8: "EAN-8",
        BarcodeSymbology.UPCA: "UPC-A",
        BarcodeSymbology.GS1_DATAMATRIX: "GS1 DataMatrix",
        BarcodeSymbology.CODE128: "Code 128",
        BarcodeSymbology.INTERNAL: "كود داخلي",
    }
    return labels[symbology]
