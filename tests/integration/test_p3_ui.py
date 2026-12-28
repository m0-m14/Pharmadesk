"""Part 3 UI: split tenders, tax controls, tender labels and cash summary."""

from __future__ import annotations

from PySide6.QtWidgets import QDialog, QLabel
from tests.support import add_customer, add_product, open_shift, stock_in

from pharmadesk.application.dto import PaymentInput
from pharmadesk.application.permissions import Actor
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.domain.formatting import (
    payment_text,
    receipt_method_text,
    refund_mode_text,
)
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.ui.pages.cash import CashPage
from pharmadesk.ui.pages.pos import CashCheckoutDialog, CreditCheckoutDialog
from pharmadesk.ui.pages.products import ProductDialog
from pharmadesk.ui.pages.returns import ReturnDialog, SaleDetailDialog
from pharmadesk.ui.pages.settings import SettingsPage


def _app(container: object) -> AppContainer:
    assert isinstance(container, AppContainer)
    return container


def _actor(admin: object) -> Actor:
    assert isinstance(admin, Actor)
    return admin


def _add_widget(qtbot: object, widget: object) -> None:
    assert hasattr(qtbot, "addWidget")
    qtbot.addWidget(widget)  # type: ignore[attr-defined]


def _cart(app: AppContainer, actor: Actor, barcode: str, quantity: str = "1"):
    cart = app.pos.new_cart()
    app.pos.scan(actor, cart, barcode, Quantity(quantity))
    return cart


def test_cash_checkout_dialog_splits_tenders_previews_change_and_posts(
    qtbot: object, container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="940001", price="100.00")
    stock_in(app, actor, product_id, qty="10", cost="40.00")
    shift_id = open_shift(app, actor, opening_float="200.00")
    cart = _cart(app, actor, "940001", "2")

    dialog = CashCheckoutDialog(app, cart, cart.totals().total)
    _add_widget(qtbot, dialog)
    assert [dialog.method.itemData(index) for index in range(dialog.method.count())] == [
        "cash",
        "card",
        "wallet",
        "instapay",
    ]
    assert [dialog.method.itemText(index) for index in range(dialog.method.count())] == [
        "نقدي",
        "بطاقة",
        "محفظة إلكترونية",
        "إنستاباي",
    ]
    assert dialog.tendered.money() == Money("200.00")
    assert dialog.paid_label.text() == "المدفوع: 200.00 | المتبقي: 0.00"
    assert dialog.change.text() == "0.00"

    dialog.method.setCurrentIndex(dialog.method.findData("card"))
    dialog.tendered.set_money(Money("50.00"))
    dialog.reference.setText("CARD-P3")
    dialog.add_tender_button.click()
    assert [(p.method, p.amount, p.reference) for p in dialog.extra_tenders] == [
        ("card", Money("50.00"), "CARD-P3")
    ]
    assert dialog.tenders_table.rowCount() == 1
    assert dialog.tenders_table.item(0, 0).text() == "بطاقة"  # type: ignore[union-attr]
    assert dialog.tenders_table.item(0, 1).text() == "50.00"  # type: ignore[union-attr]
    assert dialog.tenders_table.item(0, 2).text() == "CARD-P3"  # type: ignore[union-attr]
    assert dialog.reference.text() == ""
    assert dialog.tendered.money() == Money("150.00")

    dialog.method.setCurrentIndex(dialog.method.findData("wallet"))
    dialog.tendered.set_money(Money("30.00"))
    dialog.reference.setText("WALLET-P3")
    # Preview reflects the added rows plus the amount currently typed.
    assert dialog.paid_label.text() == "المدفوع: 80.00 | المتبقي: 120.00"
    dialog.add_tender_button.click()
    assert dialog.tendered.money() == Money("120.00")
    assert dialog.paid_label.text() == "المدفوع: 200.00 | المتبقي: 0.00"

    dialog.remove_tender_button.click()
    assert [p.method for p in dialog.extra_tenders] == ["card"]
    assert dialog.tenders_table.rowCount() == 1
    assert dialog.tendered.money() == Money("150.00")
    assert dialog.paid_label.text() == "المدفوع: 200.00 | المتبقي: 0.00"

    dialog.add_tender("wallet", Money("30.00"), "WALLET-P3")
    dialog.method.setCurrentIndex(dialog.method.findData("instapay"))
    dialog.tendered.set_money(Money("60.00"))
    dialog.reference.setText("IP-P3")
    dialog.add_tender_button.click()
    assert dialog.tendered.money() == Money("60.00")
    assert dialog.paid_label.text() == "المدفوع: 200.00 | المتبقي: 0.00"

    dialog.method.setCurrentIndex(dialog.method.findData("cash"))
    dialog.tendered.set_money(Money("80.00"))
    assert dialog.paid_label.text() == "المدفوع: 220.00 | المتبقي: 0.00"
    assert dialog.change.text() == "20.00"

    dialog.on_accept()
    assert dialog.result() == QDialog.DialogCode.Accepted
    assert dialog.checkout is not None
    assert dialog.checkout.total == Money("200.00")
    assert dialog.checkout.paid_total == Money("200.00")
    assert dialog.checkout.due_total == Money.zero()
    assert dialog.checkout.change_amount == Money("20.00")

    detail = app.sales.get_sale(dialog.checkout.sale_id, actor=actor)
    assert detail.payments == (
        ("card", Money("50.00")),
        ("wallet", Money("30.00")),
        ("instapay", Money("60.00")),
        ("cash", Money("60.00")),
    )
    movements = app.cash.list_movements(actor=actor, shift_id=shift_id)
    sale_movements = [row for row in movements if row.category == "sale"]
    assert [(row.direction, row.amount) for row in sale_movements] == [("in", Money("60.00"))]


