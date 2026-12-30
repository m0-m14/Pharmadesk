"""Accounts receivable: credit sales, limits, collections, statements and UI."""

from __future__ import annotations

from urllib.parse import parse_qs, urlparse

import pytest
from PySide6.QtWidgets import QApplication
from tests.support import (
    add_customer,
    add_product,
    cashier,
    open_shift,
    stock_in,
    user_with_role,
)

from pharmadesk.application.customer_service import whatsapp_url
from pharmadesk.application.dto import ReturnLineInput
from pharmadesk.application.errors import ValidationError
from pharmadesk.application.permissions import CUSTOMERS_CREDIT_LIMIT, Actor
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.infrastructure.persistence.models import AuditLog
from pharmadesk.ui.pages import customers as customers_module
from pharmadesk.ui.pages.customers import (
    CollectDialog,
    CustomerDialog,
    CustomersPage,
    CustomerStatementDialog,
)
from pharmadesk.ui.pages.pos import CreditCheckoutDialog, PosPage


def _app(container: object) -> AppContainer:
    assert isinstance(container, AppContainer)
    return container


def _actor(admin: object) -> Actor:
    assert isinstance(admin, Actor)
    return admin


def _cart(app: AppContainer, actor: Actor, barcode: str, quantity: str = "1"):
    cart = app.pos.new_cart()
    app.pos.scan(actor, cart, barcode, Quantity(quantity))
    return cart


def _audit_action(app: AppContainer, audit_log_id: int | None) -> str:
    assert audit_log_id is not None
    with app.db.read() as session:
        entry = session.get(AuditLog, audit_log_id)
        assert entry is not None
        return entry.action


def test_credit_sale_payment_and_return_create_linked_credit_transactions(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="950001", price="100.00")
    stock_in(app, actor, product_id, qty="10", cost="40.00")
    open_shift(app, actor, opening_float="500.00")
    customer_id = app.customers.create_customer(
        actor,
        name="عميل حركة الائتمان",
        phone="01123456789",
        credit_limit=Money("1000.00"),
        opening_balance=Money("50.00"),
    )
    cart = _cart(app, actor, "950001", "2")
    sale = app.sales.post_sale(
        actor,
        cart,
        payment_type="credit",
        customer_id=customer_id,
        notes="فاتورة آجلة",
    )
    app.customers.collect_payment(
        actor,
        customer_id=customer_id,
        amount=Money("100.00"),
        method="cash",
        notes="سداد جزئي",
    )
    line_id = app.sales.get_sale(sale.sale_id, actor=actor).lines[0].id
    app.sales.return_sale(
        actor,
        sale_id=sale.sale_id,
        lines=[
            ReturnLineInput(
                sale_item_id=line_id,
                qty_units=Quantity("1"),
                disposition="restock",
                inspection_reference="INSP-AR-1",
            )
        ],
        refund_mode="cash",
        reason="مرتجع من فاتورة آجلة",
    )

    customer = app.customers.get_customer(customer_id, actor=actor)
    assert customer.balance == Money("50.00")
    transactions = app.customers.list_credit_transactions(customer_id, actor=actor)
    assert [row.transaction_type for row in transactions] == [
        "opening",
        "credit_sale",
        "payment",
        "credit_return",
    ]
    assert [row.debit for row in transactions] == [
        Money("50.00"),
        Money("200.00"),
        Money.zero(),
        Money.zero(),
    ]
    assert [row.credit for row in transactions] == [
        Money.zero(),
        Money.zero(),
        Money("100.00"),
        Money("100.00"),
    ]
    assert [row.balance_after for row in transactions] == [
        Money("50.00"),
        Money("250.00"),
        Money("150.00"),
        Money("50.00"),
    ]
    assert [row.ref_type for row in transactions] == [
        "opening",
        "sale",
        "customer_payment",
        "sale_return",
    ]
    assert all(row.user_name == actor.full_name for row in transactions)
    assert [_audit_action(app, row.audit_log_id) for row in transactions] == [
        "customer.create",
        "sale.post",
        "credit.collect",
        "sale.return",
    ]
    valid, detail = app.audit.verify(actor)
    assert valid is True, detail


