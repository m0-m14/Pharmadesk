"""Phase 7A: POS FEFO preview, batch column and keyboard shortcuts."""

from __future__ import annotations

from typing import cast

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QShortcut
from tests.support import add_product, add_supplier, open_shift, stock_in

from pharmadesk.application.permissions import Actor
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.domain.quantity import Quantity
from pharmadesk.ui.pages import pos as pos_module
from pharmadesk.ui.pages.pos import PosPage


@pytest.fixture()
def pos_page(qtbot: object, container: AppContainer, admin: object) -> PosPage:
    del admin
    page = PosPage(container)
    assert hasattr(qtbot, "addWidget")
    qtbot.addWidget(page)  # type: ignore[attr-defined]
    page.show()
    page.refresh()
    return page


def test_cart_preview_shows_fefo_batches_and_nearest_expiry(
    pos_page: PosPage, container: AppContainer, admin: object
) -> None:
    actor = cast(Actor, admin)
    product_id = add_product(container, actor, name="سيفيكسيم 400", barcode="720001", min_stock="5")
    supplier_id = add_supplier(container, actor)
    stock_in(
        container,
        actor,
        product_id,
        qty="10",
        batch_no="LATE",
        expiry_date="2028-06-30",
        supplier_id=supplier_id,
    )
    stock_in(
        container,
        actor,
        product_id,
        qty="3",
        batch_no="EARLY",
        expiry_date="2027-01-31",
        supplier_id=supplier_id,
    )
    open_shift(container, actor)

    container.pos.scan(actor, pos_page.cart, "720001", Quantity("5"))
    pos_page._after_cart_change()

    plan = container.pos.cart_batch_plan(actor, pos_page.cart)
    assert [(line.batch_no, line.quantity) for line in plan] == [
        ("EARLY", Quantity("3")),
        ("LATE", Quantity("2")),
    ]
    assert pos_page._batch_plan
    assert pos_page.table.horizontalHeaderItem(3).text() == "الصلاحية"
    assert "2027-01-31" in pos_page.table.item(0, 3).text()
    assert "2 دفعات" in pos_page.table.item(0, 3).text()
    assert "EARLY" in pos_page.table.item(0, 3).toolTip()
    assert "LATE" in pos_page.table.item(0, 3).toolTip()


def test_pos_shortcuts_are_registered_and_help_lists_them(
    pos_page: PosPage, monkeypatch: pytest.MonkeyPatch
) -> None:
    sequences = {shortcut.key().toString() for shortcut in pos_page.findChildren(QShortcut)}

    assert {"F1", "F2", "F3", "F4", "F6", "F7", "F8", "F9"} <= sequences

    captured: dict[str, str] = {}

    def fake_info(_parent: object, title: str, text: str) -> None:
        captured["title"] = title
        captured["text"] = text

    monkeypatch.setattr(pos_module, "info", fake_info)
    pos_page._show_shortcuts()

    assert captured["title"] == "اختصارات شاشة البيع"
    assert "F7" in captured["text"]
    assert "Alt+1" in captured["text"]


def test_alt_digit_adds_a_suggestion_without_mouse(
    qtbot: object, pos_page: PosPage, container: AppContainer, admin: object
) -> None:
    actor = cast(Actor, admin)
    product_id = add_product(container, actor, name="أزيثرومايسين 250", barcode="720002")
    stock_in(container, actor, product_id, qty="10")
    open_shift(container, actor)

    pos_page.scan.setText("ازيثرومايسين")
    qtbot.wait(260)  # type: ignore[attr-defined]
    assert pos_page.suggestions.count() == 1

    qtbot.keyClick(  # type: ignore[attr-defined]
        pos_page.scan, Qt.Key.Key_1, Qt.KeyboardModifier.AltModifier
    )
    qtbot.wait(20)  # type: ignore[attr-defined]

    assert [item.product_id for item in pos_page.cart.items] == [product_id]
