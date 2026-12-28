"""Phase 6B catalogue: drug fields, ingredients, safe alternatives, prices, barcodes."""

from __future__ import annotations

import pytest
from sqlalchemy import select
from tests.support import add_product, cashier, stock_in

from pharmadesk.application.dto import IngredientInput, ProductInput, UnitInput
from pharmadesk.application.errors import ConflictError
from pharmadesk.application.permissions import Actor, PermissionDeniedError
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.domain.barcode import is_valid_ean13
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.infrastructure.persistence.models import AuditLog


def _app(container: object) -> AppContainer:
    assert isinstance(container, AppContainer)
    return container


def _actor(value: object) -> Actor:
    assert isinstance(value, Actor)
    return value


def _product(
    app: AppContainer,
    actor: Actor,
    name: str,
    *,
    form: str = "أقراص",
    strength: str = "500 mg",
    route: str = "فموي",
    ingredient: str | None = "باراسيتامول",
    ingredient_strength: str | None = None,
    price: str = "25.00",
) -> int:
    ingredients: tuple[IngredientInput, ...] = ()
    if ingredient is not None:
        ingredients = (
            IngredientInput(
                name=ingredient,
                strength=ingredient_strength or strength,
            ),
        )
    return app.catalog.create_product(
        actor,
        ProductInput(
            name_ar=name,
            scientific_name="Paracetamol",
            form=form,
            strength=strength,
            route=route,
            pack_size="20",
            atc_code="N02BE01",
            registration_no="REG-001",
            storage_conditions="أقل من 30",
            min_stock=Quantity("5"),
            retail_price=Money(price),
            units=(
                UnitInput(
                    name_ar="علبة",
                    factor_to_base=Quantity("1"),
                    retail_price=Money(price),
                    is_default_sale=True,
                    is_default_purchase=True,
                ),
            ),
            ingredients=ingredients,
        ),
    )


