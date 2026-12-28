"""Unit tests for the shared Arabic/Latin search folding."""

from __future__ import annotations

import pytest

from pharmadesk.domain.text import fold_search_text, search_tokens


@pytest.mark.parametrize(
    ("stored", "typed"),
    [
        ("أحمد", "احمد"),
        ("إبراهيم", "ابراهيم"),
        ("آمنة", "امنه"),
        ("مصطفى", "مصطفي"),
        ("عائلة", "عائله"),
        ("مؤمن", "مومن"),
        ("فيتامين", "فيتامين"),
    ],
)
def test_arabic_variants_fold_to_the_same_key(stored: str, typed: str) -> None:
    assert fold_search_text(stored) == fold_search_text(typed)


def test_diacritics_tatweel_and_zero_width_are_ignored() -> None:
    assert fold_search_text("بَارَاسِيتَامُول") == "باراسيتامول"
    assert fold_search_text("بـــاراسيتامول") == "باراسيتامول"
    assert fold_search_text("باراسيتامول\u200f") == "باراسيتامول"


def test_spaces_punctuation_and_digits_are_normalised() -> None:
    assert fold_search_text("  فيتامين   سي  ") == "فيتامين سي"
    assert fold_search_text("فيتامين، سي") == "فيتامين سي"
    assert fold_search_text("باراسيتامول \u0665\u0660\u0660") == "باراسيتامول 500"


def test_latin_is_case_folded_and_tokens_split() -> None:
    assert fold_search_text("Paracetamol 500MG") == "paracetamol 500mg"
    assert search_tokens("  Vitamine   C ") == ("vitamine", "c")
    assert search_tokens("!!!") == ()
