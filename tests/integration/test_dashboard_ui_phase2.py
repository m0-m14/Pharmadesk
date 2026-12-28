"""Dashboard UI: navigation targets, responsive cards, and cost hiding."""

from __future__ import annotations

from datetime import timedelta
from typing import cast

import pytest
from tests.support import add_product, add_supplier, cashier, open_shift, stock_in

from pharmadesk.application.permissions import Actor
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.ui.main_window import MainWindow
from pharmadesk.ui.pages.dashboard import DashboardPage
from pharmadesk.ui.pages.products import ProductsPage
from pharmadesk.ui.pages.reports import ReportsPage


@pytest.fixture()
def window(qtbot: object, container: AppContainer, admin: object) -> MainWindow:
    del admin
    main = MainWindow(container)
    assert hasattr(qtbot, "addWidget")
    qtbot.addWidget(main)  # type: ignore[attr-defined]
    main.show()
    return main


def _seed_alerts(container: AppContainer, actor: Actor) -> None:
    low = add_product(container, actor, name="صنف منخفض", barcode="810001", min_stock="5")
    stock_in(
        container,
        actor,
        low,
        qty="2",
        cost="10.00",
        batch_no="UI-L",
        supplier_id=add_supplier(container, actor, name="مورد الواجهة"),
    )
    expiring = add_product(container, actor, name="قارب الانتهاء", barcode="810002", min_stock="0")
    today = container.clock.today()
    stock_in(
        container,
        actor,
        expiring,
        qty="2",
        cost="10.00",
        batch_no="UI-E",
        expiry_date=(today + timedelta(days=20)).isoformat(),
        supplier_id=add_supplier(container, actor, name="مورد الصلاحية"),
    )
    open_shift(container, actor)


def test_alert_cards_navigate_to_filtered_screens(
    qtbot: object, window: MainWindow, container: AppContainer, admin: object
) -> None:
    actor = cast(Actor, admin)
    _seed_alerts(container, actor)
    window.open_page("dashboard")
    qtbot.wait(50)  # type: ignore[attr-defined]
    page = cast(DashboardPage, window.current_page())

    assert page.low_stock_alert.value.text() == "1"
    assert page.expiring_alert.value.text() == "1"

    page.low_stock_alert.clicked.emit()
    qtbot.wait(20)  # type: ignore[attr-defined]
    products = cast(ProductsPage, window.current_page())
    assert isinstance(products, ProductsPage)
    assert products.stock_filter.currentData() == "low"
    assert products.table.rowCount() == 1

    page.expiring_alert.clicked.emit()
    qtbot.wait(20)  # type: ignore[attr-defined]
    reports = cast(ReportsPage, window.current_page())
    assert isinstance(reports, ReportsPage)
    assert reports.tabs.currentIndex() == 5
    assert reports.expiry_days.value() == 90


def test_dashboard_cards_reflow_without_overflow(qtbot: object, window: MainWindow) -> None:
    window.resize(1200, 720)
    window.open_page("dashboard")
    qtbot.wait(60)  # type: ignore[attr-defined]
    page = cast(DashboardPage, window.current_page())
    wide_width = page.width()
    wide_columns = page._stat_columns
    assert wide_columns == DashboardPage._columns_for_width(wide_width)
    for card in page._stat_cards:
        geometry = card.geometry()
        assert geometry.x() >= 0
        assert geometry.x() + geometry.width() <= page.width() + 1

    window.resize(910, 512)
    qtbot.wait(60)  # type: ignore[attr-defined]
    narrow_width = page.width()
    narrow_columns = page._stat_columns
    assert narrow_columns == DashboardPage._columns_for_width(narrow_width)
    for card in page._stat_cards:
        geometry = card.geometry()
        assert geometry.x() + geometry.width() <= page.width() + 1

    assert narrow_width <= wide_width
    assert narrow_columns <= wide_columns
    assert DashboardPage._columns_for_width(900) == 3
    assert DashboardPage._columns_for_width(600) == 2
    assert DashboardPage._columns_for_width(400) == 1


def test_dashboard_does_not_instantiate_pos_page(qtbot: object, window: MainWindow) -> None:
    window.open_page("dashboard")
    qtbot.wait(20)  # type: ignore[attr-defined]
    assert "pos" not in window._pages


def test_cashier_sees_margin_as_unavailable(
    qtbot: object, container: AppContainer, admin: object
) -> None:
    actor = cashier(container, cast(Actor, admin))
    container.actor = actor
    main = MainWindow(container)
    assert hasattr(qtbot, "addWidget")
    qtbot.addWidget(main)  # type: ignore[attr-defined]
    main.show()
    main.open_page("dashboard")
    qtbot.wait(50)  # type: ignore[attr-defined]
    page = cast(DashboardPage, main.current_page())

    assert page.top_value_table.columnCount() == 2
    texts = [
        page.margin_table.item(row, 1).text()
        for row in range(page.margin_table.rowCount())
        if page.margin_table.item(row, 1) is not None
    ]
    assert any("غير متاح" in text for text in texts)
    labels = [
        page.margin_table.item(row, 0).text()
        for row in range(page.margin_table.rowCount())
        if page.margin_table.item(row, 0) is not None
    ]
    assert "تكلفة المبيعات الصافية" not in labels
    main.close()


def test_storekeeper_dashboard_skips_unreadable_sections(
    qtbot: object, container: AppContainer, admin: object
) -> None:
    admin_actor = cast(Actor, admin)
    container.auth.create_user(
        admin_actor,
        username="store1",
        full_name="أمين مخزن",
        password="StrongPass1",
        role_code="STOREKEEPER",
    )
    temporary = container.auth.authenticate("store1", "StrongPass1")
    actor = container.auth.change_own_password(temporary, "StrongPass1", "StrongPass2")
    container.actor = actor

    main = MainWindow(container)
    assert hasattr(qtbot, "addWidget")
    qtbot.addWidget(main)  # type: ignore[attr-defined]
    main.show()
    main.open_page("dashboard")
    qtbot.wait(50)  # type: ignore[attr-defined]
    page = cast(DashboardPage, main.current_page())

    # No sales permission: the recent-invoice table stays empty instead of raising.
    assert page.recent.rowCount() == 0
    # Purchases are readable, customer balances are not.
    assert page.supplier_debt.value.text() != "غير متاح"
    assert page.customer_debt.value.text() == "غير متاح"
    main.close()
