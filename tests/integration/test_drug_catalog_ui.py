"""Phase 6B UI: drug fields, ingredient editor, alternatives, prices, barcode."""

from __future__ import annotations

from typing import cast

import pytest
from tests.support import cashier, stock_in

from pharmadesk.application.dto import IngredientInput, ProductInput, UnitInput
from pharmadesk.application.permissions import Actor
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.ui.formatting import unit_money_text
from pharmadesk.ui.pages import products as products_module
from pharmadesk.ui.pages.pos import PosPage
from pharmadesk.ui.pages.products import (
    AlternativesDialog,
    PriceHistoryDialog,
    ProductDialog,
    ProductsPage,
)


def _drug_product(
    app: AppContainer,
    actor: Actor,
    *,
    name: str = "باراسيتامول 500",
    form: str = "أقراص",
    strength: str = "500 mg",
    route: str = "فموي",
    ingredient: str = "باراسيتامول",
    ingredient_strength: str = "500 mg",
    price: str = "25.00",
) -> int:
    return app.catalog.create_product(
        actor,
        ProductInput(
            name_ar=name,
            scientific_name="Paracetamol",
            name_en="Paracetamol",
            form=form,
            strength=strength,
            route=route,
            pack_size="20 قرص",
            atc_code="N02BE01",
            registration_no="REG-6B",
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
            ingredients=(IngredientInput(name=ingredient, strength=ingredient_strength),),
        ),
    )


@pytest.fixture()
def page(qtbot: object, container: AppContainer, admin: object) -> ProductsPage:
    del admin
    widget = ProductsPage(container)
    assert hasattr(qtbot, "addWidget")
    qtbot.addWidget(widget)  # type: ignore[attr-defined]
    widget.show()
    widget.refresh()
    return widget


def test_products_page_shows_drug_fields_and_ingredients(
    page: ProductsPage, container: AppContainer, admin: object
) -> None:
    actor = cast(Actor, admin)
    _drug_product(container, actor)
    page.refresh()

    assert page.table.rowCount() == 1
    meta = page.meta_label.text()
    assert "الطريق: فموي" in meta
    assert "العبوة: 20 قرص" in meta
    assert "ATC: N02BE01" in meta
    assert "التخزين: أقل من 30" in meta
    assert page.ingredients_table.rowCount() == 1
    assert page.ingredients_table.item(0, 0).text() == "باراسيتامول"
    assert page.ingredients_table.item(0, 1).text() == "500 mg"