def test_credit_limit_blocks_with_clear_warning_and_allows_manager_override_with_reason(
    container: object, admin: object
) -> None:
    app = _app(container)
    admin_actor = _actor(admin)
    product_id = add_product(app, admin_actor, barcode="950002", price="150.00")
    stock_in(app, admin_actor, product_id, qty="10", cost="60.00")
    open_shift(app, admin_actor, opening_float="100.00")
    customer_id = add_customer(
        app,
        admin_actor,
        name="عميل حد الائتمان",
        credit_limit="100.00",
    )
    cashier_actor = cashier(app, admin_actor)

    with pytest.raises(ValidationError) as blocked:
        app.sales.post_sale(
            cashier_actor,
            _cart(app, cashier_actor, "950002"),
            payment_type="credit",
            customer_id=customer_id,
        )
    message = str(blocked.value)
    assert "تتجاوز حد الائتمان" in message
    assert "الرصيد الحالي: 0.00" in message
    assert "حد الائتمان: 100.00" in message
    assert "المستحق بعد الفاتورة: 150.00" in message
    assert "صلاحية" in message

    with pytest.raises(ValidationError):
        app.sales.post_sale(
            admin_actor,
            _cart(app, admin_actor, "950002"),
            payment_type="credit",
            customer_id=customer_id,
        )
    assert app.customers.get_customer(customer_id, actor=admin_actor).balance == Money.zero()
    assert app.customers.list_credit_transactions(customer_id, actor=admin_actor) == []

    sale = app.sales.post_sale(
        admin_actor,
        _cart(app, admin_actor, "950002"),
        payment_type="credit",
        customer_id=customer_id,
        override_reason="عميل موثوق وموافقة المدير",
    )
    assert sale.due_total == Money("150.00")
    assert app.customers.get_customer(customer_id, actor=admin_actor).balance == Money("150.00")
    transactions = app.customers.list_credit_transactions(customer_id, actor=admin_actor)
    assert len(transactions) == 1
    assert transactions[0].transaction_type == "credit_sale"
    assert transactions[0].balance_after == Money("150.00")


def test_zero_credit_limit_means_unlimited(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="950003", price="200.00")
    stock_in(app, actor, product_id, qty="10", cost="80.00")
    open_shift(app, actor, opening_float="100.00")
    customer_id = app.customers.create_customer(
        actor,
        name="عميل بلا حد آجل",
        credit_limit=Money("0"),
    )
    assert app.customers.get_customer(customer_id, actor=actor).credit_limit is None
    sale = app.sales.post_sale(
        actor,
        _cart(app, actor, "950003", "2"),
        payment_type="credit",
        customer_id=customer_id,
    )
    assert sale.due_total == Money("400.00")
    app.customers.update_customer(
        actor,
        customer_id,
        name="عميل بلا حد آجل",
        phone="01000000000",
        address="",
        credit_limit=Money("0"),
        is_active=True,
    )
    assert app.customers.get_customer(customer_id, actor=actor).credit_limit is None


def test_collection_reduces_debt_and_records_cash_and_payment_transaction(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="950004", price="100.00")
    stock_in(app, actor, product_id, qty="10", cost="40.00")
    shift_id = open_shift(app, actor, opening_float="100.00")
    customer_id = add_customer(app, actor, name="عميل سداد", credit_limit="1000.00")
    app.sales.post_sale(
        actor,
        _cart(app, actor, "950004", "5"),
        payment_type="credit",
        customer_id=customer_id,
    )
    app.customers.collect_payment(
        actor,
        customer_id=customer_id,
        amount=Money("200.00"),
        method="cash",
        notes="سداد نقدي",
    )
    assert app.customers.get_customer(customer_id, actor=actor).balance == Money("300.00")
    assert app.sales.expected_cash_for_shift(shift_id, actor=actor) == Money("300.00")
    movements = app.cash.list_movements(actor=actor, shift_id=shift_id)
    collections = [row for row in movements if row.category == "customer_collection"]
    assert [(row.direction, row.amount) for row in collections] == [
        ("in", Money("200.00"))
    ]
    app.customers.collect_payment(
        actor,
        customer_id=customer_id,
        amount=Money("50.00"),
        method="card",
        notes="سداد بطاقة",
    )
    assert app.customers.get_customer(customer_id, actor=actor).balance == Money("250.00")
    assert app.sales.expected_cash_for_shift(shift_id, actor=actor) == Money("300.00")
    transactions = app.customers.list_credit_transactions(customer_id, actor=actor)
    payment_rows = [row for row in transactions if row.transaction_type == "payment"]
    assert [(row.credit, row.balance_after, row.ref_type) for row in payment_rows] == [
        (Money("200.00"), Money("300.00"), "customer_payment"),
        (Money("50.00"), Money("250.00"), "customer_payment"),
    ]
    assert all(_audit_action(app, row.audit_log_id) == "credit.collect" for row in payment_rows)