def test_drug_fields_and_ingredients_round_trip(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = _product(app, actor, "باراسيتامول 500")

    detail = app.catalog.get_product(product_id, actor=actor)
    assert detail.route == "فموي"
    assert detail.pack_size == "20"
    assert detail.atc_code == "N02BE01"
    assert detail.registration_no == "REG-001"
    assert detail.storage_conditions == "أقل من 30"
    assert [ingredient.name for ingredient in detail.ingredients] == ["باراسيتامول"]
    assert detail.ingredients[0].strength_text == "500 mg"

    listed = app.catalog.list_ingredients(actor, product_id)
    assert listed == list(detail.ingredients)

    with app.db.read() as session:
        actions = set(session.scalars(select(AuditLog.action)).all())
    assert "product.create" in actions


def test_set_ingredients_replaces_clears_and_rejects_duplicates(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = _product(app, actor, "باراسيتامول 500")

    rows = app.catalog.set_ingredients(
        actor,
        product_id,
        [
            IngredientInput(name="باراسيتامول", strength="500 mg"),
            IngredientInput(name="كافيين", strength="65 mg"),
        ],
    )
    assert [row.name for row in rows] == ["باراسيتامول", "كافيين"]

    with pytest.raises(ConflictError):
        app.catalog.set_ingredients(
            actor,
            product_id,
            [
                IngredientInput(name="باراسيتامول", strength="500 mg"),
                IngredientInput(name="باراسيتامول", strength="500mg"),
            ],
        )

    remaining = app.catalog.list_ingredients(actor, product_id)
    assert len(remaining) == 2

    assert app.catalog.set_ingredients(actor, product_id, []) == []
    assert app.catalog.list_ingredients(actor, product_id) == []


def test_update_product_keeps_ingredients_unless_flagged(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = _product(app, actor, "باراسيتامول 500")
    detail = app.catalog.get_product(product_id, actor=actor)

    app.catalog.update_product(
        actor,
        product_id,
        ProductInput(
            name_ar=detail.name_ar,
            scientific_name=detail.scientific_name,
            form=detail.form,
            strength=detail.strength,
            route=detail.route,
            base_unit_name=detail.base_unit_name,
            retail_price=detail.retail_price,
            ingredients=(IngredientInput(name="باراسيتامول", strength="500 mg"),),
            update_ingredients=False,
        ),
    )
    assert len(app.catalog.list_ingredients(actor, product_id)) == 1

    app.catalog.update_product(
        actor,
        product_id,
        ProductInput(
            name_ar=detail.name_ar,
            scientific_name=detail.scientific_name,
            form=detail.form,
            strength=detail.strength,
            route=detail.route,
            base_unit_name=detail.base_unit_name,
            retail_price=detail.retail_price,
            ingredients=(IngredientInput(name="باراسيتامول", strength="250 mg"),),
            update_ingredients=True,
        ),
    )
    assert app.catalog.list_ingredients(actor, product_id)[0].strength_text == "250 mg"


def test_alternatives_are_exact_catalogue_matches_only(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    source = _product(app, actor, "باراسيتامول أ")
    same = _product(app, actor, "باراسيتامول ب")
    different_strength = _product(app, actor, "باراسيتامول 250", strength="250 mg")
    syrup = _product(app, actor, "شراب باراسيتامول", form="شراب")
    capsule = _product(app, actor, "كبسولات باراسيتامول", form="كبسولات")
    missing_data = _product(app, actor, "بدون مواد", ingredient=None)
    other_ingredient = _product(app, actor, "أموكسيسيلين", ingredient="أموكسيسيلين")
    wrong_route = _product(app, actor, "باراسيتامول شرجي", route="شرجي")

    matched = app.catalog.alternatives(actor, source)
    assert [row.product_id for row in matched] == [same]
    assert matched[0].name_ar == "باراسيتامول ب"
    assert matched[0].sellable == Quantity.zero()

    for product_id in (
        different_strength,
        syrup,
        capsule,
        missing_data,
        other_ingredient,
        wrong_route,
    ):
        assert product_id not in {row.product_id for row in matched}


def test_alternatives_include_unknown_route_and_multi_ingredient_matches(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    source = _product(app, actor, "مركب أ", ingredient="باراسيتامول")
    app.catalog.set_ingredients(
        actor,
        source,
        [
            IngredientInput(name="باراسيتامول", strength="500 mg"),
            IngredientInput(name="كافيين", strength="65 mg"),
        ],
    )
    candidate = _product(
        app,
        actor,
        "مركب ب",
        ingredient=None,
        route="",
    )
    app.catalog.set_ingredients(
        actor,
        candidate,
        [
            IngredientInput(name="كافيين", strength="65 mg"),
            IngredientInput(name="باراسيتامول", strength="500 mg"),
        ],
    )
    reverse_order_mismatch = _product(app, actor, "مركب ج", ingredient="باراسيتامول")

    matched = {row.product_id for row in app.catalog.alternatives(actor, source)}
    assert candidate in matched
    assert reverse_order_mismatch not in matched


def test_search_filters_and_quick_search_by_ingredient(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    tablet = _product(app, actor, "باراسيتامول أقراص")
    capsule = _product(app, actor, "باراسيتامول كبسولات", form="كبسولات", strength="250 mg")
    syrup = _product(app, actor, "شراب باراسيتامول", form="شراب", strength="120 mg/5 ml")
    other = _product(app, actor, "أموكسيسيلين", ingredient="أموكسيسيلين")

    by_ingredient = app.catalog.search_products(actor=actor, ingredient="باراسيتامول")
    assert {row.id for row in by_ingredient} == {tablet, capsule, syrup}

    by_form = app.catalog.search_products(actor=actor, form="كبسولات")
    assert {row.id for row in by_form} == {capsule}

    by_strength = app.catalog.search_products(
        actor=actor, ingredient="باراسيتامول", strength="500 mg"
    )
    assert {row.id for row in by_strength} == {tablet}
    assert other not in {row.id for row in by_strength}

    quick = app.catalog.quick_search(actor=actor, text="باراسيتامول")
    assert {row.product_id for row in quick} == {tablet, capsule, syrup}
    assert all(row.ingredients_summary.startswith("باراسيتامول") for row in quick)


def test_internal_barcode_is_unique_ean13_with_200_prefix(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = _product(app, actor, "باراسيتامول 500")
    unit_id = app.catalog.get_product(product_id, actor=actor).units[0].id

    first = app.catalog.generate_internal_barcode(actor, product_id=product_id, unit_id=unit_id)
    second = app.catalog.generate_internal_barcode(actor, product_id=product_id, unit_id=unit_id)
    assert first.barcode != second.barcode
    assert first.barcode.startswith("200")
    assert is_valid_ean13(first.barcode)
    assert first.symbology == "EAN-13"

    match = app.catalog.find_by_barcode(first.barcode, actor=actor)
    assert match.product_id == product_id
    assert match.unit_id == unit_id


def test_price_history_shows_cost_only_to_authorised_actors(
    container: object, admin: object
) -> None:
    app = _app(container)
    owner = _actor(admin)
    product_id = _product(app, owner, "باراسيتامول 500")
    detail = app.catalog.get_product(product_id, actor=owner)
    app.catalog.change_price(
        owner,
        product_id=product_id,
        unit_id=detail.units[0].id,
        new_price=Money("30.00"),
        reason="تحديث",
    )
    stock_in(app, owner, product_id, qty="10", cost="12.00")

    admin_history = app.catalog.price_history(owner, product_id)
    assert {row.kind for row in admin_history} == {"بيع", "شراء"}
    assert any(row.supplier for row in admin_history if row.kind == "شراء")

    reader = cashier(app, owner)
    cashier_history = app.catalog.price_history(reader, product_id)
    assert {row.kind for row in cashier_history} == {"بيع"}
    assert app.catalog.get_product(product_id, actor=reader).cost_wac == Money.zero()


def test_editing_drug_data_requires_catalogue_edit(container: object, admin: object) -> None:
    app = _app(container)
    owner = _actor(admin)
    product_id = _product(app, owner, "باراسيتامول 500")
    unit_id = app.catalog.get_product(product_id, actor=owner).units[0].id
    reader = cashier(app, owner)

    with pytest.raises(PermissionDeniedError):
        app.catalog.set_ingredients(
            reader, product_id, [IngredientInput(name="باراسيتامول", strength="500 mg")]
        )
    with pytest.raises(PermissionDeniedError):
        app.catalog.generate_internal_barcode(reader, product_id=product_id, unit_id=unit_id)


def test_pos_and_purchasing_keep_working_with_drug_products(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = _product(app, actor, "باراسيتامول 500")
    stock_in(app, actor, product_id, qty="20", cost="10.00")

    suggestions = app.catalog.quick_search(actor=actor, text="باراسيتامول")
    assert suggestions and suggestions[0].sellable == Quantity("20")

    detail = app.catalog.get_product(product_id, actor=actor)
    barcode = app.catalog.add_barcode(
        actor,
        product_id=product_id,
        unit_id=detail.units[0].id,
        code="6221031123450",
    )
    assert barcode > 0
    match = app.catalog.find_by_barcode("6221031123450", actor=actor)
    assert match.product_id == product_id


def test_possible_duplicates_are_advisory_only(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    first = _product(app, actor, "باراسيتامول أ")
    second = _product(app, actor, "باراسيتامول ب")
    similar = app.catalog.possible_duplicates(
        actor,
        name_ar="باراسيتامول",
        form="أقراص",
        strength="500 mg",
        exclude_id=second,
    )
    assert [row.id for row in similar] == [first]
    assert app.catalog.possible_duplicates(actor, name_ar="اسم فريد تمامًا") == []


def test_existing_product_helper_still_works(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor)
    assert app.catalog.get_product(product_id, actor=actor).name_ar == "باراسيتامول 500 مجم"
