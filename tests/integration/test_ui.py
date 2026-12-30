"""UI smoke tests: navigation, permissions and scanner routing (offscreen)."""

from __future__ import annotations

from typing import cast

import pytest
from PySide6.QtCore import QSize
from tests.support import (
    add_customer,
    add_product,
    cashier,
    open_shift,
    stock_in,
)

from pharmadesk.application.permissions import Actor
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.ui.login import LoginDialog
from pharmadesk.ui.main_window import MainWindow
from pharmadesk.ui.pages.cash import CashPage
from pharmadesk.ui.pages.dashboard import DashboardPage
from pharmadesk.ui.pages.pos import CashCheckoutDialog, PosPage
from pharmadesk.ui.pages.products import ProductsPage
from pharmadesk.ui.pages.reports import ReportsPage
from pharmadesk.ui.pages.settings import SettingsPage

ADMIN_PAGES = {
    "dashboard",
    "pos",
    "returns",
    "products",
    "catalogue_sync",
    "purchases",
    "planning",
    "suppliers",
    "customers",
    "inventory",
    "stocktake",
    "cash",
    "reports",
    "users",
    "settings",
    "backup",
    "import",
    "audit",
}


@pytest.fixture()
def window(qtbot: object, container: AppContainer, admin: object) -> MainWindow:
    del admin
    main = MainWindow(container)
    assert hasattr(qtbot, "addWidget")
    qtbot.addWidget(main)  # type: ignore[attr-defined]
    main.show()
    return main


def test_admin_can_open_every_page(window: MainWindow) -> None:
    assert set(window.available_pages()) == ADMIN_PAGES
    for key in window.available_pages():
        window.open_page(key)
    assert window.stack.count() == len(ADMIN_PAGES)
    assert window.current_page() is not None
    closed: list[bool] = []
    window.closed.connect(lambda: closed.append(True))
    window.close()
    assert closed == [True]


@pytest.mark.parametrize(
    ("desktop", "expected_min"),
    [
        ((1366, 768), (960, 640)),
        ((1092, 614), (960, 582)),
        ((910, 512), (910, 480)),
        ((853, 480), (853, 480)),
    ],
)
def test_window_sizes_fit_high_dpi_desktops(
    desktop: tuple[int, int], expected_min: tuple[int, int]
) -> None:
    # 1366x768 at 125% -> 1092x614 logical, at 150% -> 910x512 logical.
    initial, minimum = MainWindow._window_sizes(QSize(*desktop))
    assert minimum.width() <= desktop[0]
    assert minimum.height() <= desktop[1]
    assert (minimum.width(), minimum.height()) == expected_min
    assert initial.width() >= minimum.width()
    assert initial.height() >= minimum.height()


def test_dashboard_stat_values_fit_at_minimum_window_size(
    qtbot: object, window: MainWindow
) -> None:
    assert hasattr(qtbot, "wait")
    window.resize(1200, 720)
    window.open_page("dashboard")
    qtbot.wait(50)  # type: ignore[attr-defined]
    page = cast(DashboardPage, window.current_page())
    assert page.width() < 1100
    for card in page._stat_cards:
        card.set_value("60,000.00")
    qtbot.wait(50)  # type: ignore[attr-defined]
    for card in page._stat_cards:
        assert card.value.width() + 2 >= card.value.sizeHint().width()


def test_every_page_is_reachable_at_small_logical_desktop(
    qtbot: object, window: MainWindow
) -> None:
    # 1366x768 at 150% scaling gives a 910x512 logical desktop.
    window.setMinimumSize(QSize(640, 480))
    window.resize(910, 512)
    qtbot.wait(20)  # type: ignore[attr-defined]
    for key in window.available_pages():
        window.open_page(key)
        wrapper = window.stack.currentWidget()
        assert wrapper is window._wrappers[key]
        assert wrapper.widget() is window.current_page()


def test_cashier_sees_only_permitted_pages(
    qtbot: object, container: AppContainer, admin: object
) -> None:
    actor = cashier(container, cast(Actor, admin))
    container.actor = actor
    main = MainWindow(container)
    assert hasattr(qtbot, "addWidget")
    qtbot.addWidget(main)  # type: ignore[attr-defined]
    keys = set(main.available_pages())
    assert "pos" in keys
    assert "customers" in keys
    assert "reports" in keys
    # Inventory is readable with the reports permission; its mutating actions stay hidden.
    assert "inventory" in keys
    for hidden in ("users", "settings", "backup", "import", "purchases", "planning"):
        assert hidden not in keys
    main.close()


def test_logout_close_does_not_request_app_exit(
    qtbot: object, container: AppContainer, admin: object
) -> None:
    del admin
    main = MainWindow(container)
    assert hasattr(qtbot, "addWidget")
    qtbot.addWidget(main)  # type: ignore[attr-defined]
    closed: list[bool] = []
    main.closed.connect(lambda: closed.append(True))
    main.mark_logging_out()
    main.close()
    assert closed == []


