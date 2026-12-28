"""Planning UI tests: table render, filters, dialogs, and navigation."""

from __future__ import annotations

from typing import cast

import pytest
from tests.support import add_product, add_supplier, stock_in

from pharmadesk.application.permissions import Actor
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.domain.quantity import Quantity
from pharmadesk.ui.main_window import MainWindow
from pharmadesk.ui.pages.dashboard import DashboardPage
from pharmadesk.ui.pages.planning import (
    CreatePlanningDraftDialog,
    PlanningPage,
    PlanningQuantityDialog,
)


@pytest.fixture()
def window(qtbot: object, container: AppContainer, admin: object) -> MainWindow:
    del admin
    main = MainWindow(container)
    assert hasattr(qtbot, "addWidget")
    qtbot.addWidget(main)  # type: ignore[attr-defined]
    main.show()
    return main


def _seed_planning_items(container: AppContainer, actor: Actor) -> tuple[int, int]:
    supplier = add_supplier(container, actor, name="مورد رئيسي")
    p1 = add_product(container, actor, name="أموكسيسيلين 500", barcode="920001", min_stock="10")
    stock_in(
        container,
        actor,
        p1,
        qty="3",
        cost="15.00",
        batch_no="B-AMX-01",
        supplier_id=supplier,
    )
    p2 = add_product(container, actor, name="سيتال شراب", barcode="920002", min_stock="5")
    return p1, p2


def test_planning_page_loads_and_displays_plan(
    window: MainWindow, container: AppContainer, admin: Actor
) -> None:
    _seed_planning_items(container, admin)
    window.open_page("planning")
    page = cast(PlanningPage, window.current_page())
    assert isinstance(page, PlanningPage)

    assert page.total_card.value.text() == "2"
    assert page.low_card.value.text() == "1"
    assert page.out_card.value.text() == "1"
    assert page.table.rowCount() == 2


def test_planning_page_filter_priority(
    window: MainWindow, container: AppContainer, admin: Actor
) -> None:
    _seed_planning_items(container, admin)
    window.open_page("planning")
    page = cast(PlanningPage, window.current_page())

    index = page.priority_filter.findData("out")
    assert index >= 0
    page.priority_filter.setCurrentIndex(index)
    assert page.table.rowCount() == 1
    item = page.table.item(0, 1)
    assert item is not None and "سيتال شراب" in item.text()


def test_planning_quantity_dialog(
    window: MainWindow, container: AppContainer, admin: Actor
) -> None:
    _seed_planning_items(container, admin)
    window.open_page("planning")
    page = cast(PlanningPage, window.current_page())

    assert len(page._rows) >= 1
    row = page._rows[0]
    dialog = PlanningQuantityDialog(row, Quantity("12"), page)
    dialog.on_accept()
    assert dialog.quantity == Quantity("12")


def test_create_planning_draft_dialog(
    window: MainWindow, container: AppContainer, admin: Actor
) -> None:
    _seed_planning_items(container, admin)
    window.open_page("planning")
    page = cast(PlanningPage, window.current_page())

    rows = [r for r in page._rows if r.name == "أموكسيسيلين 500"]
    assert len(rows) == 1
    quantities = {rows[0].product_id: Quantity("7")}

    dialog = CreatePlanningDraftDialog(container, rows, quantities, rows[0].last_supplier_id, page)
    assert dialog.supplier.count() >= 1
    dialog.on_accept()
    assert dialog.draft_result is not None
    assert dialog.draft_result.invoice_id > 0


def test_dashboard_to_planning_navigation(
    window: MainWindow, container: AppContainer, admin: Actor
) -> None:
    _seed_planning_items(container, admin)
    window.open_page("dashboard")
    dash = cast(DashboardPage, window.current_page())
    assert isinstance(dash, DashboardPage)

    assert dash.planning_button.isVisible()
    dash.planning_button.click()
    assert window.active_key() == "planning"
    assert isinstance(window.current_page(), PlanningPage)
