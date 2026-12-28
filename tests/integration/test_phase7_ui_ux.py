"""Phase 7F: layout smoke tests at the three supported desktop sizes."""

from __future__ import annotations

from typing import cast

import pytest
from PySide6.QtGui import QShortcut
from tests.support import add_product, add_supplier, stock_in

from pharmadesk.application.permissions import Actor
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.ui.main_window import MainWindow
from pharmadesk.ui.pages.dashboard import DashboardPage
from pharmadesk.ui.pages.planning import PlanningPage
from pharmadesk.ui.pages.pos import PosPage
from pharmadesk.ui.pages.returns import ReturnsPage


@pytest.fixture()
def window(qtbot: object, container: AppContainer, admin: object) -> MainWindow:
    del admin
    main = MainWindow(container)
    assert hasattr(qtbot, "addWidget")
    qtbot.addWidget(main)  # type: ignore[attr-defined]
    main.show()
    return main


@pytest.mark.parametrize("size", [(1366, 768), (1536, 864), (1920, 1080)])
def test_core_pages_layout_without_overflow(
    qtbot: object,
    window: MainWindow,
    container: AppContainer,
    admin: object,
    size: tuple[int, int],
) -> None:
    actor = cast(Actor, admin)
    product_id = add_product(container, actor, name="بانادول اكسترا", barcode="740001")
    stock_in(container, actor, product_id, qty="4", supplier_id=add_supplier(container, actor))

    window.resize(*size)
    qtbot.wait(30)  # type: ignore[attr-defined]
    assert (window.width(), window.height()) == size
    assert window.minimumWidth() <= size[0]
    assert window.minimumHeight() <= size[1]

    for key in ("dashboard", "pos", "products", "reports", "planning"):
        window.open_page(key)
        qtbot.wait(20)  # type: ignore[attr-defined]
        page = window.current_page()
        wrapper = window._wrappers[key]
        assert page is not None
        assert page.isVisible()
        assert page.width() <= wrapper.viewport().width() + 2
        assert page.minimumSizeHint().width() <= wrapper.viewport().width() + 8


def test_pos_cart_shows_expiry_column_at_all_sizes(
    qtbot: object, window: MainWindow, container: AppContainer, admin: object
) -> None:
    actor = cast(Actor, admin)
    product_id = add_product(container, actor, name="ديكلوفيناك 50", barcode="740002")
    stock_in(container, actor, product_id, qty="5", batch_no="UI-B", expiry_date="2027-05-31")

    window.resize(1366, 768)
    window.open_page("pos")
    qtbot.wait(30)  # type: ignore[attr-defined]
    page = cast(PosPage, window.current_page())

    container.pos.scan(actor, page.cart, "740002", None)
    page._after_cart_change()
    qtbot.wait(20)  # type: ignore[attr-defined]

    assert page.table.columnCount() == 7
    assert page.table.horizontalHeaderItem(3).text() == "الصلاحية"
    assert "2027-05-31" in page.table.item(0, 3).text()


def test_sidebar_cycles_without_losing_navigation(window: MainWindow) -> None:
    for mode, expected in (("compact", 68), ("hidden", 0), ("expanded", 250)):
        window._apply_sidebar_mode(mode, animate=False, persist=False)
        assert window.sidebar.width() == expected
        assert window.sidebar_mode == mode

    assert window.available_pages()


def test_planning_declares_the_lead_time_column(qtbot: object, window: MainWindow) -> None:
    window.open_page("planning")
    qtbot.wait(30)  # type: ignore[attr-defined]
    page = cast(PlanningPage, window.current_page())

    headers = [page.table.horizontalHeaderItem(i).text() for i in range(page.table.columnCount())]
    assert "مدة التوريد" in headers


def test_dashboard_puts_actionable_alerts_in_one_ordered_line(
    qtbot: object, window: MainWindow, container: AppContainer, admin: object
) -> None:
    actor = cast(Actor, admin)
    low = add_product(container, actor, name="صنف قرب الحد", barcode="740003", min_stock="5")
    stock_in(container, actor, low, qty="2", supplier_id=add_supplier(container, actor))

    window.open_page("dashboard")
    qtbot.wait(40)  # type: ignore[attr-defined]
    page = cast(DashboardPage, window.current_page())

    text = page.action_label.text()
    assert text.startswith("يتطلب إجراء:")
    assert "صنفًا وصل حد الطلب" in text
    assert "اقتراح إعادة طلب" in text


def test_returns_page_exposes_search_and_refresh_shortcuts(
    qtbot: object, window: MainWindow
) -> None:
    window.open_page("returns")
    qtbot.wait(30)  # type: ignore[attr-defined]
    page = cast(ReturnsPage, window.current_page())

    sequences = {shortcut.key().toString() for shortcut in page.findChildren(QShortcut)}
    assert {"F2", "F5"} <= sequences
    assert page.refresh_button.text().endswith("(F5)")
    page.search.setText("INV-")
    page._focus_search()
    assert page.search.selectedText() == "INV-"
