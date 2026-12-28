"""Text normalisation shared by input parsing and barcode handling.

The application stores and displays Western digits (D-14). Arabic-Indic and
Extended Arabic-Indic digits are accepted from users and scanners and converted
to ASCII before any comparison or parsing.
"""

from __future__ import annotations

import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from pharmadesk.domain.errors import InvalidNumberError

_ARABIC_INDIC = "\u0660\u0661\u0662\u0663\u0664\u0665\u0666\u0667\u0668\u0669"
_EXTENDED_ARABIC_INDIC = "\u06f0\u06f1\u06f2\u06f3\u06f4\u06f5\u06f6\u06f7\u06f8\u06f9"
_FULLWIDTH = "\uff10\uff11\uff12\uff13\uff14\uff15\uff16\uff17\uff18\uff19"
_ASCII = "0123456789"

_DIGIT_TRANSLATION = str.maketrans(
    _ARABIC_INDIC + _EXTENDED_ARABIC_INDIC + _FULLWIDTH,
    _ASCII + _ASCII + _ASCII,
)

_ARABIC_SEPARATORS = str.maketrans(
    {
        "\uff0c": ",",
        "\u066b": ".",
        "\u066c": ",",
        "\u2212": "-",
        "\u2013": "-",
    }
)


def normalize_digits(value: str) -> str:
    """Return ``value`` with every Arabic-Indic digit converted to ASCII."""
    return value.translate(_DIGIT_TRANSLATION)


def normalize_numeric_text(value: str) -> str:
    """Normalise digits and common Arabic decimal/separator characters."""
    return normalize_digits(value).translate(_ARABIC_SEPARATORS).strip()


def parse_decimal(value: str | int | Decimal) -> Decimal:
    """Parse user text into an exact Decimal, rejecting ambiguous input."""
    if isinstance(value, Decimal):
        return value
    if isinstance(value, bool):
        raise InvalidNumberError("قيمة رقمية غير صالحة")
    if isinstance(value, int):
        return Decimal(value)
    text = normalize_numeric_text(value)
    if not text:
        raise InvalidNumberError("القيمة الرقمية مطلوبة")
    if "," in text and "." in text:
        # Treat the last separator as the decimal separator.
        if text.rfind(",") > text.rfind("."):
            text = text.replace(".", "").replace(",", ".")
        else:
            text = text.replace(",", "")
    elif "," in text:
        text = text.replace(",", ".")
    try:
        number = Decimal(text)
    except (InvalidOperation, ValueError) as exc:
        raise InvalidNumberError(f"قيمة رقمية غير صالحة: {value!r}") from exc
    if not number.is_finite():
        raise InvalidNumberError("القيمة الرقمية يجب أن تكون عددًا منتهيًا")
    return number


def parse_date_text(value: str | date | datetime) -> date:
    """Parse an ISO date, an Arabic-digit date, or a native Excel date."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = normalize_numeric_text(value)
    if not text:
        raise ValueError("التاريخ مطلوب")
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"تاريخ غير صالح: {value!r} — استخدم الصيغة YYYY-MM-DD")


def compact_text(value: str) -> str:
    """Collapse whitespace so Arabic names compare consistently."""
    return " ".join(value.split())


# ------------------------------------------------------------- search folding

#: Arabic letters that are written differently but searched as one letter.
ARABIC_FOLD: dict[str, str] = {
    "\u0623": "\u0627",  # أ
    "\u0625": "\u0627",  # إ
    "\u0622": "\u0627",  # آ
    "\u0671": "\u0627",  # ٱ
    "\u0649": "\u064a",  # ى
    "\u0626": "\u064a",  # ئ
    "\u0624": "\u0648",  # ؤ
    "\u0629": "\u0647",  # ة
}

ARABIC_DIACRITICS = "\u064b-\u065f\u0670"
TATWEEL = "\u0640"
ZERO_WIDTH = "\u200b\u200c\u200d\u200e\u200f\ufeff"

_ARABIC_FOLD_TABLE = str.maketrans(ARABIC_FOLD)
_DIACRITICS_AND_TATWEEL = re.compile(rf"[{ARABIC_DIACRITICS}{TATWEEL}]")
_SEARCH_SEPARATORS = re.compile(r"[\u060c\u061b\u061f\u066b\u066c]+|[^\w\u0600-\u06ff]+")
_ZERO_WIDTH_TABLE = str.maketrans("", "", ZERO_WIDTH)


def fold_search_text(value: str) -> str:
    """Return a stable comparison key for Arabic and Latin search text.

    Arabic alef/ya/ta-marbuta variants, diacritics, tatweel and zero-width
    characters are folded; Latin text is lower-cased; punctuation and repeated
    whitespace become one space.  The display text is never modified.
    """
    text = normalize_digits(value).translate(_ARABIC_FOLD_TABLE).translate(_ZERO_WIDTH_TABLE)
    text = _DIACRITICS_AND_TATWEEL.sub("", text)
    text = _SEARCH_SEPARATORS.sub(" ", text.lower())
    return compact_text(text).strip()


def search_tokens(value: str) -> tuple[str, ...]:
    """Split folded search text into the words the user is looking for."""
    folded = fold_search_text(value)
    return tuple(folded.split()) if folded else ()