def test_statement_message_and_whatsapp_url_include_required_totals(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    app.settings.update(actor, {"pharmacy.name": "صيدلية النور"})
    product_id = add_product(app, actor, barcode="950005", price="50.00")
    stock_in(app, actor, product_id, qty="10", cost="20.00")
    open_shift(app, actor, opening_float="100.00")
    customer_id = app.customers.create_customer(
        actor,
        name="عميل كشف الحساب",
        phone="01123456789",
        credit_limit=Money("1000.00"),
        opening_balance=Money("100.00"),
    )
    cart = _cart(app, actor, "950005", "3")
    app.sales.post_sale(
        actor,
        cart,
        payment_type="credit",
        customer_id=customer_id,
    )
    app.customers.collect_payment(
        actor,
        customer_id=customer_id,
        amount=Money("50.00"),
        method="cash",
    )
    statement = app.customers.statement_summary(customer_id, actor=actor)
    assert statement.pharmacy_name == "صيدلية النور"
    assert statement.customer_name == "عميل كشف الحساب"
    assert statement.total_debit == Money("250.00")
    assert statement.total_payments == Money("50.00")
    assert statement.adjustments == Money.zero()
    assert statement.balance == Money("200.00")
    message = app.customers.statement_message(customer_id, actor=actor)
    assert message.splitlines() == [
        "*صيدلية النور*",
        "كشف حساب العميل: عميل كشف الحساب",
        "إجمالي المسحوبات: 250.00 ج.م",
        "المدفوعات: 50.00 ج.م",
        "الرصيد المتبقي: 200.00 ج.م",
    ]
    url = app.customers.statement_whatsapp_url(customer_id, actor=actor)
    parsed = urlparse(url)
    assert parsed.netloc == "wa.me"
    assert parsed.path == "/201123456789"
    assert parse_qs(parsed.query)["text"] == [message]
    assert whatsapp_url("01123456789", "مرحبا") == (
        "https://wa.me/201123456789?text=%D9%85%D8%B1%D8%AD%D8%A8%D8%A7"
    )
    assert whatsapp_url("00201123456789", "x").startswith("https://wa.me/201123456789?text=")
    assert whatsapp_url("1123456789", "x").startswith("https://wa.me/201123456789?text=")
    assert whatsapp_url("٠١١٢٣٤٥٦٧٨٩", "x").startswith("https://wa.me/201123456789?text=")
    assert whatsapp_url("", "x") == ""


def test_pos_credit_button_requires_customer_and_dialog_warns_with_balances(
    qtbot: object, container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="950006", price="100.00")
    stock_in(app, actor, product_id, qty="10", cost="40.00")
    open_shift(app, actor, opening_float="100.00")
    customer_id = app.customers.create_customer(
        actor,
        name="عميل حد قريب",
        phone="01011112222",
        credit_limit=Money("1000.00"),
        opening_balance=Money("900.00"),
    )
    page = PosPage(app)
    assert hasattr(qtbot, "addWidget")
    qtbot.addWidget(page)  # type: ignore[attr-defined]
    page.show()
    page.refresh()
    assert page.credit_button.text() == "آجل / على الحساب (F9)"
    assert page.credit_button.isEnabled() is False
    assert "اختر عميلًا مسجلًا" in page.customer_hint.text()
    customer_index = page.customer.findData(customer_id)
    assert customer_index >= 0
    page.customer.setCurrentIndex(customer_index)
    assert page.credit_button.isEnabled() is True
    assert "الرصيد المدين الحالي: 900.00" in page.customer_hint.text()
    assert "الحد الأقصى للآجل: 1,000.00" in page.customer_hint.text()
    page.cart = _cart(app, actor, "950006", "2")
    page._after_cart_change()
    assert "تتجاوز حد الائتمان" in page.customer_hint.text()

    dialog = CreditCheckoutDialog(app, page.cart, customer_id)
    qtbot.addWidget(dialog)  # type: ignore[attr-defined]
    dialog.show()
    assert dialog.override_reason.isEnabled() is True
    assert dialog.credit_warning.isVisible() is True
    warning_text = dialog.credit_warning.text()
    assert "الرصيد الحالي: 900.00" in warning_text
    assert "حد الائتمان: 1,000.00" in warning_text
    assert "المستحق بعد الفاتورة: 1,100.00" in warning_text
    dialog.override_reason.setText("موافقة المدير على تجاوز الحد")
    dialog.on_accept()
    assert dialog.checkout is not None
    assert dialog.checkout.due_total == Money("200.00")
    refreshed = app.customers.get_customer(customer_id, actor=actor)
    assert refreshed.balance == Money("1100.00")


def test_cashier_credit_dialog_disables_override_and_explains_block(
    qtbot: object, container: object, admin: object
) -> None:
    app = _app(container)
    admin_actor = _actor(admin)
    product_id = add_product(app, admin_actor, barcode="950007", price="100.00")
    stock_in(app, admin_actor, product_id, qty="10", cost="40.00")
    open_shift(app, admin_actor, opening_float="100.00")
    customer_id = add_customer(
        app,
        admin_actor,
        name="عميل حد الكاشير",
        credit_limit="50.00",
    )
    cashier_actor = cashier(app, admin_actor)
    assert not cashier_actor.can(CUSTOMERS_CREDIT_LIMIT)
    app.login("cashier1", "StrongPass2")
    dialog = CreditCheckoutDialog(app, _cart(app, admin_actor, "950007"), customer_id)
    qtbot.addWidget(dialog)  # type: ignore[attr-defined]
    assert dialog.override_reason.isEnabled() is False
    assert "لا تملك صلاحية تجاوز الحد" in dialog.credit_warning.text()
    assert "المستحق بعد الفاتورة: 100.00" in dialog.credit_warning.text()


def test_customers_page_and_statement_dialog_expose_share_actions(
    qtbot: object, container: object, admin: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _app(container)
    actor = _actor(admin)
    app.settings.update(actor, {"pharmacy.name": "صيدلية كشف"})
    product_id = add_product(app, actor, barcode="950008", price="100.00")
    stock_in(app, actor, product_id, qty="10", cost="40.00")
    open_shift(app, actor, opening_float="100.00")
    customer_id = app.customers.create_customer(
        actor,
        name="عميل واتساب",
        phone="01123456789",
        credit_limit=Money("0"),
    )
    app.sales.post_sale(
        actor,
        _cart(app, actor, "950008", "2"),
        payment_type="credit",
        customer_id=customer_id,
    )
    app.customers.collect_payment(
        actor,
        customer_id=customer_id,
        amount=Money("60.00"),
        method="cash",
    )
    row = app.customers.get_customer(customer_id, actor=actor)
    page = CustomersPage(app)
    qtbot.addWidget(page)  # type: ignore[attr-defined]
    page.refresh()
    assert page.statement_button.text() == "كشف حساب / مشاركة واتساب"
    assert page.collect_button.text() == "تسجيل سداد"

    edit_dialog = CustomerDialog(app, customer=row)
    qtbot.addWidget(edit_dialog)  # type: ignore[attr-defined]
    assert edit_dialog.credit_limit.text() == ""
    assert "0" in edit_dialog.credit_limit.placeholderText()
    assert edit_dialog.current_balance.text() == "140.00"

    collect_dialog = CollectDialog(app, row)
    qtbot.addWidget(collect_dialog)  # type: ignore[attr-defined]
    assert collect_dialog.windowTitle() == "تسجيل سداد"

    statement_dialog = CustomerStatementDialog(app, row)
    qtbot.addWidget(statement_dialog)  # type: ignore[attr-defined]
    assert statement_dialog.statement is not None
    assert statement_dialog.message_edit.toPlainText() == statement_dialog.message
    assert "إجمالي المسحوبات: 200.00 ج.م" in statement_dialog.message
    assert "المدفوعات: 60.00 ج.م" in statement_dialog.message
    assert "الرصيد المتبقي: 140.00 ج.م" in statement_dialog.message
    assert statement_dialog.ledger.rowCount() == 2
    html = statement_dialog._statement_html()
    assert "صيدلية كشف" in html
    assert "عميل واتساب" in html
    assert "140.00" in html

    statement_dialog._copy_message()
    clipboard = QApplication.clipboard()
    assert clipboard is not None
    assert clipboard.text() == statement_dialog.message
    captured: list[str] = []

    class _FakeDesktopServices:
        @staticmethod
        def openUrl(url: object) -> bool:
            captured.append(str(url.toString()))
            return True

    monkeypatch.setattr(customers_module, "QDesktopServices", _FakeDesktopServices)
    statement_dialog._open_whatsapp()
    assert len(captured) == 1
    assert captured[0].startswith("https://wa.me/201123456789?text=")
    assert "تم فتح واتساب" in statement_dialog.status_label.text()


def test_customers_page_hides_collect_for_storekeeper(
    qtbot: object, container: object, admin: object
) -> None:
    app = _app(container)
    _actor(admin)
    user_with_role(app, _actor(admin), username="store1", role_code="STOREKEEPER")
    app.login("store1", "StrongPass2")
    page = CustomersPage(app)
    qtbot.addWidget(page)  # type: ignore[attr-defined]
    assert page.collect_button.isHidden() is True
    assert page.writeoff_button.isHidden() is True