def test_product_dialog_creates_drug_product_with_ingredients(
    qtbot: object, container: AppContainer, admin: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    del admin
    warnings: list[str] = []
    monkeypatch.setattr(
        products_module, "warning", lambda *args, **kwargs: warnings.append(str(args))
    )
    dialog = ProductDialog(container)
    assert hasattr(qtbot, "addWidget")
    qtbot.addWidget(dialog)  # type: ignore[attr-defined]

    dialog.name_ar.setText("دواء جديد فريد")
    dialog.scientific.setText("Paracetamol")
    dialog.form.setText("أقراص")
    dialog.strength.setText("500 mg")
    dialog.route.setText("فموي")
    dialog.pack_size.setText("20 قرص")
    dialog.atc_code.setText("N02BE01")
    dialog.registration_no.setText("REG-NEW")
    dialog.storage_conditions.setText("بعيدًا عن الضوء")
    dialog.price.set_money(Money("30.00"))
    dialog.ingredients.item(0, 0).setText("باراسيتامول")
    dialog.ingredients.item(0, 1).setText("500 mg")
    dialog.on_accept()

    assert not warnings, warnings
    assert dialog.product_id is not None
    detail = container.catalog.get_product(dialog.product_id, actor=container.require_actor())
    assert detail.route == "فموي"
    assert detail.pack_size == "20 قرص"
    assert detail.atc_code == "N02BE01"
    assert detail.registration_no == "REG-NEW"
    assert detail.storage_conditions == "بعيدًا عن الضوء"
    assert [item.name for item in detail.ingredients] == ["باراسيتامول"]
    assert detail.ingredients[0].strength_text == "500 mg"


def test_product_dialog_saves_edited_ingredients(
    qtbot: object, container: AppContainer, admin: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    actor = cast(Actor, admin)
    product_id = _drug_product(container, actor)
    monkeypatch.setattr(products_module, "warning", lambda *args, **kwargs: None)
    detail = container.catalog.get_product(product_id, actor=actor)

    dialog = ProductDialog(container, detail=detail)
    assert hasattr(qtbot, "addWidget")
    qtbot.addWidget(dialog)  # type: ignore[attr-defined]
    dialog.ingredients.item(0, 1).setText("250 mg")
    dialog._add_ingredient_row()
    dialog.ingredients.item(1, 0).setText("كافيين")
    dialog.ingredients.item(1, 1).setText("65 mg")
    dialog.on_accept()

    refreshed = container.catalog.get_product(product_id, actor=actor)
    assert [(item.name, item.strength_text) for item in refreshed.ingredients] == [
        ("باراسيتامول", "250 mg"),
        ("كافيين", "65 mg"),
    ]


def test_alternatives_dialog_is_read_only_with_clinical_warning(
    qtbot: object, container: AppContainer, admin: object
) -> None:
    actor = cast(Actor, admin)
    source = _drug_product(container, actor, name="باراسيتامول أ")
    _drug_product(container, actor, name="باراسيتامول ب")
    rows = container.catalog.alternatives(actor, source)
    assert len(rows) == 1

    dialog = AlternativesDialog(list(rows))
    assert hasattr(qtbot, "addWidget")
    qtbot.addWidget(dialog)  # type: ignore[attr-defined]
    labels = [label.text() for label in dialog.findChildren(products_module.QLabel) if label.text()]
    assert any("ليست توصية سريرية" in text for text in labels)
    ok_button = dialog.buttons.button(products_module.QDialogButtonBox.StandardButton.Ok)
    assert ok_button.text() == "إغلاق"
    assert not dialog.buttons.button(
        products_module.QDialogButtonBox.StandardButton.Cancel
    ).isVisible()


def test_price_history_dialog_lists_sale_and_purchase_rows(
    qtbot: object, container: AppContainer, admin: object
) -> None:
    actor = cast(Actor, admin)
    product_id = _drug_product(container, actor)
    detail = container.catalog.get_product(product_id, actor=actor)
    container.catalog.change_price(
        actor,
        product_id=product_id,
        unit_id=detail.units[0].id,
        new_price=Money("30.00"),
        reason="تحديث",
    )
    stock_in(container, actor, product_id, qty="10", cost="12.00")
    rows = container.catalog.price_history(actor, product_id)

    dialog = PriceHistoryDialog("باراسيتامول 500", list(rows))
    assert hasattr(qtbot, "addWidget")
    qtbot.addWidget(dialog)  # type: ignore[attr-defined]
    table = dialog.findChild(products_module.QTableWidget)
    assert table is not None
    assert table.rowCount() == len(rows) >= 2
    kinds = {table.item(row, 1).text() for row in range(table.rowCount())}
    assert kinds == {"بيع", "شراء"}


def test_generate_internal_barcode_button_adds_code(
    page: ProductsPage,
    container: AppContainer,
    admin: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    actor = cast(Actor, admin)
    product_id = _drug_product(container, actor)
    page.refresh()
    assert page._detail is not None and page._detail.id == product_id
    detail = page._detail
    labels = [f"{unit.name_ar} — {unit_money_text(unit.retail_price)}" for unit in detail.units]
    monkeypatch.setattr(
        products_module.QInputDialog,
        "getItem",
        lambda *args, **kwargs: (labels[0], True),
    )
    captured: list[str] = []
    monkeypatch.setattr(products_module, "info", lambda *args, **kwargs: captured.append(str(args)))

    page._generate_internal_barcode()

    assert captured
    assert page.barcodes_table.rowCount() == 1
    code = page.barcodes_table.item(0, 0).text()
    assert code.startswith("200") and len(code) == 13
    assert container.catalog.find_by_barcode(code, actor=actor).product_id == product_id


def test_cashier_sees_read_only_catalogue(
    qtbot: object, container: AppContainer, admin: object
) -> None:
    actor = cast(Actor, admin)
    _drug_product(container, actor)
    container.actor = cashier(container, actor)

    widget = ProductsPage(container)
    assert hasattr(qtbot, "addWidget")
    qtbot.addWidget(widget)  # type: ignore[attr-defined]
    widget.show()
    widget.refresh()

    assert widget.add_button.isHidden()
    assert widget.edit_button.isHidden()
    assert widget.generate_barcode_button.isHidden()
    # Read-only comparison and price history stay available.
    assert not widget.alternatives_button.isHidden()
    assert not widget.price_history_button.isHidden()


def test_pos_tooltip_includes_active_ingredients(
    qtbot: object, container: AppContainer, admin: object
) -> None:
    actor = cast(Actor, admin)
    _drug_product(container, actor, name="باراسيتامول بحث")
    container.actor = actor

    pos = PosPage(container)
    assert hasattr(qtbot, "addWidget")
    qtbot.addWidget(pos)  # type: ignore[attr-defined]
    pos.show()
    pos.refresh()
    pos.scan.setText("باراسيتامول")
    pos._search_text = "باراسيتامول"
    pos._run_quick_search()

    assert pos.suggestions.count() == 1
    tooltip = pos.suggestions.item(0).toolTip()
    assert "المواد الفعالة" in tooltip
    assert "باراسيتامول 500 mg" in tooltip