def test_credit_checkout_dialog_keeps_down_payment_alias_and_supports_splits(
    qtbot: object, container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="940002", price="100.00")
    stock_in(app, actor, product_id, qty="10", cost="40.00")
    open_shift(app, actor, opening_float="200.00")
    customer_id = add_customer(app, actor, credit_limit="1000")

    legacy = CreditCheckoutDialog(app, _cart(app, actor, "940002"), customer_id)
    _add_widget(qtbot, legacy)
    assert legacy.down_payment is legacy.tendered
    legacy.down_payment.set_money(Money("25.00"))
    legacy.on_accept()
    assert legacy.result() == QDialog.DialogCode.Accepted
    assert legacy.checkout is not None
    assert legacy.checkout.paid_total == Money("25.00")
    assert legacy.checkout.due_total == Money("75.00")
    detail = app.sales.get_sale(legacy.checkout.sale_id, actor=actor)
    assert detail.payments == (("cash", Money("25.00")),)

    split = CreditCheckoutDialog(app, _cart(app, actor, "940002"), customer_id)
    _add_widget(qtbot, split)
    split.add_tender("card", Money("30.00"), "CARD-C")
    assert split.tenders_table.rowCount() == 1
    assert split.tenders_table.item(0, 0).text() == "بطاقة"  # type: ignore[union-attr]
    split.tendered.set_money(Money("20.00"))
    assert split.paid_label.text() == "المدفوع: 50.00 | المتبقي: 50.00"
    assert split.change.text() == "0.00"
    split.on_accept()
    assert split.result() == QDialog.DialogCode.Accepted
    assert split.checkout is not None
    assert split.checkout.paid_total == Money("50.00")
    assert split.checkout.due_total == Money("50.00")
    split_detail = app.sales.get_sale(split.checkout.sale_id, actor=actor)
    assert split_detail.type == "credit"
    assert split_detail.payment_status == "partial"
    assert split_detail.payments == (("card", Money("30.00")), ("cash", Money("20.00")))


def test_settings_page_saves_tax_rate_and_receipt_visibility_controls(
    qtbot: object, container: object, admin: object
) -> None:
    app = _app(container)
    page = SettingsPage(app)
    _add_widget(qtbot, page)
    assert page.tax_rate.minimum() == 0
    assert page.tax_rate.maximum() == 10000
    assert page.tax_rate.value() == 0
    assert page.show_tax.isChecked() is True
    assert page.show_discount.isChecked() is True

    page.tax_rate.setValue(1400)
    page.show_tax.setChecked(False)
    page.show_discount.setChecked(False)
    page.save_button.click()

    assert app.settings.get_int("tax.rate_bp") == 1400
    assert app.settings.get_bool("receipt.show_tax") is False
    assert app.settings.get_bool("receipt.show_discount") is False

    reloaded = SettingsPage(app)
    _add_widget(qtbot, reloaded)
    assert reloaded.tax_rate.value() == 1400
    assert reloaded.show_tax.isChecked() is False
    assert reloaded.show_discount.isChecked() is False


