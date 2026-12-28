"""POS fast lane: live search, last-item feedback, quantity Enter and receipts."""

from __future__ import annotations

from typing import cast

import pytest
from tests.support import add_customer, add_product, add_supplier, open_shift, stock_in

from pharmadesk.application.permissions import Actor
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.ui.pages import pos as pos_module
from pharmadesk.ui.pages.pos import PosPage, QuickCustomerDialog


@pytest.fixture()
def pos_page(qtbot: object, container: AppContainer, admin: object) -> PosPage:
    del admin
    page = PosPage(container)
    assert hasattr(qtbot, "addWidget")
    qtbot.addWidget(page)  # type: ignore[attr-defined]
    page.show()
    page.refresh()
    return page


def test_quick_search_ranks_barcode_and_reports_sellable(
    container: AppContainer, admin: object
) -> None:
    actor = cast(Actor, admin)
    first = add_product(container, actor, name="باراسيتامول 500 مجم", barcode="690001")
    second = add_product(container, actor, name="باراسيتامول 1 جم", barcode="690002")
    supplier_id = add_supplier(container, actor)
    stock_in(container, actor, first, qty="7", supplier_id=supplier_id)
    stock_in(container, actor, second, qty="3", supplier_id=supplier_id)

    by_barcode = container.catalog.quick_search(actor=actor, text="690001")
    assert by_barcode
    assert by_barcode[0].product_id == first
    assert by_barcode[0].sellable == Quantity("7")
    assert by_barcode[0].unit_name
    assert by_barcode[0].retail_price == Money("25.00")

    by_name = container.catalog.quick_search(actor=actor, text="باراسيتامول")
    assert {row.product_id for row in by_name} == {first, second}
    assert all(row.sellable > Quantity.zero() for row in by_name)

    assert container.catalog.quick_search(actor=actor, text="   ") == []


def test_quick_search_excludes_expired_from_sellable(
    container: AppContainer, admin: object
) -> None:
    actor = cast(Actor, admin)
    product_id = add_product(container, actor, name="صنف منتهي", barcode="690003")
    stock_in(container, actor, product_id, qty="9", expiry_date="2020-01-01")

    results = container.catalog.quick_search(actor=actor, text="صنف منتهي")

    assert results
    assert results[0].sellable == Quantity.zero()


def test_pos_live_search_then_enter_adds_best_match(
    qtbot: object, pos_page: PosPage, container: AppContainer, admin: object
) -> None:
    actor = cast(Actor, admin)
    product_id = add_product(container, actor, name="باراسيتامول 500 مجم", barcode="500001")
    stock_in(container, actor, product_id, qty="20")
    open_shift(container, actor)

    pos_page.scan.setText("باراس")
    qtbot.wait(260)  # type: ignore[attr-defined]

    assert pos_page.suggestions.isVisible()
    assert pos_page.suggestions.count() == 1
    assert pos_page.suggestions.currentRow() == 0

    pos_page._manual_entry()

    assert len(pos_page.cart.items) == 1
    assert pos_page.cart.items[0].product_id == product_id
    assert pos_page.scan.text() == ""
    assert not pos_page.suggestions.isVisible()
    assert pos_page.last_item_label.isVisible()
    assert "باراسيتامول" in pos_page.last_item_label.text()
    assert "25.00" in pos_page.last_item_label.text()
    assert pos_page.table.currentRow() == 0
    assert pos_page.quantity.text() == "1"


def test_pos_keyboard_navigation_picks_second_suggestion(
    qtbot: object, pos_page: PosPage, container: AppContainer, admin: object
) -> None:
    actor = cast(Actor, admin)
    first = add_product(container, actor, name="أموكسيسيلين 250", barcode="510001")
    second = add_product(container, actor, name="أموكسيسيلين 500", barcode="510002")
    supplier_id = add_supplier(container, actor)
    stock_in(container, actor, first, supplier_id=supplier_id)
    stock_in(container, actor, second, supplier_id=supplier_id)
    open_shift(container, actor)

    pos_page.scan.setText("أموكسيسيلين")
    qtbot.wait(260)  # type: ignore[attr-defined]
    assert pos_page.suggestions.count() == 2

    pos_page._move_suggestion(1)
    chosen = pos_page.suggestions.currentRow()
    pos_page._manual_entry()

    assert len(pos_page.cart.items) == 1
    expected = first if chosen == 0 else second
    assert pos_page.cart.items[0].product_id == expected


