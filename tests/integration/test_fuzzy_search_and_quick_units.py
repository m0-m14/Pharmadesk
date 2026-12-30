"""Fuzzy fallback search and quick POS sub-unit dispensing."""

from __future__ import annotations

from typing import cast

from PySide6.QtGui import QShortcut
from tests.support import open_shift, stock_in

from pharmadesk.application.dto import ProductInput, UnitInput
from pharmadesk.application.fuzzy_search import fuzzy_query_tokens, fuzzy_score
from pharmadesk.application.permissions import Actor
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.ui.pages.pos import PosPage

BOX_PRICE = Money("180.00")
STRIP_PRICE = Money("60.00")
TABLET_PRICE = Money("6.00")


def _catalogue_product(
    app: AppContainer,
    actor: Actor,
    *,
    name: str,
    name_en: str,
    scientific: str,
    barcode: str,
) -> int:
    return app.catalog.create_product(
        actor,
        ProductInput(
            name_ar=name,
            name_en=name_en,
            scientific_name=scientific,
            form="أقراص",
            strength="500 مجم",
            base_unit_name="علبة",
            retail_price=Money("25.00"),
            units=(
                UnitInput(
                    name_ar="علبة",
                    factor_to_base=Quantity("1"),
                    retail_price=Money("25.00"),
                    barcode=barcode,
                    is_default_sale=True,
                    is_default_purchase=True,
                ),
            ),
        ),
    )


def _box_strip_tablet_product(
    app: AppContainer, actor: Actor, *, barcode: str = "6224009552313"
) -> tuple[int, int, int, int]:
    product_id = app.catalog.create_product(
        actor,
        ProductInput(
            name_ar="اباديرو اوكس 30 قرص",
            scientific_name="Ibuprofen",
            form="أقراص",
            strength="30 مجم",
            base_unit_name="علبة",
            retail_price=BOX_PRICE,
            units=(
                UnitInput(
                    name_ar="علبة",
                    factor_to_base=Quantity("1"),
                    retail_price=BOX_PRICE,
                    barcode=barcode,
                    is_default_sale=True,
                    is_default_purchase=True,
                ),
            ),
        ),
    )
    detail = app.catalog.get_product(product_id, actor=actor)
    box_id = next(unit.id for unit in detail.units if unit.name_ar == "علبة")
    strip_id = app.catalog.add_unit(
        actor,
        product_id,
        UnitInput(
            name_ar="شريط",
            factor_to_base=Quantity("1"),
            retail_price=Money("0"),
            derived_from_unit_id=box_id,
            sub_unit_count=3,
        ),
    )
    tablet_id = app.catalog.add_unit(
        actor,
        product_id,
        UnitInput(
            name_ar="قرص",
            factor_to_base=Quantity("1"),
            retail_price=Money("0"),
            derived_from_unit_id=strip_id,
            sub_unit_count=10,
        ),
    )
    return product_id, box_id, strip_id, tablet_id


# --------------------------------------------------------------- fuzzy search
def test_fuzzy_score_normalises_hamza_and_catches_single_typos() -> None:
    tokens = fuzzy_query_tokens(["اموكسيسيلن"])
    assert tokens == ("اموكسيسيلن",)
    assert fuzzy_score(tokens, ["أموكسيسيلين 500 مجم"]) >= 0.9
    assert fuzzy_score(["بنادول"], ["بانادول 500 مجم"]) >= 0.9
    assert fuzzy_score(["congestal"], ["Kongestal"]) >= 0.85
    # Unrelated names and pure numbers never produce fuzzy matches.
    assert fuzzy_score(["اسبرين"], ["اموكسيسيلين 500 مجم"]) == 0.0
    assert fuzzy_query_tokens("710001") == ()


def test_quick_search_falls_back_to_arabic_and_latin_typos(
    container: AppContainer, admin: object
) -> None:
    actor = cast(Actor, admin)
    amox = _catalogue_product(
        container,
        actor,
        name="أموكسيسيلين 500 مجم",
        name_en="Amoxicillin",
        scientific="Amoxicillin",
        barcode="710001",
    )
    panadol = _catalogue_product(
        container,
        actor,
        name="بانادول 500 مجم",
        name_en="Panadol",
        scientific="Paracetamol",
        barcode="710002",
    )
    kongestal = _catalogue_product(
        container,
        actor,
        name="كونجستال",
        name_en="Kongestal",
        scientific="Paracetamol",
        barcode="710003",
    )

    # Hamza variant + missing letter.
    arabic = container.catalog.quick_search(actor=actor, text="إموكسيسيلن")
    assert arabic and arabic[0].product_id == amox

    # Arabic typo: one extra alef.
    arabic_typo = container.catalog.quick_search(actor=actor, text="بنادول")
    assert arabic_typo and arabic_typo[0].product_id == panadol

    # Latin spelling variant.
    latin = container.catalog.quick_search(actor=actor, text="congestal")
    assert latin and latin[0].product_id == kongestal

    # The catalogue page shares the same fallback.
    rows = container.catalog.search_products(actor=actor, text="بنادول")
    assert [row.id for row in rows][:1] == [panadol]

    # Exact barcode search stays exact and numeric lookups are never fuzzed.
    barcode = container.catalog.quick_search(actor=actor, text="710001")
    assert barcode and barcode[0].product_id == amox
    assert container.catalog.quick_search(actor=actor, text="999999") == []


