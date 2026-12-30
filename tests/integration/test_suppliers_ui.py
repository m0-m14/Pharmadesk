"""Phase 6A supplier UI and tri-state sidebar integration tests."""

from __future__ import annotations

import pytest
from PySide6.QtCore import QSize
from PySide6.QtGui import QKeySequence
from PySide6.QtWidgets import QApplication, QDialog
from tests.support import (
    add_product,
    add_supplier,
    open_shift,
    stock_in,
    user_with_role,
)

from pharmadesk.application.errors import ValidationError
from pharmadesk.application.permissions import Actor
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.domain.money import Money
from pharmadesk.ui.main_window import SIDEBAR_WIDTHS, MainWindow
from pharmadesk.ui.pages import suppliers as suppliers_ui
from pharmadesk.ui.pages.suppliers import (
    StatementPanel,
    SupplierAgingDialog,
    SupplierCreditApplyDialog,
    SupplierCreditRefundDialog,
    SupplierPaymentDialog,
    SuppliersPage,
)

RESOLUTIONS = [
    QSize(1366, 768),
    QSize(1536, 864),
    QSize(1920, 1080),
]


def _app(container: object) -> AppContainer:
    assert isinstance(container, AppContainer)
    return container


def _actor(admin: object) -> Actor:
    assert isinstance(admin, Actor)
    return admin


def _seeded_supplier(app: AppContainer, actor: Actor) -> tuple[int, int]:
    supplier_id = add_supplier(app, actor, name="مورد واجهة الاختبار")
    product_id = add_product(app, actor, barcode="901234", price="40.00")
    invoice_id = stock_in(app, actor, product_id, qty="10", cost="10.00", supplier_id=supplier_id)
    return supplier_id, invoice_id


@pytest.fixture()
def window(qtbot: object, container: object, admin: object) -> MainWindow:
    del admin
    app = _app(container)
    main = MainWindow(app)
    assert hasattr(qtbot, "addWidget")
    qtbot.addWidget(main)  # type: ignore[attr-defined]
    main.show()
    # The offscreen desktop is 800px wide, where the sidebar auto-compacts.
    # Resize to a normal desktop so sidebar-mode tests start from expanded.
    main.resize(1366, 768)
    QApplication.processEvents()
    return main


def _wait_for_sidebar(qtbot: object, window: MainWindow, mode: str) -> None:
    target = SIDEBAR_WIDTHS[mode]
    qtbot.waitUntil(  # type: ignore[attr-defined]
        lambda: window.sidebar.width() == target, timeout=4000
    )


def test_sidebar_cycles_expanded_compact_hidden(
    qtbot: object, window: MainWindow, container: object
) -> None:
    app = _app(container)
    assert window.sidebar_mode == "expanded"
    assert window.sidebar.width() == SIDEBAR_WIDTHS["expanded"]
    labels = dict(window._nav_labels)
    assert labels

    window.sidebar_toggle.click()
    _wait_for_sidebar(qtbot, window, "compact")
    assert window.sidebar_mode == "compact"
    assert window.sidebar.width() == SIDEBAR_WIDTHS["compact"]
    assert not window.brand.isVisible()
    assert not window.sidebar_user.isVisible()
    for key, item in window._items.items():
        assert item.text() == ""
        assert item.toolTip() == labels[key]
        assert not item.icon().isNull()
        assert item.toolTip()

    window.sidebar_toggle.click()
    _wait_for_sidebar(qtbot, window, "hidden")
    assert window.sidebar_mode == "hidden"
    assert window.sidebar.width() == SIDEBAR_WIDTHS["hidden"]
    # The toggle must remain reachable while the rail is fully hidden.
    assert window.sidebar_toggle.isVisible()

    window.sidebar_toggle.click()
    _wait_for_sidebar(qtbot, window, "expanded")
    assert window.sidebar_mode == "expanded"
    assert window.sidebar.width() == SIDEBAR_WIDTHS["expanded"]
    for key, item in window._items.items():
        assert item.text() == labels[key]
    assert app.settings.preference("ui.sidebar.mode") == "expanded"


def test_sidebar_shortcut_is_registered(qtbot: object, window: MainWindow) -> None:
    assert window._sidebar_shortcut.key() == QKeySequence("Ctrl+B")
    window._sidebar_shortcut.activated.emit()
    qtbot.wait(20)  # type: ignore[attr-defined]
    assert window.sidebar_mode == "compact"
    window._sidebar_shortcut.activated.emit()
    assert window.sidebar_mode == "hidden"
    window._sidebar_shortcut.activated.emit()
    assert window.sidebar_mode == "expanded"