def test_product_dialog_exposes_tax_category_combo_for_create_and_edit(
    qtbot: object, container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    dialog = ProductDialog(app)
    _add_widget(qtbot, dialog)
    assert [
        dialog.tax_category.itemData(index) for index in range(dialog.tax_category.count())
    ] == ["exempt", "inclusive", "exclusive"]
    assert dialog.tax_category.currentData() == "exempt"

    dialog.name_ar.setText("دواء ضريبي واجهة")
    dialog.base_unit.setText("قرص")
    dialog.unit_name.setText("علبة")
    dialog.price.set_money(Money("114.00"))
    dialog.tax_category.setCurrentIndex(dialog.tax_category.findData("exclusive"))
    dialog.on_accept()
    assert dialog.product_id is not None
    detail = app.catalog.get_product(dialog.product_id, actor=actor)
    assert detail.tax_category == "exclusive"
    rows = app.catalog.search_products(actor=actor, text="دواء ضريبي واجهة")
    assert rows and rows[0].tax_category == "exclusive"

    edit = ProductDialog(app, detail=detail)
    _add_widget(qtbot, edit)
    assert edit.tax_category.currentData() == "exclusive"
    edit.tax_category.setCurrentIndex(edit.tax_category.findData("inclusive"))
    edit.on_accept()
    updated = app.catalog.get_product(detail.id, actor=actor)
    assert updated.tax_category == "inclusive"


def test_returns_ui_defaults_to_original_and_shows_tax_and_tender_labels(
    qtbot: object, container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(
        app,
        actor,
        barcode="940003",
        price="100.00",
        tax_category="exclusive",
    )
    stock_in(app, actor, product_id, qty="10", cost="40.00")
    open_shift(app, actor, opening_float="500.00")
    app.settings.update(actor, {"tax.rate_bp": 1400})

    cart = app.pos.new_cart()
    app.pos.scan(actor, cart, "940003", Quantity("2"))
    app.pos.set_invoice_discount(actor, cart, Money("10.00"))
    sale = app.sales.post_sale(
        actor,
        cart,
        payment_type="cash",
        payments=[
            PaymentInput("cash", Money("100.00")),
            PaymentInput("card", Money("118.00"), "CARD-R-UI"),
        ],
    )
    detail = app.sales.get_sale(sale.sale_id, actor=actor)

    return_dialog = ReturnDialog(app, detail)
    _add_widget(qtbot, return_dialog)
    modes = [
        return_dialog.refund_mode.itemData(index)
        for index in range(return_dialog.refund_mode.count())
    ]
    assert modes == ["original", "cash", "credit_note"]
    assert return_dialog.refund_mode.currentData() == "original"
    assert "الأصلية" in return_dialog.refund_mode.itemText(0)
    return_dialog.quantity.setText("1")
    return_dialog.reason.setText("مرتجع من واجهة P3")
    return_dialog.on_accept()
    assert return_dialog.result() == QDialog.DialogCode.Accepted

    rows = app.sales.list_sale_returns(actor=actor, sale_id=sale.sale_id)
    assert len(rows) == 1
    assert rows[0].refund_mode == "original"
    assert rows[0].total == Money("109.00")
    assert rows[0].tax_total == Money("14.00")
    assert rows[0].refund_amount == Money("109.00")

    refreshed = app.sales.get_sale(sale.sale_id, actor=actor)
    detail_dialog = SaleDetailDialog(app, refreshed)
    _add_widget(qtbot, detail_dialog)
    label_texts = "\n".join(
        label.text() for label in detail_dialog.findChildren(QLabel) if label.text()
    )
    assert "الوعاء الضريبي: 200.00" in label_texts
    assert "الضريبة: 28.00" in label_texts
    assert "المدفوعات: نقدي: 100.00، بطاقة: 118.00" in label_texts
    assert (
        detail_dialog.returns_table.item(0, 3).text()  # type: ignore[union-attr]
        == "إرجاع بنفس وسيلة الدفع الأصلية"
    )
    headers = [
        detail_dialog.returns_table.horizontalHeaderItem(index).text()  # type: ignore[union-attr]
        for index in range(detail_dialog.returns_table.columnCount())
    ]
    assert "المسترد نقدًا" in headers
    assert detail_dialog.returns_tax_label.text() == "الضريبة المستردة ضمن المرتجعات: 14.00"


def test_cash_summary_shows_tender_breakdown_with_arabic_method_labels(
    qtbot: object, container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="940004", price="100.00")
    stock_in(app, actor, product_id, qty="10", cost="40.00")
    open_shift(app, actor, opening_float="200.00")
    cart = _cart(app, actor, "940004")
    app.sales.post_sale(
        actor,
        cart,
        payment_type="cash",
        payments=[
            PaymentInput("cash", Money("40.00")),
            PaymentInput("card", Money("35.00"), "CARD-CASH"),
            PaymentInput("wallet", Money("25.00"), "WALLET-CASH"),
        ],
    )

    page = CashPage(app)
    _add_widget(qtbot, page)
    page.refresh()
    text = page.summary_label.text()
    assert "المتوقع: 240.00" in text
    assert "المبيعات: 100.00 (1 فاتورة)" in text
    assert "آجل جديد اليوم: 0.00" in text
    assert "حسب وسيلة الدفع: نقدي: 40.00 | بطاقة: 35.00 | محفظة إلكترونية: 25.00" in text
    assert "card:" not in text
    assert "wallet:" not in text


def test_tender_and_refund_labels_use_receipt_mapping_not_sale_type() -> None:
    assert receipt_method_text("cash") == "نقدي"
    assert receipt_method_text("card") == "بطاقة"
    assert receipt_method_text("wallet") == "محفظة إلكترونية"
    assert receipt_method_text("instapay") == "إنستاباي"
    assert payment_text("cash") == "نقدي"
    assert payment_text("credit") == "آجل"
    assert payment_text("card") == "card"
    assert refund_mode_text("original") == "إرجاع بنفس وسيلة الدفع الأصلية"
    assert refund_mode_text("cash") == "استرداد نقدي"
    assert refund_mode_text("credit_note") == "إشعار دائن"
