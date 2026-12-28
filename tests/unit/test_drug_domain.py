"""Phase 6B drug identity: normalisation, strengths and exact matching."""

from __future__ import annotations

from decimal import Decimal

import pytest

from pharmadesk.domain.drug import (
    COMPARABLE_FORMS,
    DrugDataError,
    DrugSignature,
    IngredientSpec,
    build_signature,
    ingredient_list_text,
    normalize_form,
    normalize_ingredient,
    normalize_route,
    parse_ingredient_list,
    parse_strength,
    signatures_match,
)


def test_parse_strength_accepts_common_notation() -> None:
    strength = parse_strength("500 mg")
    assert strength.unit == "mg"
    assert strength.value == Decimal("500")
    assert strength.comparison_key() == ("mass", "500")

    compact = parse_strength("500mg")
    assert compact.comparison_key() == strength.comparison_key()

    percent = parse_strength("0.5 %")
    assert percent.unit == "percent"
    assert percent.value == Decimal("0.5")


def test_parse_strength_converts_mass_units_exactly() -> None:
    micro = parse_strength("1000 mcg")
    milligram = parse_strength("1 mg")
    gram = parse_strength("1 g")
    assert micro.comparison_key() == milligram.comparison_key()
    assert gram.comparison_key() == ("mass", "1000")


def test_parse_strength_accepts_arabic_digits_and_units() -> None:
    strength = parse_strength("٥٠٠ مجم")  # noqa: RUF001 — Arabic-Indic digits on purpose
    assert strength.value == Decimal("500")
    assert strength.unit == "mg"


def test_parse_strength_reads_per_volume_and_excludes_it_from_matching() -> None:
    strength = parse_strength("250 mg/5 ml")
    assert strength.value == Decimal("250")
    assert strength.per_quantity == Decimal("5")
    assert strength.per_unit == "ml"
    assert strength.comparison_key() is None


@pytest.mark.parametrize("text", ["500", "", "abc", "500 xyz", "1.2345 g", "0 mg"])
def test_parse_strength_rejects_ambiguous_or_invalid_values(text: str) -> None:
    with pytest.raises(DrugDataError):
        parse_strength(text)


def test_normalize_ingredient_folds_arabic_and_latin_spelling() -> None:
    assert normalize_ingredient("أموكسيسيلين") == normalize_ingredient("اموكسيسيلين")
    assert normalize_ingredient("باراسِيتامول") == normalize_ingredient("باراسيتامول")
    assert normalize_ingredient("Paracetamol") == normalize_ingredient("paracetamol")
    assert normalize_ingredient("  باراسيتامول  ") == "باراسيتامول"


def test_normalize_form_maps_synonyms_and_keeps_unknown_unknown() -> None:
    assert normalize_form("أقراص") == "TABLET"
    assert normalize_form("Tablet") == "TABLET"
    assert normalize_form("كبسولات") == "CAPSULE"
    assert normalize_form("شراب") == "SYRUP"
    assert normalize_form("تحاميل") == "SUPPOSITORY"
    assert normalize_form("شكل غريب") is None
    assert normalize_form("") is None
    assert {"TABLET", "CAPSULE"} == COMPARABLE_FORMS


def test_normalize_route_maps_common_values() -> None:
    assert normalize_route("فموي") == "oral"
    assert normalize_route("Oral") == "oral"
    assert normalize_route("وريدي") == "iv"


def _signature(
    form: str,
    ingredients: list[tuple[str, str]],
    route: str = "",
) -> DrugSignature:
    return build_signature(
        form=form,
        route=route,
        ingredients=[
            IngredientSpec(name=name, strength=parse_strength(text)) for name, text in ingredients
        ],
    )


def test_exact_match_requires_same_ingredients_and_strengths() -> None:
    left = _signature("أقراص", [("باراسيتامول", "500 mg")])
    right = _signature("Tablet", [("باراسيتامول", "500 mg")])
    assert signatures_match(left, right) is True


def test_ingredient_order_does_not_change_the_signature() -> None:
    left = _signature("أقراص", [("باراسيتامول", "500 mg"), ("كافيين", "65 mg")])
    right = _signature("أقراص", [("كافيين", "65 mg"), ("باراسيتامول", "500 mg")])
    assert signatures_match(left, right) is True


@pytest.mark.parametrize(
    ("right_form", "right_ingredients"),
    [
        ("أقراص", [("باراسيتامول", "250 mg")]),
        ("شراب", [("باراسيتامول", "500 mg")]),
        ("كبسولات", [("باراسيتامول", "500 mg")]),
        ("أقراص", [("باراسيتامول", "500 mg"), ("كافيين", "65 mg")]),
        ("أقراص", [("أموكسيسيلين", "500 mg")]),
    ],
)
def test_wrong_strength_form_or_ingredient_never_matches(
    right_form: str, right_ingredients: list[tuple[str, str]]
) -> None:
    left = _signature("أقراص", [("باراسيتامول", "500 mg")])
    right = _signature(right_form, right_ingredients)
    assert signatures_match(left, right) is False


def test_volume_strength_and_missing_data_never_match() -> None:
    tablet = _signature("أقراص", [("باراسيتامول", "500 mg")])
    syrup_strength = _signature("أقراص", [("باراسيتامول", "250 mg/5 ml")])
    missing = build_signature(form="أقراص", route="", ingredients=[])
    assert signatures_match(tablet, syrup_strength) is False
    assert signatures_match(tablet, missing) is False
    assert signatures_match(missing, tablet) is False


def test_conflicting_routes_block_a_match_but_unknown_route_does_not() -> None:
    oral = _signature("أقراص", [("باراسيتامول", "500 mg")], route="فموي")
    unknown = _signature("أقراص", [("باراسيتامول", "500 mg")])
    rectal = _signature("أقراص", [("باراسيتامول", "500 mg")], route="شرجي")
    assert signatures_match(oral, unknown) is True
    assert signatures_match(oral, rectal) is False


def test_parse_ingredient_list_reads_names_and_strengths() -> None:
    specs = parse_ingredient_list("باراسيتامول 500 mg; كافيين 65 mg")
    assert [spec.name for spec in specs] == ["باراسيتامول", "كافيين"]
    assert specs[0].strength.value == Decimal("500")
    assert ingredient_list_text(specs) == "باراسيتامول 500 mg; كافيين 65 mg"


def test_parse_ingredient_list_accepts_arabic_comma_and_numbered_names() -> None:
    specs = parse_ingredient_list("فيتامين ب12 500 mcg، حمض الفوليك 5 mg")
    assert [spec.name for spec in specs] == ["فيتامين ب12", "حمض الفوليك"]


def test_parse_ingredient_list_requires_a_strength_and_rejects_duplicates() -> None:
    with pytest.raises(DrugDataError, match="تركيز"):
        parse_ingredient_list("باراسيتامول")
    with pytest.raises(DrugDataError, match="مكررة"):
        parse_ingredient_list("باراسيتامول 500 mg; باراسيتامول 500 mg")