def test_scanner_routes_to_pos_and_does_not_leak(
    qtbot: object, container: AppContainer, admin: object
) -> None:
    actor = cast(Actor, admin)
    product_id = add_product(container, actor, name="أموكسيسيلين", barcode="123456")
    stock_in(container, actor, product_id)
    open_shift(container, actor)

    main = MainWindow(container)
    assert hasattr(qtbot, "addWidget")
    qtbot.addWidget(main)  # type: ignore[attr-defined]
    main.show()
    main.open_page("products")
    products = cast(ProductsPage, main.current_page())
    products.search.setText("")
    products.search.setFocus()

    main.simulate_scan("123456")

    assert main.current_page() is not None
    assert isinstance(main.current_page(), PosPage)
    pos = cast(PosPage, main.current_page())
    assert len(pos.cart.items) == 1
    assert pos.cart.items[0].barcode == "123456"
    assert products.search.text() == ""
    assert pos.scan.text() == ""
    main.close()


def test_settings_save_persists_and_updates_scanner(
    qtbot: object, container: AppContainer, admin: object
) -> None:
    del admin
    main = MainWindow(container)
    assert hasattr(qtbot, "addWidget")
    qtbot.addWidget(main)  # type: ignore[attr-defined]
    main.open_page("settings")
    page = cast(SettingsPage, main.current_page())
    page.name.setText("صيدلية النور")
    page.expiry_days.setValue(45)
    page.duplicate_window.setValue(400)
    page.save_button.click()

    assert container.settings.get_str("pharmacy.name") == "صيدلية النور"
    assert container.settings.get_int("expiry.warning_days") == 45
    assert main.router.assembler.config.duplicate_window_ms == 400
    main.close()