def test_quantity_enter_applies_and_returns_to_scan(
    pos_page: PosPage, container: AppContainer, admin: object
) -> None:
    actor = cast(Actor, admin)
    product_id = add_product(container, actor, name="سيفالكسين", barcode="520001")
    stock_in(container, actor, product_id, qty="20")
    open_shift(container, actor)

    pos_page._scan_code("520001")
    pos_page.quantity.setText("4")
    pos_page.quantity.returnPressed.emit()

    assert pos_page.cart.items[0].qty_units == Quantity("4")
    assert pos_page.table.currentRow() == 0
    assert pos_page.quantity.text() == "4"
    assert pos_page.scan.hasFocus()


def test_delete_shortcut_never_removes_a_line_while_typing(
    pos_page: PosPage, container: AppContainer, admin: object
) -> None:
    actor = cast(Actor, admin)
    product_id = add_product(container, actor, name="ميترونيدازول", barcode="540001")
    stock_in(container, actor, product_id, qty="10")
    open_shift(container, actor)
    pos_page._scan_code("540001")

    pos_page.scan.setFocus()
    pos_page._remove_selected()
    assert len(pos_page.cart.items) == 1

    pos_page.table.setFocus()
    pos_page.table.selectRow(0)
    pos_page._remove_selected()
    assert pos_page.cart.items == []


def test_receipt_uses_customer_name_without_balance(
    qtbot: object,
    pos_page: PosPage,
    container: AppContainer,
    admin: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    actor = cast(Actor, admin)
    product_id = add_product(container, actor, name="ديكلوفيناك", barcode="530001")
    stock_in(container, actor, product_id, qty="10")
    open_shift(container, actor)
    customer_id = add_customer(container, actor, name="أحمد علي")

    credit_cart = container.pos.new_cart()
    container.pos.scan(actor, credit_cart, "530001", Quantity("1"))
    result = container.sales.post_sale(
        actor,
        credit_cart,
        payment_type="credit",
        customer_id=customer_id,
        down_payment=Money.zero(),
    )

    pos_page._load_customers()
    index = pos_page.customer.findData(customer_id)
    assert index >= 0
    pos_page.customer.setCurrentIndex(index)
    assert "مستحق" in pos_page.customer.currentText()
    assert pos_page._current_customer_name() == "أحمد علي"

    captured: dict[str, str] = {}

    class FakePreview:
        def __init__(self, prepared: object, parent: object = None) -> None:
            captured["html"] = prepared.html  # type: ignore[attr-defined]

        def exec(self) -> int:
            return 0

    monkeypatch.setattr(pos_module, "ReceiptPreviewDialog", FakePreview)
    pos_page._finish_sale(result)

    assert "أحمد علي" in captured["html"]
    assert "المتبقي" in captured["html"]
    assert "الباقي للعميل" not in captured["html"]


def test_quick_customer_dialog_creates_customer(
    qtbot: object, container: AppContainer, admin: object
) -> None:
    actor = cast(Actor, admin)
    dialog = QuickCustomerDialog(container)
    assert hasattr(qtbot, "addWidget")
    qtbot.addWidget(dialog)  # type: ignore[attr-defined]
    dialog.name.setText("مريم حسن")
    dialog.phone.setText("01000000001")

    dialog.on_accept()

    assert dialog.customer_id is not None
    customers = container.customers.list_customers(actor=actor)
    assert any(customer.name_ar == "مريم حسن" for customer in customers)