def test_sidebar_preference_survives_a_new_window(
    qtbot: object, window: MainWindow, container: object
) -> None:
    app = _app(container)
    window._apply_sidebar_mode("compact", animate=False)
    assert app.settings.preference("ui.sidebar.mode") == "compact"
    window.close()
    second = MainWindow(app)
    assert hasattr(qtbot, "addWidget")
    qtbot.addWidget(second)  # type: ignore[attr-defined]
    try:
        assert second.sidebar_mode == "compact"
        assert second.sidebar.width() == SIDEBAR_WIDTHS["compact"]
    finally:
        second.close()


def test_hidden_sidebar_returns_space_to_the_page(qtbot: object, window: MainWindow) -> None:
    window.resize(QSize(1366, 768))
    window.open_page("dashboard")
    qtbot.wait(20)  # type: ignore[attr-defined]
    expanded_width = window.stack.width()

    window._apply_sidebar_mode("hidden", animate=False)
    qtbot.wait(20)  # type: ignore[attr-defined]
    assert window.stack.width() > expanded_width
    assert window.current_page() is not None
    assert window.current_page().width() > 0

    window._apply_sidebar_mode("expanded", animate=False)
    qtbot.wait(20)  # type: ignore[attr-defined]
    assert window.stack.width() == expanded_width


@pytest.mark.parametrize("size", RESOLUTIONS, ids=lambda size: f"{size.width()}x{size.height()}")
def test_sidebar_modes_do_not_clip_at_common_resolutions(
    qtbot: object, window: MainWindow, size: QSize
) -> None:
    window.resize(size)
    window.open_page("suppliers")
    qtbot.wait(30)  # type: ignore[attr-defined]
    for mode in ("expanded", "compact", "hidden", "expanded"):
        window._apply_sidebar_mode(mode, animate=False)
        qtbot.wait(10)  # type: ignore[attr-defined]
        wrapper = window.stack.currentWidget()
        page = window.current_page()
        assert page is not None
        assert wrapper is not None
        assert wrapper.width() > 0
        assert page.width() > 0
        assert page.width() <= wrapper.width() + 4
        assert page.height() > 0