# ----------------------------------------------- quick sub-unit dispensing
def test_pos_change_unit_between_box_strip_tablet_and_stock_deduction(
    container: AppContainer, admin: object
) -> None:
    actor = cast(Actor, admin)
    product_id, box_id, strip_id, tablet_id = _box_strip_tablet_product(container, actor)
    stock_in(container, actor, product_id, qty="10", cost="100.00")
    open_shift(container, actor)

    cart = container.pos.new_cart()
    container.pos.add_product(actor, cart, product_id=product_id, quantity=Quantity("1"))
    line = cart.items[0]
    assert (line.unit_name, line.unit_price, line.factor) == (
        "علبة",
        BOX_PRICE,
        Quantity("1"),
    )

    line = container.pos.change_unit(
        actor, cart, product_id=product_id, from_unit_id=box_id, to_unit_id=strip_id
    )
    assert cart.items == [line]
    assert (line.unit_name, line.unit_price, line.factor) == (
        "شريط",
        STRIP_PRICE,
        Quantity("0.333"),
    )
    assert line.qty_units == Quantity("1")
    assert cart.totals().total == STRIP_PRICE

    line = container.pos.change_unit(
        actor, cart, product_id=product_id, from_unit_id=strip_id, to_unit_id=tablet_id
    )
    assert (line.unit_name, line.unit_price, line.factor) == (
        "قرص",
        TABLET_PRICE,
        Quantity("0.033"),
    )
    assert cart.totals().total == TABLET_PRICE

    line = container.pos.change_unit(
        actor, cart, product_id=product_id, from_unit_id=tablet_id, to_unit_id=box_id
    )
    assert (line.unit_name, line.unit_price, line.factor) == ("علبة", BOX_PRICE, Quantity("1"))

    # Sell one strip: stock must drop by the strip's exact base equivalent.
    container.pos.change_unit(
        actor, cart, product_id=product_id, from_unit_id=box_id, to_unit_id=strip_id
    )
    assert cart.totals().total == STRIP_PRICE
    container.sales.post_sale(actor, cart, payment_type="cash")
    detail = container.catalog.get_product(product_id, actor=actor)
    assert detail.on_hand == Quantity("9.667")


def test_pos_quick_unit_buttons_switch_selected_line(
    qtbot: object,
    container: AppContainer,
    admin: object,
) -> None:
    actor = cast(Actor, admin)
    product_id, box_id, strip_id, tablet_id = _box_strip_tablet_product(container, actor)
    stock_in(container, actor, product_id, qty="10", cost="100.00")
    open_shift(container, actor)

    page = PosPage(container)
    assert hasattr(qtbot, "addWidget")
    qtbot.addWidget(page)  # type: ignore[attr-defined]
    page.resize(760, 560)
    page.show()
    page.refresh()
    page._scan_code("6224009552313")

    assert page.unit_bar.isVisible()
    assert [button.text() for button in page._unit_buttons.values()] == [
        "علبة",
        "شريط",
        "قرص",
    ]
    assert page._unit_buttons[box_id].isChecked()

    # Mouse click switches the line, its price and the table immediately.
    page._unit_buttons[strip_id].click()
    assert page.cart.items[0].unit_name == "شريط"
    assert page.cart.items[0].unit_price == STRIP_PRICE
    assert page.table.item(0, 1).text() == "شريط"
    assert page.table.item(0, 4).text() == "60.00"
    assert page._unit_buttons[strip_id].isChecked()

    # Keyboard shortcut Ctrl+3 selects the third available unit (tablet).
    shortcut = next(
        item
        for item in page.findChildren(QShortcut)
        if item.key().toString() == "Ctrl+3"
    )
    shortcut.activated.emit()
    assert page.cart.items[0].unit_name == "قرص"
    assert page.cart.items[0].unit_price == TABLET_PRICE
    assert page.table.item(0, 1).text() == "قرص"
    assert page._unit_buttons[tablet_id].isChecked()
    qtbot.wait(30)  # type: ignore[attr-defined]
    for button in page._unit_buttons.values():
        assert button.width() >= button.sizeHint().width() - 1
        assert button.height() >= button.sizeHint().height() - 1
    assert all(item.product_id == product_id for item in page.cart.items)
