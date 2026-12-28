"""P1 return reversal UI: history rows, permission-gated buttons and dialogs."""

from __future__ import annotations

import pytest
from PySide6.QtWidgets import QDialog, QPushButton
from tests.support import add_product, add_supplier, open_shift, stock_in, user_with_role

from pharmadesk.application.dto import ReturnLineInput
from pharmadesk.application.permissions import Actor
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.ui import widgets as widgets_ui
from pharmadesk.ui.pages import purchases as purchases_ui
from pharmadesk.ui.pages import returns as returns_ui
from pharmadesk.ui.pages.purchases import (
    PurchaseDetailDialog,
    PurchaseReturnReversalDialog,
    PurchasesPage,
)
from pharmadesk.ui.pages.returns import (
    ReturnReversalDialog,
    ReturnsPage,
    SaleDetailDialog,
)
from pharmadesk.ui.widgets import select_table_row


def _app(container: object) -> AppContainer:
    assert isinstance(container, AppContainer)
    return container


def _actor(admin: object) -> Actor:
    assert isinstance(admin, Actor)
    return admin


@pytest.fixture(autouse=True)
def _capture_unexpected_ui_errors(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    errors: list[object] = []
    monkeypatch.setattr(
        widgets_ui,
        "show_exception",
        lambda parent, exc: errors.append(exc),
    )
    yield errors
    assert errors == []


def _add_widget(qtbot: object, widget: object) -> None:
    assert hasattr(qtbot, "addWidget")
    qtbot.addWidget(widget)  # type: ignore[attr-defined]


def _seed_sale_return(
    app: AppContainer, actor: Actor, *, barcode: str = "890001"
) -> tuple[int, int, int]:
    product_id = add_product(app, actor, barcode=barcode, price="25.00")
    stock_in(app, actor, product_id, qty="10", cost="10.00", batch_no=f"B-{barcode}")
    open_shift(app, actor, opening_float="500")
    cart = app.pos.new_cart()
    app.pos.scan(actor, cart, barcode, Quantity("4"))
    sale = app.sales.post_sale(actor, cart, payment_type="cash", tendered=Money("500"))
    line_id = app.sales.get_sale(sale.sale_id, actor=actor).lines[0].id
    return_id = app.sales.return_sale(
        actor,
        sale_id=sale.sale_id,
        lines=[ReturnLineInput(sale_item_id=line_id, qty_units=Quantity("1"))],
        refund_mode="cash",
        reason="مرتجع واجهة البيع",
    )
    return product_id, sale.sale_id, return_id


def _seed_purchase_return(
    app: AppContainer, actor: Actor, *, barcode: str = "890101"
) -> tuple[int, int, int]:
    supplier_id = add_supplier(app, actor, name=f"مورد واجهة {barcode}")
    product_id = add_product(app, actor, barcode=barcode, price="30.00")
    invoice_id = stock_in(
        app,
        actor,
        product_id,
        qty="10",
        cost="18.00",
        batch_no=f"B-{barcode}",
        supplier_id=supplier_id,
    )
    line_id = app.purchasing.get_invoice(invoice_id, actor=actor).lines[0].id
    return_id = app.purchasing.create_return(
        actor,
        invoice_id=invoice_id,
        lines=[(line_id, Quantity("4"))],
        reason="مرتجع واجهة الشراء",
    )
    return invoice_id, return_id, product_id


def test_sale_detail_dialog_shows_return_history_and_admin_reverse_button(
    qtbot: object, container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    _product_id, sale_id, return_id = _seed_sale_return(app, actor)
    detail = app.sales.get_sale(sale_id, actor=actor)
    dialog = SaleDetailDialog(app, detail)
    _add_widget(qtbot, dialog)

    assert dialog.returns_table.columnCount() == 8
    headers = [
        dialog.returns_table.horizontalHeaderItem(index).text()  # type: ignore[union-attr]
        for index in range(dialog.returns_table.columnCount())
    ]
    assert headers == [
        "رقم المرتجع",
        "التاريخ",
        "الإجمالي",
        "طريقة التسوية",
        "المسترد نقدًا",
        "الحالة",
        "السبب / سبب العكس",
        "إجراء",
    ]
    assert dialog.returns_table.rowCount() == 1
    row = dialog.return_rows[0]
    assert row.id == return_id
    assert dialog.returns_table.item(0, 0).text() == row.doc_no  # type: ignore[union-attr]
    assert dialog.returns_table.item(0, 1).text() == row.business_date  # type: ignore[union-attr]
    assert dialog.returns_table.item(0, 2).text() == "25.00"  # type: ignore[union-attr]
    assert dialog.returns_table.item(0, 3).text() == "استرداد نقدي"  # type: ignore[union-attr]
    assert dialog.returns_table.item(0, 4).text() == "25.00"  # type: ignore[union-attr]
    assert dialog.returns_table.item(0, 5).text() == "مرحّلة"  # type: ignore[union-attr]
    assert dialog.returns_table.item(0, 6).text() == "مرتجع واجهة البيع"  # type: ignore[union-attr]
    button = dialog.returns_table.cellWidget(0, 7)
    assert isinstance(button, QPushButton)
    assert button.text() == "عكس"
    assert dialog.reversal_buttons == [button]

    app.sales.reverse_sale_return(actor, return_id, reason="عكس من شاشة التفاصيل")
    refreshed = SaleDetailDialog(app, app.sales.get_sale(sale_id, actor=actor))
    _add_widget(qtbot, refreshed)
    assert refreshed.return_rows[0].status == "reversed"
    assert refreshed.returns_table.item(0, 5).text() == "معكوس"  # type: ignore[union-attr]
    assert (
        refreshed.returns_table.item(0, 6).text() == "عكس من شاشة التفاصيل"  # type: ignore[union-attr]
    )
    assert refreshed.returns_table.item(0, 7).text() == "—"  # type: ignore[union-attr]
    assert refreshed.returns_table.cellWidget(0, 7) is None
    assert refreshed.reversal_buttons == []


def test_sale_detail_dialog_hides_reverse_button_for_pharmacist(
    qtbot: object, container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    _product_id, sale_id, _return_id = _seed_sale_return(app, actor, barcode="890002")
    pharmacist = user_with_role(app, actor, username="ui_pharmacist", role_code="PHARMACIST")
    previous = app.actor
    app.actor = pharmacist
    try:
        detail = app.sales.get_sale(sale_id, actor=pharmacist)
        dialog = SaleDetailDialog(app, detail)
        _add_widget(qtbot, dialog)
        assert dialog.returns_table.rowCount() == 1
        assert dialog.returns_table.item(0, 5).text() == "مرحّلة"  # type: ignore[union-attr]
        assert dialog.returns_table.cellWidget(0, 7) is None
        assert dialog.returns_table.item(0, 7).text() == "—"  # type: ignore[union-attr]
        assert dialog.reversal_buttons == []
    finally:
        app.actor = previous


def test_sale_reversal_dialog_validates_reason_confirms_and_calls_service(
    qtbot: object,
    container: object,
    admin: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _app(container)
    actor = _actor(admin)
    _product_id, sale_id, return_id = _seed_sale_return(app, actor, barcode="890003")
    row = app.sales.list_sale_returns(actor=actor, sale_id=sale_id)[0]
    warnings: list[tuple[str, str]] = []
    confirmations: list[tuple[str, str]] = []
    answers = [False, True]

    monkeypatch.setattr(
        returns_ui,
        "warning",
        lambda parent, title, text: warnings.append((title, text)),
    )

    def fake_confirm(parent: object, title: str, text: str) -> bool:
        confirmations.append((title, text))
        return answers.pop(0)

    monkeypatch.setattr(returns_ui, "confirm", fake_confirm)
    dialog = ReturnReversalDialog(app, row)
    _add_widget(qtbot, dialog)

    dialog.on_accept()
    assert len(warnings) == 1
    assert "مطلوب" in warnings[0][1]
    assert dialog.saved is False
    assert app.sales.list_sale_returns(actor=actor, sale_id=sale_id)[0].status == "posted"

    dialog.reason.setText("عكس بسبب خطأ إدخال")
    dialog.on_accept()
    assert len(confirmations) == 1
    assert "تأكيد عكس مرتجع البيع" in confirmations[0][0]
    assert dialog.saved is False
    assert app.sales.list_sale_returns(actor=actor, sale_id=sale_id)[0].status == "posted"

    dialog.on_accept()
    assert len(confirmations) == 2
    assert dialog.saved is True
    assert dialog.result() == QDialog.DialogCode.Accepted
    after = app.sales.list_sale_returns(actor=actor, sale_id=sale_id)[0]
    assert after.id == return_id
    assert after.status == "reversed"
    assert after.reversal_reason == "عكس بسبب خطأ إدخال"


def test_sale_detail_reverse_action_sets_changed_and_reloads_history(
    qtbot: object,
    container: object,
    admin: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _app(container)
    actor = _actor(admin)
    _product_id, sale_id, return_id = _seed_sale_return(app, actor, barcode="890004")
    detail = app.sales.get_sale(sale_id, actor=actor)
    dialog = SaleDetailDialog(app, detail)
    _add_widget(qtbot, dialog)
    monkeypatch.setattr(returns_ui, "confirm", lambda parent, title, text: True)

    def fake_exec(self: ReturnReversalDialog) -> int:
        self.reason.setText("عكس من نافذة التفاصيل")
        self.on_accept()
        if self.saved:
            return int(QDialog.DialogCode.Accepted)
        return int(QDialog.DialogCode.Rejected)

    monkeypatch.setattr(returns_ui.ReturnReversalDialog, "exec", fake_exec)
    assert len(dialog.reversal_buttons) == 1
    dialog.reversal_buttons[0].click()

    assert dialog.changed is True
    assert dialog.return_rows[0].id == return_id
    assert dialog.return_rows[0].status == "reversed"
    assert dialog.returns_table.item(0, 5).text() == "معكوس"  # type: ignore[union-attr]
    assert (
        dialog.returns_table.item(0, 6).text() == "عكس من نافذة التفاصيل"  # type: ignore[union-attr]
    )
    assert dialog.returns_table.cellWidget(0, 7) is None
    assert dialog.reversal_buttons == []
    assert app.sales.list_sale_returns(actor=actor, sale_id=sale_id)[0].status == "reversed"


def test_returns_page_refreshes_after_detail_dialog_reports_a_change(
    qtbot: object,
    container: object,
    admin: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _app(container)
    actor = _actor(admin)
    _seed_sale_return(app, actor, barcode="890005")
    page = ReturnsPage(app)
    _add_widget(qtbot, page)
    page.refresh()
    assert page.table.rowCount() == 1
    select_table_row(page.table, 0)

    class FakeDetailDialog:
        def __init__(self, container: AppContainer, detail: object, parent: object) -> None:
            del container, detail, parent
            self.changed = True

        def exec(self) -> int:
            return int(QDialog.DialogCode.Accepted)

    monkeypatch.setattr(returns_ui, "SaleDetailDialog", FakeDetailDialog)
    refreshes: list[bool] = []
    original_refresh = page.refresh

    def tracked_refresh() -> None:
        refreshes.append(True)
        original_refresh()

    monkeypatch.setattr(page, "refresh", tracked_refresh)
    page._open_detail()
    assert refreshes == [True]


def test_purchase_detail_dialog_shows_return_history_and_admin_reverse_button(
    qtbot: object, container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    invoice_id, return_id, _product_id = _seed_purchase_return(app, actor)
    detail = app.purchasing.get_invoice(invoice_id, actor=actor)
    dialog = PurchaseDetailDialog(app, detail)
    _add_widget(qtbot, dialog)

    assert dialog.returns_table.columnCount() == 6
    headers = [
        dialog.returns_table.horizontalHeaderItem(index).text()  # type: ignore[union-attr]
        for index in range(dialog.returns_table.columnCount())
    ]
    assert headers == [
        "رقم المرتجع",
        "التاريخ",
        "الإجمالي",
        "الحالة",
        "السبب / سبب العكس",
        "إجراء",
    ]
    assert dialog.returns_table.rowCount() == 1
    row = dialog.return_rows[0]
    assert row.id == return_id
    assert dialog.returns_table.item(0, 0).text() == row.doc_no  # type: ignore[union-attr]
    assert dialog.returns_table.item(0, 1).text() == row.business_date  # type: ignore[union-attr]
    assert dialog.returns_table.item(0, 2).text() == "72.00"  # type: ignore[union-attr]
    assert dialog.returns_table.item(0, 3).text() == "مرحّلة"  # type: ignore[union-attr]
    assert dialog.returns_table.item(0, 4).text() == "مرتجع واجهة الشراء"  # type: ignore[union-attr]
    button = dialog.returns_table.cellWidget(0, 5)
    assert isinstance(button, QPushButton)
    assert button.text() == "عكس"
    assert dialog.reversal_buttons == [button]

    app.purchasing.reverse_purchase_return(actor, return_id, reason="عكس من شاشة الشراء")
    refreshed = PurchaseDetailDialog(app, app.purchasing.get_invoice(invoice_id, actor=actor))
    _add_widget(qtbot, refreshed)
    assert refreshed.return_rows[0].status == "reversed"
    assert refreshed.returns_table.item(0, 3).text() == "معكوس"  # type: ignore[union-attr]
    assert (
        refreshed.returns_table.item(0, 4).text() == "عكس من شاشة الشراء"  # type: ignore[union-attr]
    )
    assert refreshed.returns_table.item(0, 5).text() == "—"  # type: ignore[union-attr]
    assert refreshed.returns_table.cellWidget(0, 5) is None
    assert refreshed.reversal_buttons == []


def test_purchase_detail_dialog_hides_reverse_button_for_storekeeper(
    qtbot: object, container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    invoice_id, _return_id, _product_id = _seed_purchase_return(app, actor, barcode="890102")
    storekeeper = user_with_role(app, actor, username="ui_storekeeper", role_code="STOREKEEPER")
    previous = app.actor
    app.actor = storekeeper
    try:
        detail = app.purchasing.get_invoice(invoice_id, actor=storekeeper)
        dialog = PurchaseDetailDialog(app, detail)
        _add_widget(qtbot, dialog)
        assert dialog.returns_table.rowCount() == 1
        assert dialog.returns_table.item(0, 3).text() == "مرحّلة"  # type: ignore[union-attr]
        assert dialog.returns_table.cellWidget(0, 5) is None
        assert dialog.returns_table.item(0, 5).text() == "—"  # type: ignore[union-attr]
        assert dialog.reversal_buttons == []
    finally:
        app.actor = previous


def test_purchase_reversal_dialog_validates_reason_confirms_and_calls_service(
    qtbot: object,
    container: object,
    admin: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _app(container)
    actor = _actor(admin)
    invoice_id, return_id, _product_id = _seed_purchase_return(app, actor, barcode="890103")
    row = app.purchasing.list_purchase_returns(actor=actor, invoice_id=invoice_id)[0]
    warnings: list[tuple[str, str]] = []
    confirmations: list[tuple[str, str]] = []
    answers = [False, True]
    monkeypatch.setattr(
        purchases_ui,
        "warning",
        lambda parent, title, text: warnings.append((title, text)),
    )

    def fake_confirm(parent: object, title: str, text: str) -> bool:
        confirmations.append((title, text))
        return answers.pop(0)

    monkeypatch.setattr(purchases_ui, "confirm", fake_confirm)
    dialog = PurchaseReturnReversalDialog(app, row)
    _add_widget(qtbot, dialog)

    dialog.on_accept()
    assert len(warnings) == 1
    assert "مطلوب" in warnings[0][1]
    assert dialog.saved is False
    assert (
        app.purchasing.list_purchase_returns(actor=actor, invoice_id=invoice_id)[0].status
        == "posted"
    )

    dialog.reason.setText("عكس بسبب خطأ في الكمية")
    dialog.on_accept()
    assert len(confirmations) == 1
    assert "تأكيد عكس مرتجع الشراء" in confirmations[0][0]
    assert dialog.saved is False

    dialog.on_accept()
    assert len(confirmations) == 2
    assert dialog.saved is True
    assert dialog.result() == QDialog.DialogCode.Accepted
    after = app.purchasing.list_purchase_returns(actor=actor, invoice_id=invoice_id)[0]
    assert after.id == return_id
    assert after.status == "reversed"
    assert after.reversal_reason == "عكس بسبب خطأ في الكمية"


def test_purchase_detail_reverse_action_sets_changed_and_reloads_history(
    qtbot: object,
    container: object,
    admin: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _app(container)
    actor = _actor(admin)
    invoice_id, return_id, _product_id = _seed_purchase_return(app, actor, barcode="890104")
    detail = app.purchasing.get_invoice(invoice_id, actor=actor)
    dialog = PurchaseDetailDialog(app, detail)
    _add_widget(qtbot, dialog)
    monkeypatch.setattr(purchases_ui, "confirm", lambda parent, title, text: True)

    def fake_exec(self: PurchaseReturnReversalDialog) -> int:
        self.reason.setText("عكس من نافذة الشراء")
        self.on_accept()
        if self.saved:
            return int(QDialog.DialogCode.Accepted)
        return int(QDialog.DialogCode.Rejected)

    monkeypatch.setattr(purchases_ui.PurchaseReturnReversalDialog, "exec", fake_exec)
    assert len(dialog.reversal_buttons) == 1
    dialog.reversal_buttons[0].click()

    assert dialog.changed is True
    assert dialog.return_rows[0].id == return_id
    assert dialog.return_rows[0].status == "reversed"
    assert dialog.returns_table.item(0, 3).text() == "معكوس"  # type: ignore[union-attr]
    assert dialog.returns_table.item(0, 4).text() == "عكس من نافذة الشراء"  # type: ignore[union-attr]
    assert dialog.returns_table.cellWidget(0, 5) is None
    assert dialog.reversal_buttons == []
    assert (
        app.purchasing.list_purchase_returns(actor=actor, invoice_id=invoice_id)[0].status
        == "reversed"
    )


def test_purchases_page_refreshes_after_detail_dialog_reports_a_change(
    qtbot: object,
    container: object,
    admin: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _app(container)
    actor = _actor(admin)
    _seed_purchase_return(app, actor, barcode="890105")
    page = PurchasesPage(app)
    _add_widget(qtbot, page)
    page.refresh()
    assert page.table.rowCount() == 1
    select_table_row(page.table, 0)

    class FakeDetailDialog:
        def __init__(self, container: AppContainer, detail: object, parent: object) -> None:
            del container, detail, parent
            self.changed = True

        def exec(self) -> int:
            return int(QDialog.DialogCode.Accepted)

    monkeypatch.setattr(purchases_ui, "PurchaseDetailDialog", FakeDetailDialog)
    refreshes: list[bool] = []
    original_refresh = page.refresh

    def tracked_refresh() -> None:
        refreshes.append(True)
        original_refresh()

    monkeypatch.setattr(page, "refresh", tracked_refresh)
    page._details()
    assert refreshes == [True]