def test_suppliers_page_is_master_detail(
    qtbot: object, window: MainWindow, container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    supplier_id, invoice_id = _seeded_supplier(app, actor)
    window.open_page("suppliers")
    qtbot.wait(30)  # type: ignore[attr-defined]
    page = window.current_page()
    assert isinstance(page, SuppliersPage)
    page.refresh()
    qtbot.wait(20)  # type: ignore[attr-defined]

    assert page.table.rowCount() == 1
    assert page._account is not None
    assert page._account.id == supplier_id
    assert page.stat_balance.value.text() == "100.00"
    assert page.invoices_table.rowCount() == 1
    assert (
        page.invoices_table.item(0, 0).text()
        == app.purchasing.get_invoice(invoice_id, actor=actor).doc_no
    )
    assert page.tabs.count() == 3
    assert page.tabs.tabText(0) == "الفواتير"
    assert page.tabs.tabText(1) == "المدفوعات"
    assert page.tabs.tabText(2) == "كشف الحساب"


def test_payment_dialog_prefills_invoice_and_shows_totals(
    qtbot: object, window: MainWindow, container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    supplier_id, invoice_id = _seeded_supplier(app, actor)
    dialog = SupplierPaymentDialog(
        app, supplier_id, "مورد واجهة الاختبار", window, invoice_id=invoice_id
    )
    assert hasattr(qtbot, "addWidget")
    qtbot.addWidget(dialog)  # type: ignore[attr-defined]
    try:
        assert dialog.table.rowCount() == 1
        assert dialog.amount.money() == Money("100.00")
        assert "المخصص: 100.00" in dialog.summary.text()
        assert dialog.method.count() >= 5
    finally:
        dialog.close()


def test_statement_panel_renders_filters_and_rows(
    qtbot: object, window: MainWindow, container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    supplier_id, _invoice_id = _seeded_supplier(app, actor)
    panel = StatementPanel(app, supplier_id, "مورد واجهة الاختبار", window)
    assert hasattr(qtbot, "addWidget")
    qtbot.addWidget(panel)  # type: ignore[attr-defined]
    try:
        assert panel.table.rowCount() == 2  # opening balance + the invoice
        assert "الرصيد الختامي" in panel.summary.text()
        assert "100.00" in panel.summary.text()
        assert panel.export_button.isVisibleTo(panel)
        assert panel.print_button.isVisibleTo(panel)
    finally:
        panel.close()


def test_aging_dialog_lists_due_buckets(
    qtbot: object, window: MainWindow, container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    _seeded_supplier(app, actor)
    dialog = SupplierAgingDialog(app, window)
    assert hasattr(qtbot, "addWidget")
    qtbot.addWidget(dialog)  # type: ignore[attr-defined]
    try:
        assert dialog.table.rowCount() == 1
        assert "الأساس" in dialog.basis_label.text()
        assert dialog.table.columnCount() == 9
    finally:
        dialog.close()


def test_sidebar_preference_does_not_need_admin_settings(container: object, admin: object) -> None:
    app = _app(container)
    owner = _actor(admin)
    app.settings.set_preference(owner, "ui.sidebar.mode", "compact")
    assert app.settings.preference("ui.sidebar.mode") == "compact"
    # The preference is a UI key, never an admin setting: an unknown UI key fails.
    with pytest.raises(ValidationError):
        app.settings.set_preference(owner, "ui.unknown", "x")


def test_navigation_and_barcode_still_work_with_hidden_sidebar(
    qtbot: object, window: MainWindow, container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    _seeded_supplier(app, actor)
    window._apply_sidebar_mode("hidden", animate=False)
    window.open_page("suppliers")
    assert isinstance(window.current_page(), SuppliersPage)
    window.open_page("pos")
    QApplication.processEvents()
    assert window.active_key() == "pos"
    # A simulated wedge scan reaches the POS page exactly as before.
    window.simulate_scan("901234")
    qtbot.wait(20)  # type: ignore[attr-defined]
    assert window.active_key() == "pos"


def test_every_page_opens_with_compact_sidebar(qtbot: object, window: MainWindow) -> None:
    window.resize(QSize(1366, 768))
    window._apply_sidebar_mode("compact", animate=False)
    assert window.sidebar_mode == "compact"
    for key in window.available_pages():
        window.open_page(key)
        assert window.active_key() == key
        assert window.current_page() is not None
    assert len(window._items) == len(window.available_pages())


def test_sidebar_toggle_tooltips_are_arabic(window: MainWindow) -> None:
    assert "Ctrl+B" in window.sidebar_toggle.toolTip()
    window._apply_sidebar_mode("compact", animate=False)
    assert "قائمة" in window.sidebar_toggle.toolTip()
    window._apply_sidebar_mode("hidden", animate=False)
    assert "مخفية" in window.sidebar_toggle.toolTip()
    for item in window._items.values():
        assert item.toolTip()
        assert any("\u0600" <= char <= "\u06ff" for char in item.toolTip())


def test_supplier_page_buttons_respect_permissions(
    qtbot: object, window: MainWindow, container: object, admin: object
) -> None:
    app = _app(container)
    owner = _actor(admin)
    _seeded_supplier(app, owner)
    app.actor = owner
    window.open_page("suppliers")
    page = window.current_page()
    assert isinstance(page, SuppliersPage)
    assert page.pay_button.isVisible()
    assert page.add_button.isVisible()


def _credit_supplier(app: AppContainer, actor: Actor) -> tuple[int, int, int]:
    supplier_id = add_supplier(app, actor, name="مورد رصيد واجهة")
    product_id = add_product(app, actor, barcode="902345", price="40.00")
    first = stock_in(
        app,
        actor,
        product_id,
        qty="10",
        cost="10.00",
        supplier_id=supplier_id,
        batch_no="UI-CREDIT-1",
    )
    second = stock_in(
        app,
        actor,
        product_id,
        qty="10",
        cost="10.00",
        supplier_id=supplier_id,
        batch_no="UI-CREDIT-2",
    )
    app.purchasing.pay_supplier(
        actor,
        supplier_id=supplier_id,
        amount=Money("150.00"),
        method="transfer",
        manual_allocations=[(first, Money("100.00"))],
    )
    return supplier_id, first, second


def test_suppliers_page_shows_available_credit(
    qtbot: object, window: MainWindow, container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    supplier_id, _first, _second = _credit_supplier(app, actor)
    window.open_page("suppliers")
    page = window.current_page()
    assert isinstance(page, SuppliersPage)
    assert page._account is not None and page._account.id == supplier_id
    assert page.stat_credit.value.text() == "50.00"
    assert page._account.available_credit == Money("50.00")
    assert page.apply_credit_button.isVisible()
    assert page.refund_credit_button.isVisible()


def test_suppliers_page_hides_credit_buttons_when_no_credit(
    qtbot: object, window: MainWindow, container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    _seeded_supplier(app, actor)
    window.open_page("suppliers")
    page = window.current_page()
    assert isinstance(page, SuppliersPage)
    assert page.stat_credit.value.text() == "0.00"
    assert not page.apply_credit_button.isVisible()
    assert not page.refund_credit_button.isVisible()


def test_suppliers_page_gates_refund_without_cash_permission(
    qtbot: object, window: MainWindow, container: object, admin: object
) -> None:
    app = _app(container)
    owner = _actor(admin)
    _credit_supplier(app, owner)
    accountant = user_with_role(app, owner, username="ui-credit-accountant", role_code="ACCOUNTANT")
    app.actor = accountant
    window.open_page("suppliers")
    page = window.current_page()
    assert isinstance(page, SuppliersPage)
    page.refresh()
    assert page.stat_credit.value.text() == "50.00"
    assert page.apply_credit_button.isVisible()
    assert not page.refund_credit_button.isVisible()


def test_credit_apply_dialog_suggests_limited_amount_and_posts(
    qtbot: object, window: MainWindow, container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    supplier_id, _first, second = _credit_supplier(app, actor)
    dialog = SupplierCreditApplyDialog(app, supplier_id, "مورد رصيد واجهة", Money("50.00"), window)
    qtbot.addWidget(dialog)  # type: ignore[attr-defined]
    try:
        assert dialog.invoice.count() == 1
        assert dialog.invoice.currentData() == second
        assert dialog.amount.money() == Money("50.00")
        dialog.on_accept()
        assert dialog.result() == QDialog.DialogCode.Accepted
    finally:
        dialog.close()
    account = app.purchasing.supplier_account(supplier_id, actor=actor)
    assert account.available_credit == Money.zero()
    invoice = app.purchasing.get_invoice(second, actor=actor)
    assert invoice.paid_total == Money("50.00")
    assert invoice.due_total == Money("50.00")


def test_credit_refund_dialog_posts_and_statement_filters_credit_refund(
    qtbot: object,
    window: MainWindow,
    container: object,
    admin: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _app(container)
    actor = _actor(admin)
    supplier_id, _first, _second = _credit_supplier(app, actor)
    shift_id = open_shift(app, actor)
    monkeypatch.setattr(suppliers_ui, "confirm", lambda *args, **kwargs: True)
    dialog = SupplierCreditRefundDialog(app, supplier_id, "مورد رصيد واجهة", Money("50.00"), window)
    qtbot.addWidget(dialog)  # type: ignore[attr-defined]
    try:
        assert dialog.amount.money() == Money("50.00")
        dialog.amount.set_money(Money("20.00"))
        dialog.reference.setText("REF-UI")
        dialog.on_accept()
        assert dialog.result() == QDialog.DialogCode.Accepted
    finally:
        dialog.close()
    account = app.purchasing.supplier_account(supplier_id, actor=actor)
    assert account.available_credit == Money("30.00")
    assert account.balance == Money("70.00")
    movements = [
        row
        for row in app.cash.list_movements(actor=actor, shift_id=shift_id)
        if row.category == "supplier_credit_refund"
    ]
    assert len(movements) == 1
    assert movements[0].amount == Money("20.00")

    panel = StatementPanel(app, supplier_id, "مورد رصيد واجهة", window)
    qtbot.addWidget(panel)  # type: ignore[attr-defined]
    try:
        index = panel.entry_type.findData("credit_refund")
        assert index >= 0
        panel.entry_type.setCurrentIndex(index)
        panel.refresh()
        assert panel.table.rowCount() == 2
        labels = [panel.table.item(row, 1).text() for row in range(panel.table.rowCount())]
        assert "استرداد رصيد دائن" in labels
        refund_row = labels.index("استرداد رصيد دائن")
        assert panel.table.item(refund_row, 3).text() == "20.00"
    finally:
        panel.close()
