"""Phase 7B: Arabic-aware, multi-word and barcode catalogue search."""

from __future__ import annotations

from typing import cast

from tests.support import add_product

from pharmadesk.application.permissions import Actor
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.infrastructure.persistence.models import Product


def _seed(container: AppContainer, actor: Actor) -> tuple[int, int]:
    amox = add_product(
        container, actor, name="أموكسيسيلين 500 مجم", barcode="710001", price="40.00"
    )
    vitamin = add_product(container, actor, name="فيتامين سي 1000", barcode="710002", price="30.00")
    return amox, vitamin


def test_search_folds_arabic_letters(container: AppContainer, admin: object) -> None:
    actor = cast(Actor, admin)
    amox, _vitamin = _seed(container, actor)

    results = container.catalog.quick_search(actor=actor, text="اموكسيسيلين")

    assert results
    assert results[0].product_id == amox


def test_search_ignores_word_order_and_extra_spaces(container: AppContainer, admin: object) -> None:
    actor = cast(Actor, admin)
    amox, _vitamin = _seed(container, actor)

    reordered = container.catalog.quick_search(actor=actor, text="500   اموكسيسيلين")
    spaced = container.catalog.quick_search(actor=actor, text="  أموكسيسيلين   500 ")

    assert [row.product_id for row in reordered] == [amox]
    assert [row.product_id for row in spaced] == [amox]


def test_search_by_scientific_name_is_case_insensitive(
    container: AppContainer, admin: object
) -> None:
    actor = cast(Actor, admin)
    amox, _vitamin = _seed(container, actor)

    results = container.catalog.quick_search(actor=actor, text="pArAcEtAmOl")

    assert amox in {row.product_id for row in results}


def test_exact_barcode_ranks_first_and_results_are_unique(
    container: AppContainer, admin: object
) -> None:
    actor = cast(Actor, admin)
    _first, second = _seed(container, actor)

    results = container.catalog.quick_search(actor=actor, text="710002")

    assert results[0].product_id == second
    ids = [row.product_id for row in results]
    assert len(ids) == len(set(ids))


def test_unrelated_name_is_not_returned(container: AppContainer, admin: object) -> None:
    actor = cast(Actor, admin)
    _seed(container, actor)

    assert container.catalog.quick_search(actor=actor, text="اسبرين") == []


def test_catalogue_search_uses_the_same_folding(container: AppContainer, admin: object) -> None:
    actor = cast(Actor, admin)
    amox, _vitamin = _seed(container, actor)

    rows = container.catalog.search_products(actor=actor, text="اموكسيسيلين 500")

    assert amox in {row.id for row in rows}


def test_search_key_is_derived_and_never_replaces_display_text(
    container: AppContainer, admin: object
) -> None:
    actor = cast(Actor, admin)
    product_id = add_product(
        container, actor, name="أموكسيسيلين 500 مجم", barcode="710003", price="40.00"
    )

    with container.db.transaction() as session:
        product = session.get(Product, product_id)
        assert product is not None
        product.name_ar = "إيبوبروفين 400 مجم"
        product.scientific_name = "Ibuprofen"

    detail = container.catalog.get_product(product_id, actor=actor)
    assert detail.name_ar == "إيبوبروفين 400 مجم"
    with container.db.read() as session:
        stored = session.get(Product, product_id)
        assert stored is not None
        assert stored.name_ar == "إيبوبروفين 400 مجم"
        assert stored.search_name_ar == "ايبوبروفين 400 مجم"
        assert stored.search_scientific == "ibuprofen"

    results = container.catalog.quick_search(actor=actor, text="ايبوبروفين 400")
    assert [row.product_id for row in results] == [product_id]
