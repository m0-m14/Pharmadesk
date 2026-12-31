"""Name-only suggestions for strip/tablet sub-units.

The catalogue never creates a derived sub-unit from a product name.  This
module only proposes a count (for example ``"3 شرائط"`` -> 3 strips per box)
so the POS can pre-fill the small quick-setup dialog.  The pharmacist remains
in control and nothing is written to the database until that dialog is saved.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from pharmadesk.domain.text import compact_text, fold_search_text, normalize_digits

STRIP_UNIT = "شريط"
TABLET_UNIT = "قرص"
QUICK_SUB_UNITS: tuple[str, ...] = (STRIP_UNIT, TABLET_UNIT)

_UNIT_ALIASES: dict[str, str] = {
    "شريط": STRIP_UNIT,
    "شرائط": STRIP_UNIT,
    "شرايط": STRIP_UNIT,
    "اشرطه": STRIP_UNIT,
    "اشراط": STRIP_UNIT,
    "استريب": STRIP_UNIT,
    "strip": STRIP_UNIT,
    "strips": STRIP_UNIT,
    "قرص": TABLET_UNIT,
    "اقراص": TABLET_UNIT,
    "قرصا": TABLET_UNIT,
    "حبه": TABLET_UNIT,
    "حبوب": TABLET_UNIT,
    "tablet": TABLET_UNIT,
    "tablets": TABLET_UNIT,
    "tab": TABLET_UNIT,
    "tabs": TABLET_UNIT,
}

# Folded Arabic words (hamza/ta-marbuta/diacritics removed) plus common Latin
# spellings.  The look-ahead stops partial matches such as ``شريطان`` taking the
# singular word without an explicit digit ahead of it.
_STRIP_WORDS = r"(?:شريط|شرائط|شرايط|اشرطه|اشراط|استريب|strips?|strip)"
_TABLET_WORDS = r"(?:اقراص|قرصا|قرص|حبه|حبوب|tablets?|tabs?|tab)"
_STRIP_PATTERN = re.compile(
    rf"(?<![\d\u0660-\u0669\u06f0-\u06f9])(\d+)\s*{_STRIP_WORDS}"
    r"(?![a-z\u0600-\u06ff])"
)
_TABLET_PATTERN = re.compile(
    rf"(?<![\d\u0660-\u0669\u06f0-\u06f9])(\d+)\s*{_TABLET_WORDS}"
    r"(?![a-z\u0600-\u06ff])"
)

MAX_SUGGESTED_COUNT = 9999


@dataclass(frozen=True, slots=True)
class SubUnitSuggestion:
    """A count proposed from descriptive text; never persisted automatically."""

    unit_name: str
    count: int


def canonical_sub_unit_name(name: str) -> str | None:
    """Return the canonical quick-unit name (``شريط``/``قرص``) when recognised."""
    folded = fold_search_text(compact_text(name))
    if not folded:
        return None
    direct = _UNIT_ALIASES.get(folded)
    if direct is not None:
        return direct
    # A multi-word label such as "شريط دواء" still resolves to the first known
    # token when used as input to the service from older screens.
    for token in folded.split():
        match = _UNIT_ALIASES.get(token)
        if match is not None:
            return match
    return None


def _first_count(pattern: re.Pattern[str], text: str) -> int | None:
    folded = fold_search_text(normalize_digits(text))
    if not folded:
        return None
    for match in pattern.finditer(folded):
        value = int(match.group(1))
        if 2 <= value <= MAX_SUGGESTED_COUNT:
            return value
    return None


def suggest_sub_unit_count(unit_name: str, *texts: str) -> int | None:
    """Suggest a per-box count for ``unit_name`` from descriptive product text."""
    canonical = canonical_sub_unit_name(unit_name)
    if canonical == STRIP_UNIT:
        pattern = _STRIP_PATTERN
    elif canonical == TABLET_UNIT:
        pattern = _TABLET_PATTERN
    else:
        return None
    for text in texts:
        if not text:
            continue
        count = _first_count(pattern, text)
        if count is not None:
            return count
    return None


def suggest_sub_units(*texts: str) -> tuple[SubUnitSuggestion, ...]:
    """Return every strip/tablet suggestion found in the supplied text."""
    suggestions: list[SubUnitSuggestion] = []
    for unit_name in QUICK_SUB_UNITS:
        count = suggest_sub_unit_count(unit_name, *texts)
        if count is not None:
            suggestions.append(SubUnitSuggestion(unit_name=unit_name, count=count))
    return tuple(suggestions)


__all__ = [
    "MAX_SUGGESTED_COUNT",
    "QUICK_SUB_UNITS",
    "STRIP_UNIT",
    "TABLET_UNIT",
    "SubUnitSuggestion",
    "canonical_sub_unit_name",
    "suggest_sub_unit_count",
    "suggest_sub_units",
]