def test_settings_persist_printable_width_and_reject_an_out_of_range_value(
    qtbot: object, container: AppContainer, admin: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pharmadesk.ui import widgets as widgets_module

    del admin
    main = MainWindow(container)
    assert hasattr(qtbot, "addWidget")
    qtbot.addWidget(main)  # type: ignore[attr-defined]
    main.open_page("settings")
    page = cast(SettingsPage, main.current_page())

    page.width_80.setText("72.5")
    page.save_button.click()
    assert container.settings.get_str("receipt.printable_width_80mm") == "72.5"

    warnings: list[str] = []
    monkeypatch.setattr(
        widgets_module, "warning", lambda _parent, _title, text: warnings.append(text)
    )
    page.width_58.setText("99")
    page.save_button.click()

    assert warnings and "58" in warnings[0]
    assert container.settings.get_str("receipt.printable_width_58mm") == ""
    main.close()


def test_all_pages_refresh_with_real_data(
    qtbot: object,
    container: AppContainer,
    admin: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pharmadesk.ui import widgets as widgets_module

    def fail_fast(parent: object, exc: BaseException) -> None:
        raise AssertionError(f"unexpected UI error: {exc}") from exc

    monkeypatch.setattr(widgets_module, "show_exception", fail_fast)

    actor = cast(Actor, admin)
    product_id = add_product(container, actor, barcode="333333", price="30.00")
    stock_in(container, actor, product_id, qty="20", cost="15.00")
    open_shift(container, actor, opening_float="200")
    cash_cart = container.pos.new_cart()
    container.pos.scan(actor, cash_cart, "333333", Quantity("2"))
    container.sales.post_sale(actor, cash_cart, payment_type="cash", tendered=Money("100"))
    customer_id = add_customer(container, actor)
    credit_cart = container.pos.new_cart()
    container.pos.scan(actor, credit_cart, "333333", Quantity("1"))
    container.sales.post_sale(
        actor,
        credit_cart,
        payment_type="credit",
        customer_id=customer_id,
        down_payment=Money("10"),
    )
    container.cash.add_expense(actor, category="كهرباء", amount=Money("25"), note="فاتورة")

    main = MainWindow(container)
    assert hasattr(qtbot, "addWidget")
    qtbot.addWidget(main)  # type: ignore[attr-defined]
    main.show()
    for key in main.available_pages():
        main.open_page(key)

    main.open_page("dashboard")
    dashboard = cast(DashboardPage, main.current_page())
    assert dashboard.sales_total.value.text() == "90.00"
    assert dashboard.credit_total.value.text() == "20.00"
    assert dashboard.expenses_total.value.text() == "25.00"
    assert dashboard.customer_debt.value.text() == "20.00"

    main.open_page("reports")
    reports = cast(ReportsPage, main.current_page())
    assert reports._tables["sales"].table.rowCount() == 1
    assert reports._tables["sales"].table.item(0, 6).text() == "90.00"
    # Hidden tabs are loaded on demand; opening the page must not fill 8 tables.
    assert reports._tables["products"].table.rowCount() == 0
    reports.tabs.setCurrentIndex(1)
    assert reports._tables["products"].table.rowCount() == 1
    reports.tabs.setCurrentIndex(2)
    assert reports._tables["financial"].table.rowCount() > 0
    reports.tabs.setCurrentIndex(3)
    assert reports._tables["stock"].table.item(0, 1).text() == "17"
    reports.tabs.setCurrentIndex(6)
    assert reports._tables["expenses"].table.rowCount() == 1
    main.close()


def test_pos_cash_checkout_dialog_posts_sale(
    qtbot: object, container: AppContainer, admin: object
) -> None:
    actor = cast(Actor, admin)
    product_id = add_product(container, actor, barcode="444444", price="25.00")
    stock_in(container, actor, product_id, qty="10", cost="12.00")
    open_shift(container, actor, opening_float="100")

    cart = container.pos.new_cart()
    container.pos.scan(actor, cart, "444444", Quantity("3"))
    dialog = CashCheckoutDialog(container, cart, cart.totals().total)
    assert hasattr(qtbot, "addWidget")
    qtbot.addWidget(dialog)  # type: ignore[attr-defined]
    dialog.tendered.set_money(Money("100"))
    dialog.on_accept()

    assert dialog.checkout is not None
    assert dialog.checkout.total == Money("75")
    assert dialog.checkout.paid_total == Money("75")
    assert dialog.checkout.change_amount == Money("25")
    assert cart.posted_sale_id == dialog.checkout.sale_id
    detail = container.sales.get_sale(dialog.checkout.sale_id, actor=admin)
    assert detail.type == "cash"
    assert detail.lines[0].product_id == product_id
    assert detail.lines[0].qty_units == Quantity("3")


def test_existing_user_can_log_in(qtbot: object, container: AppContainer, admin: object) -> None:
    del admin
    container.logout()
    dialog = LoginDialog(container)
    assert dialog.first_run is False
    assert hasattr(qtbot, "addWidget")
    qtbot.addWidget(dialog)  # type: ignore[attr-defined]
    dialog.username.setText("admin")
    dialog.password.setText("StrongPass1")
    dialog._submit()
    assert dialog.actor is not None
    assert dialog.actor.username == "admin"
    assert container.require_actor().username == "admin"


def test_pos_shows_expiry_banner_and_blocks_expired_checkout(
    window: MainWindow,
    container: AppContainer,
    admin: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    actor = cast(Actor, admin)
    product_id = add_product(container, actor, barcode="777001", price="30.00")
    stock_in(
        container,
        actor,
        product_id,
        qty="5",
        batch_no="UI-EXP",
        expiry_date="2020-01-01",
    )
    open_shift(container, actor)
    window.open_page("pos")
    page = cast(PosPage, window.current_page())
    page._scan_code("777001")

    assert page.expiry_banner.isVisible()
    assert "منتهية الصلاحية" in page.expiry_banner.text()
    assert "لن يسمح النظام بإتمام الدفع" in page.expiry_banner.text()

    from pharmadesk.ui.pages import pos as pos_module

    calls: list[str] = []

    def block(parent: object, title: str, text: str) -> None:
        calls.append(f"{title}|{text}")

    def should_not_open(*args: object, **kwargs: object) -> object:
        raise AssertionError("expired cart must not open the checkout dialog")

    monkeypatch.setattr(pos_module, "warning", block)
    monkeypatch.setattr(pos_module, "CashCheckoutDialog", should_not_open)
    page._checkout_cash()

    assert calls
    assert "منتهية الصلاحية" in calls[0]
    assert "UI-EXP" in calls[0]
    assert "2020-01-01" in calls[0]
    assert "لا يمكن إتمام البيع" in calls[0]


def test_first_run_login_creates_admin(
    qtbot: object, container: AppContainer, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pharmadesk.ui import login as login_module

    monkeypatch.setattr(login_module, "info", lambda *args, **kwargs: None)
    dialog = LoginDialog(container)
    assert hasattr(qtbot, "addWidget")
    qtbot.addWidget(dialog)  # type: ignore[attr-defined]
    dialog.full_name.setText("مدير أول")
    dialog.username.setText("owner")
    dialog.password.setText("StrongPass1")
    dialog.confirm.setText("StrongPass1")
    dialog._submit()
    assert dialog.actor is not None
    assert not container.is_first_run()


def test_cash_summary_labels_new_credit_today(
    qtbot: object, container: AppContainer, admin: object
) -> None:
    actor = cast(Actor, admin)
    open_shift(container, actor, opening_float="200")
    page = CashPage(container)
    assert hasattr(qtbot, "addWidget")
    qtbot.addWidget(page)  # type: ignore[attr-defined]
    page.refresh()
    text = page.summary_label.text()
    assert "آجل جديد اليوم:" in text
    assert "آجل:" not in text
