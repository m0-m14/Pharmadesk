"""Name-only strip/tablet suggestions (never persisted automatically)."""

from __future__ import annotations

from pharmadesk.application.unit_inference import (
    STRIP_UNIT,
    TABLET_UNIT,
    SubUnitSuggestion,
    canonical_sub_unit_name,
    suggest_sub_unit_count,
    suggest_sub_units,
)


def test_canonical_sub_unit_aliases() -> None:
    assert canonical_sub_unit_name("شريط") == STRIP_UNIT
    assert canonical_sub_unit_name("شرائط") == STRIP_UNIT
    assert canonical_sub_unit_name("strips") == STRIP_UNIT
    assert canonical_sub_unit_name("قرص") == TABLET_UNIT
    assert canonical_sub_unit_name("أقراص") == TABLET_UNIT
    assert canonical_sub_unit_name("tablets") == TABLET_UNIT
    assert canonical_sub_unit_name("علبة") is None


def test_suggests_counts_from_arabic_and_english_product_names() -> None:
    assert suggest_sub_unit_count(STRIP_UNIT, "اباديرو 2 شريط") == 2
    assert suggest_sub_unit_count(STRIP_UNIT, "دواء 3 شرائط") == 3
    assert suggest_sub_unit_count(TABLET_UNIT, "بانادول 20 قرص") == 20
    assert suggest_sub_unit_count(TABLET_UNIT, "دواء ٣٠ أقراص") == 30
    assert suggest_sub_unit_count(STRIP_UNIT, "Product 2 strips") == 2
    assert suggest_sub_unit_count(TABLET_UNIT, "Product 20 tablets") == 20
    # Counts below the minimum sub-unit count and bare words are not suggestions.
    assert suggest_sub_unit_count(STRIP_UNIT, "دواء 1 شريط") is None
    assert suggest_sub_unit_count(TABLET_UNIT, "شريط بدون عدد أقراص") is None
    assert suggest_sub_unit_count(STRIP_UNIT, "دواء 20 قرص") is None


def test_suggest_sub_units_returns_both_without_writing_anything() -> None:
    assert suggest_sub_units("دواء 4 شرائط 20 قرص") == (
        SubUnitSuggestion(STRIP_UNIT, 4),
        SubUnitSuggestion(TABLET_UNIT, 20),
    )
    assert suggest_sub_units("دواء بدون أرقام") == ()
