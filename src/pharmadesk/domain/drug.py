"""Drug identity helpers: normalisation, structured strength and safe matching.

The module is deliberately pure: no Qt, no SQLAlchemy, no I/O.  It answers one
question for Phase 6B — *when may two catalogue products be compared?* — and it
answers it conservatively:

* a comparison requires the complete active-ingredient set, every ingredient
  strength, a recognised solid dosage form and (when both sides declare it) the
  same route;
* brand names, ATC codes and fuzzy text similarity are never used as evidence;
* liquids, semi-solids and products with missing data are excluded, because a
  wrong substitution is a clinical risk, not a UI inconvenience.

These helpers make no therapeutic claim.  They only describe what the pharmacy
itself entered into its catalogue.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal

from pharmadesk.domain.errors import DomainError, InvalidNumberError
from pharmadesk.domain.text import (
    compact_text,
    fold_search_text,
    normalize_digits,
    normalize_numeric_text,
)


class DrugDataError(DomainError, ValueError):
    """Drug data is incomplete or cannot be compared safely."""


# ---------------------------------------------------------------- ingredients


def normalize_ingredient(value: str) -> str:
    """Fold an ingredient name to a stable comparison key.

    Arabic alef/ya/ta-marbuta variants, diacritics and tatweel are folded; Latin
    letters are lower-cased; punctuation becomes a single space.  The original
    display text is never overwritten with this key.
    """
    if not isinstance(value, str):
        raise DrugDataError("اسم المادة الفعالة يجب أن يكون نصًا")
    return fold_search_text(value)


# --------------------------------------------------------------------- forms

FORM_LABELS: dict[str, str] = {
    "TABLET": "أقراص",
    "CAPSULE": "كبسولات",
    "SYRUP": "شراب",
    "SUSPENSION": "معلق",
    "DROPS": "قطرة",
    "OINTMENT": "مرهم",
    "CREAM": "كريم",
    "GEL": "جل",
    "INJECTION": "حقن",
    "SUPPOSITORY": "لبوس",
    "INHALER": "بخاخ",
    "SPRAY": "سبراي",
    "SACHET": "أكياس",
    "SOLUTION": "محلول",
    "POWDER": "مسحوق",
}

# Only forms whose strength is unambiguously "per one dosage unit" may be
# compared automatically.  Everything else needs a licensed equivalence source.
COMPARABLE_FORMS = frozenset({"TABLET", "CAPSULE"})

_FORM_SYNONYMS: dict[str, str] = {
    # Arabic
    "اقراص": "TABLET",
    "قرص": "TABLET",
    "أقراص": "TABLET",
    "اقراص مغلفة": "TABLET",
    "قرص مغلف": "TABLET",
    "اقراص مديدة": "TABLET",
    "كبسولات": "CAPSULE",
    "كبسولة": "CAPSULE",
    "كبسول": "CAPSULE",
    "شراب": "SYRUP",
    "معلق": "SUSPENSION",
    "معلقات": "SUSPENSION",
    "قطرة": "DROPS",
    "قطرات": "DROPS",
    "نقط": "DROPS",
    "مرهم": "OINTMENT",
    "كريم": "CREAM",
    "جل": "GEL",
    "حقن": "INJECTION",
    "امبول": "INJECTION",
    "أمبول": "INJECTION",
    "فيال": "INJECTION",
    "لبوس": "SUPPOSITORY",
    "تحاميل": "SUPPOSITORY",
    "بخاخ": "INHALER",
    "سبراي": "SPRAY",
    "اكياس": "SACHET",
    "أكياس": "SACHET",
    "محلول": "SOLUTION",
    "مسحوق": "POWDER",
    # English
    "tablet": "TABLET",
    "tablets": "TABLET",
    "tab": "TABLET",
    "tabs": "TABLET",
    "capsule": "CAPSULE",
    "capsules": "CAPSULE",
    "cap": "CAPSULE",
    "syrup": "SYRUP",
    "suspension": "SUSPENSION",
    "susp": "SUSPENSION",
    "drop": "DROPS",
    "drops": "DROPS",
    "ointment": "OINTMENT",
    "cream": "CREAM",
    "gel": "GEL",
    "injection": "INJECTION",
    "inj": "INJECTION",
    "vial": "INJECTION",
    "suppository": "SUPPOSITORY",
    "suppositories": "SUPPOSITORY",
    "inhaler": "INHALER",
    "spray": "SPRAY",
    "sachet": "SACHET",
    "solution": "SOLUTION",
    "powder": "POWDER",
}


def normalize_form(value: str) -> str | None:
    """Return a canonical form code, or ``None`` when the text is not known.

    ``None`` is intentional: an unknown form can never become an automatic
    alternative, so a typo in one product cannot silently match another.
    """
    key = normalize_ingredient(value)
    if not key:
        return None
    direct = _FORM_SYNONYMS.get(key)
    if direct is not None:
        return direct
    # "أقراص 500 مجم" should still resolve to TABLET.
    for word in key.split():
        code = _FORM_SYNONYMS.get(word)
        if code is not None:
            return code
    return None


def form_label(code: str) -> str:
    return FORM_LABELS.get(code, code)


# ------------------------------------------------------------------ strengths

MASS_UNITS: dict[str, Decimal] = {
    "mcg": Decimal("0.001"),  # in mg
    "mg": Decimal("1"),
    "g": Decimal("1000"),
}
OTHER_UNITS = frozenset({"ml", "iu", "meq", "percent", "unit"})
ALLOWED_UNITS = frozenset(MASS_UNITS) | OTHER_UNITS

_UNIT_ALIASES: dict[str, str] = {
    "mg": "mg",
    "mgs": "mg",
    "مجم": "mg",
    "ملجم": "mg",
    "ملغ": "mg",
    "مغ": "mg",
    "mcg": "mcg",
    "ug": "mcg",
    "µg": "mcg",
    "μg": "mcg",
    "mikrog": "mcg",
    "ميكروجرام": "mcg",
    "ميكروغرام": "mcg",
    "مكجم": "mcg",
    "g": "g",
    "gm": "g",
    "gr": "g",
    "جم": "g",
    "جرام": "g",
    "غرام": "g",
    "ml": "ml",
    "milliliter": "ml",
    "مل": "ml",
    "ملل": "ml",
    "مليلتر": "ml",
    "iu": "iu",
    "i.u": "iu",
    "international unit": "iu",
    "وحدة دولية": "iu",
    "meq": "meq",
    "meq/ml": "meq",
    "%": "percent",
    "percent": "percent",
    "بالمئة": "percent",
    "unit": "unit",
    "units": "unit",
    "وحدة": "unit",
}

_NUMBER = r"\d+(?:\.\d+)?"
_STRENGTH_RE = re.compile(
    rf"^\s*(?P<value>{_NUMBER})\s*(?P<unit>%|[^\W\d_]+)\s*"
    rf"(?:/\s*(?P<per_value>{_NUMBER})\s*(?P<per_unit>[^\W\d_]+)\s*)?$",
    re.UNICODE,
)

MAX_DECIMALS = 3


@dataclass(frozen=True, slots=True)
class Strength:
    """An exact strength, optionally expressed per volume (e.g. 250 mg/5 ml)."""

    value: Decimal
    unit: str
    per_quantity: Decimal | None = None
    per_unit: str | None = None

    def __post_init__(self) -> None:
        if self.value <= 0:
            raise DrugDataError("التركيز يجب أن يكون أكبر من صفر")
        if self.unit not in ALLOWED_UNITS:
            raise DrugDataError(f"وحدة التركيز غير مدعومة: {self.unit}")
        if (self.per_quantity is None) != (self.per_unit is None):
            raise DrugDataError("تركيز الحجم يتطلب قيمة ووحدة معًا")
        if self.per_quantity is not None:
            if self.per_quantity <= 0:
                raise DrugDataError("مقام التركيز يجب أن يكون أكبر من صفر")
            if self.per_unit not in ALLOWED_UNITS:
                raise DrugDataError(f"وحدة الحجم غير مدعومة: {self.per_unit}")

    @property
    def is_per_volume(self) -> bool:
        return self.per_quantity is not None

    def milligram_equivalent(self) -> Decimal | None:
        """Return the mass in mg for mass units, otherwise ``None``."""
        if self.is_per_volume:
            return None
        factor = MASS_UNITS.get(self.unit)
        return None if factor is None else self.value * factor

    def comparison_key(self) -> tuple[str, ...] | None:
        """Return an exact matching key, or ``None`` when it is not comparable."""
        if self.is_per_volume:
            return None
        if self.unit in MASS_UNITS:
            amount = self.milligram_equivalent()
            assert amount is not None
            return ("mass", _decimal_key(amount))
        return (self.unit, _decimal_key(self.value))

    def text(self) -> str:
        unit = self.unit
        base = f"{_number_text(self.value)} {unit}"
        if self.per_quantity is not None and self.per_unit is not None:
            base = f"{base}/{_number_text(self.per_quantity)} {self.per_unit}"
        return base


def _decimal_key(value: Decimal) -> str:
    text = format(value.normalize(), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _number_text(value: Decimal) -> str:
    return _decimal_key(value)


def _clean_unit(value: str) -> str | None:
    key = compact_text(normalize_digits(value)).strip().lower().replace(" ", "")
    return _UNIT_ALIASES.get(key)


def parse_strength(value: str) -> Strength:
    """Parse common strength notation into :class:`Strength`.

    Accepted examples: ``500 mg``, ``500mg``, ``0.5 %``, ``250 mg/5 ml``.
    Arabic units and Arabic-Indic digits are accepted too.  Ambiguous values
    without a unit are rejected rather than guessed.
    """
    text = compact_text(normalize_numeric_text(value)).lower()
    match = _STRENGTH_RE.match(text)
    if match is None:
        raise DrugDataError(f"تركيز غير مفهوم: {value!r} — مثال صحيح: 500 mg")
    unit = _clean_unit(match.group("unit"))
    if unit is None:
        raise DrugDataError(f"وحدة تركيز غير معروفة: {match.group('unit')!r}")
    amount = _decimal(match.group("value"), "التركيز")
    per_quantity: Decimal | None = None
    per_unit: str | None = None
    if match.group("per_value"):
        per_quantity = _decimal(match.group("per_value"), "مقام التركيز")
        cleaned = _clean_unit(match.group("per_unit"))
        if cleaned is None:
            raise DrugDataError(f"وحدة حجم غير معروفة: {match.group('per_unit')!r}")
        per_unit = cleaned
    return Strength(value=amount, unit=unit, per_quantity=per_quantity, per_unit=per_unit)


def _decimal(raw: str | None, label: str) -> Decimal:
    if raw is None:
        raise DrugDataError(f"{label} مطلوب")
    try:
        number = Decimal(raw)
    except (ArithmeticError, ValueError) as exc:
        raise InvalidNumberError(f"{label} غير صالح: {raw!r}") from exc
    exponent = number.as_tuple().exponent
    if isinstance(exponent, int) and exponent < -MAX_DECIMALS:
        raise DrugDataError(f"{label} يسمح بثلاث منازل عشرية على الأكثر")
    return number


# --------------------------------------------------------- ingredient list text

_STRENGTH_TAIL = re.compile(
    r"(?P<strength>\d+(?:\.\d+)?\s*(?:%|[^\W\d_]+)"
    r"(?:\s*/\s*\d+(?:\.\d+)?\s*[^\W\d_]+)?)\s*$",
    re.UNICODE,
)
_INGREDIENT_SEPARATORS = re.compile(r"[;\n\u060c]+")


def parse_ingredient_list(value: str) -> list[IngredientSpec]:
    """Parse ``"باراسيتامول 500 mg; كافيين 65 mg"`` into explicit ingredients.

    Every ingredient must carry a strength; text without one is rejected rather
    than guessed, and repeated ingredient/strength pairs are refused.
    """
    if not isinstance(value, str):
        raise DrugDataError("قائمة المواد الفعالة يجب أن تكون نصًا")
    specs: list[IngredientSpec] = []
    seen: set[tuple[str, tuple[str, ...] | None, str]] = set()
    for chunk in _INGREDIENT_SEPARATORS.split(value):
        piece = compact_text(normalize_numeric_text(chunk))
        if not piece:
            continue
        match = _STRENGTH_TAIL.search(piece)
        if match is None:
            raise DrugDataError(
                f"المادة الفعالة تحتاج تركيزًا واضحًا: {piece!r} — مثال: باراسيتامول 500 mg"
            )
        name_text = compact_text(piece[: match.start()]).strip(" -\u2013\u2014:,")
        if not name_text:
            raise DrugDataError(f"اسم المادة الفعالة مفقود في: {piece!r}")
        strength = parse_strength(match.group("strength"))
        key = (normalize_ingredient(name_text), strength.comparison_key(), strength.text())
        if key in seen:
            raise DrugDataError(f"المادة الفعالة مكررة: {name_text} {strength.text()}")
        seen.add(key)
        specs.append(IngredientSpec(name=name_text, strength=strength))
    if not specs:
        raise DrugDataError("لم تُقرأ أي مادة فعالة من النص")
    return specs


def ingredient_list_text(specs: list[IngredientSpec] | tuple[IngredientSpec, ...]) -> str:
    return "; ".join(f"{spec.name} {spec.strength.text()}" for spec in specs)


# ------------------------------------------------------------------ signatures


@dataclass(frozen=True, slots=True)
class IngredientSpec:
    name: str
    strength: Strength

    @property
    def normalized_name(self) -> str:
        return normalize_ingredient(self.name)


@dataclass(frozen=True, slots=True)
class DrugSignature:
    """Everything an exact-match comparison is allowed to look at."""

    form: str
    ingredients: tuple[IngredientSpec, ...]
    route: str = ""

    def key(self) -> tuple[object, ...] | None:
        """Return the exact comparison key, or ``None`` if data is insufficient.

        A key exists only when every ingredient has a single-unit strength and
        the form is one of :data:`COMPARABLE_FORMS`.
        """
        if not self.ingredients:
            return None
        if self.form not in COMPARABLE_FORMS:
            return None
        parts: list[tuple[str, tuple[str, ...]]] = []
        names: set[str] = set()
        for ingredient in self.ingredients:
            name = ingredient.normalized_name
            if not name or name in names:
                return None
            names.add(name)
            comparison = ingredient.strength.comparison_key()
            if comparison is None:
                return None
            parts.append((name, comparison))
        parts.sort(key=lambda item: item[0])
        return (self.form, tuple(parts))


def normalize_route(value: str) -> str:
    key = normalize_ingredient(value)
    return {
        "فموي": "oral",
        "عن طريق الفم": "oral",
        "بالفم": "oral",
        "oral": "oral",
        "موضعي": "topical",
        "topical": "topical",
        "وريدي": "iv",
        "عضلي": "im",
        "iv": "iv",
        "im": "im",
        "sublingual": "sublingual",
        "تحت اللسان": "sublingual",
        "rectal": "rectal",
        "شرجي": "rectal",
        "ophthalmic": "ophthalmic",
        "بالعين": "ophthalmic",
        "otologic": "otologic",
        "بالأذن": "otologic",
        "inhalation": "inhalation",
        "استنشاق": "inhalation",
    }.get(key, key)


def build_signature(
    *, form: str, route: str, ingredients: list[IngredientSpec] | tuple[IngredientSpec, ...]
) -> DrugSignature:
    return DrugSignature(
        form=normalize_form(form) or "",
        ingredients=tuple(ingredients),
        route=normalize_route(route),
    )


def signatures_match(left: DrugSignature, right: DrugSignature) -> bool:
    """True only for an exact, fully-specified match.

    Routes are compared when both sides declare one; a missing route is treated
    as unknown and does not block the match, but the UI must still show the
    disclaimer.  Forms and ingredients must always match exactly.
    """
    left_key = left.key()
    right_key = right.key()
    if left_key is None or right_key is None:
        return False
    if left_key != right_key:
        return False
    return not (left.route and right.route and left.route != right.route)


__all__ = [
    "ALLOWED_UNITS",
    "COMPARABLE_FORMS",
    "FORM_LABELS",
    "DrugDataError",
    "DrugSignature",
    "IngredientSpec",
    "Strength",
    "build_signature",
    "form_label",
    "ingredient_list_text",
    "normalize_form",
    "normalize_ingredient",
    "normalize_route",
    "parse_ingredient_list",
    "parse_strength",
    "signatures_match",
]
