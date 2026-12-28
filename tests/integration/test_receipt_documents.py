"""Receipt documents built from real persisted sales (no recalculation)."""

from __future__ import annotations

from typing import cast

from tests.support import (
    add_customer,
    add_product,
    add_supplier,
    open_shift,
    stock_in,
)

from pharmadesk.application.dto import ReturnLineInput, SaleDetail
from pharmadesk.application.permissions import Actor
from pharmadesk.application.printing.paper import PAPER_58MM, PAPER_80MM
from pharmadesk.application.printing.receipt_model import (
    PharmacyInfo,
    ReceiptDocument,
    ReceiptKind,
    build_receipt_document,
)
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.domain.cart import Cart
from pharmadesk.domain.formatting import money_text, qty_text, unit_money_text
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity


def _app(container: object) -> AppContainer:
    assert isinstance(container, AppContainer)
    return container


def _actor(admin: object) -> Actor:
    assert isinstance(admin, Actor)
    return admin


def _build(app: AppContainer, sale_id: int, actor: Actor) -> tuple[SaleDetail, ReceiptDocument]:
    detail = app.sales.get_sale(sale_id, actor=actor)
    document = build_receipt_document(
        detail,
        pharmacy=PharmacyInfo.from_settings(app.settings),
        footer=app.settings.get_str("receipt.footer"),
    )
    return detail, document


def _assert_totals_match(document: ReceiptDocument, detail: SaleDetail) -> None:
    pairs = [
        (document.totals.subtotal, detail.subtotal),
        (document.totals.line_discount_total, detail.line_discount_total),
        (document.totals.invoice_discount, detail.invoice_discount),
        (document.totals.tax_total, detail.tax_total),
        (document.totals.rounding_adj, detail.rounding_adj),
        (document.totals.total, detail.total),
        (document.totals.paid_total, detail.paid_total),
        (document.totals.due_total, detail.due_total),
    ]
    for formatted, raw in pairs:
        assert formatted.value == raw
        assert formatted.text == money_text(raw)


def _assert_lines_match(document: ReceiptDocument, detail: SaleDetail) -> None:
    assert len(document.lines) == len(detail.lines)
    for receipt_line, sale_line in zip(document.lines, detail.lines, strict=True):
        assert receipt_line.line_id == sale_line.id
        assert receipt_line.product_id == sale_line.product_id
        assert receipt_line.product_name == sale_line.product_name
        assert receipt_line.unit_name == sale_line.unit_name
        assert receipt_line.quantity.value == sale_line.qty_units
        assert receipt_line.quantity.text == qty_text(sale_line.qty_units)
        assert receipt_line.unit_price.value == sale_line.unit_price
        assert receipt_line.unit_price.text == unit_money_text(sale_line.unit_price)
        assert receipt_line.discount.value == sale_line.line_discount
        assert receipt_line.discount.text == money_text(sale_line.line_discount)
        assert receipt_line.tax.value == sale_line.line_tax
        assert receipt_line.line_total.value == sale_line.line_total
        assert receipt_line.line_total.text == money_text(sale_line.line_total)
        assert receipt_line.returned_quantity_base == sale_line.returned_base


def _scan(app: AppContainer, actor: Actor, cart: Cart, code: str, quantity: str) -> Cart:
    app.pos.scan(actor, cart, code, Quantity(quantity))
    return cart


def test_single_item_cash_sale_matches_the_persisted_invoice(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, name="باراسيتامول 500 مجم", barcode="910001")
    stock_in(app, actor, product_id, qty="10")
    open_shift(app, actor)

    cart = app.pos.new_cart()
    _scan(app, actor, cart, "910001", "2")
    result = app.sales.post_sale(actor, cart, payment_type="cash", tendered=Money("100.00"))

    detail, document = _build(app, result.sale_id, actor)

    assert document.kind is ReceiptKind.SALE
    assert document.doc_no == detail.doc_no
    assert document.sale_id == detail.id
    assert document.sale_uid == detail.uid
    assert document.sold_at == detail.created_at
    assert document.business_date == detail.business_date
    assert document.customer_name is None
    assert document.cashier_name == "مدير النظام"
    assert document.payment_type == "cash"
    assert document.payment_type_text == "نقدي"
    assert document.notes == ""
    assert document.item_count == 1
    assert document.paper is PAPER_80MM
    assert document.totals.total.value == Money("50.00")
    assert document.totals.total.text == "50.00"
    assert document.totals.tax_total.value == Money.zero()
    assert document.totals.rounding_adj.value == Money.zero()
    # The cash change stored on the incoming payment is exposed on the
    # SaleDetail snapshot, so both the immediate receipt and a later reprint
    # show the recorded value without recalculating anything.
    assert detail.change_amount == Money("50.00")
    assert document.totals.change_amount is not None
    assert document.totals.change_amount.value == Money("50.00")
    assert document.totals.change_amount.text == "50.00"

    _assert_totals_match(document, detail)
    _assert_lines_match(document, detail)


def test_multiple_items_with_line_and_invoice_discounts(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    supplier_id = add_supplier(app, actor)
    first = add_product(app, actor, name="أموكسيسيلين 500 مجم", barcode="910002", price="30.00")
    second = add_product(app, actor, name="ديكلوفيناك 50 مجم", barcode="910003", price="15.00")
    stock_in(app, actor, first, qty="10", supplier_id=supplier_id)
    stock_in(app, actor, second, qty="10", supplier_id=supplier_id)
    open_shift(app, actor)

    cart = app.pos.new_cart()
    _scan(app, actor, cart, "910002", "2")
    _scan(app, actor, cart, "910003", "1")
    first_line = next(item for item in cart.items if item.product_id == first)
    app.pos.set_line_discount(actor, cart, first, first_line.unit_id, Money("5.00"))
    app.pos.set_invoice_discount(actor, cart, Money("10.00"))
    result = app.sales.post_sale(actor, cart, payment_type="cash", tendered=Money("100.00"))

    detail, document = _build(app, result.sale_id, actor)

    assert document.item_count == 2
    assert document.totals.line_discount_total.value == Money("5.00")
    assert document.totals.invoice_discount.value == Money("10.00")
    assert document.totals.has_discounts is True
    assert document.totals.total.text == money_text(detail.total)
    assert document.totals.total.value == Money("60.00")

    _assert_totals_match(document, detail)
    _assert_lines_match(document, detail)


def test_credit_sale_with_partial_down_payment(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, name="سيتالوبرام 20 مجم", barcode="910004", price="40.00")
    stock_in(app, actor, product_id, qty="10")
    open_shift(app, actor)
    customer_id = add_customer(app, actor, name="مريم حسن", credit_limit="1000")

    cart = app.pos.new_cart()
    _scan(app, actor, cart, "910004", "2")
    result = app.sales.post_sale(
        actor,
        cart,
        payment_type="credit",
        customer_id=customer_id,
        down_payment=Money("30.00"),
    )

    detail, document = _build(app, result.sale_id, actor)

    assert document.payment_type == "credit"
    assert document.payment_type_text == "آجل"
    assert document.is_credit is True
    assert document.customer_name == "مريم حسن"
    assert document.totals.total.value == Money("80.00")
    assert document.totals.paid_total.value == Money("30.00")
    assert document.totals.due_total.value == Money("50.00")
    assert detail.payment_status == "partial"

    _assert_totals_match(document, detail)
    _assert_lines_match(document, detail)


def test_partial_return_is_visible_on_the_document(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, name="ميترونيدازول 250 مجم", barcode="910005")
    stock_in(app, actor, product_id, qty="10")
    open_shift(app, actor)

    cart = app.pos.new_cart()
    _scan(app, actor, cart, "910005", "4")
    result = app.sales.post_sale(actor, cart, payment_type="cash", tendered=Money("100.00"))
    before = app.sales.get_sale(result.sale_id, actor=actor)

    app.sales.return_sale(
        actor,
        sale_id=result.sale_id,
        lines=[ReturnLineInput(sale_item_id=before.lines[0].id, qty_units=Quantity("1"))],
        refund_mode="cash",
        reason="مرتجع جزئي",
    )

    detail, document = _build(app, result.sale_id, actor)

    assert document.has_returns is True
    assert document.lines[0].is_returned is True
    assert document.lines[0].returned_quantity_base == Quantity("1")
    assert detail.lines[0].returned_base == Quantity("1")
    assert document.status == "posted"
    _assert_totals_match(document, detail)
    _assert_lines_match(document, detail)


def test_optional_pharmacy_fields_stay_empty(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    app.settings.update(
        actor,
        {
            "pharmacy.name": "",
            "pharmacy.phone": "",
            "pharmacy.address": "",
            "pharmacy.license_no": "",
            "pharmacy.tax_id": "",
        },
    )

    pharmacy = PharmacyInfo.from_settings(app.settings)

    assert pharmacy.name == ""
    assert pharmacy.phone == ""
    assert pharmacy.address == ""
    assert pharmacy.license_no == ""
    assert pharmacy.tax_id == ""
    assert pharmacy.has_legal_identity is False


def test_immediate_checkout_change_is_passed_through_only_when_recorded(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, name="لوراتادين 10 مجم", barcode="910006")
    stock_in(app, actor, product_id, qty="10")
    open_shift(app, actor)

    cart = app.pos.new_cart()
    _scan(app, actor, cart, "910006", "1")
    result = app.sales.post_sale(actor, cart, payment_type="cash", tendered=Money("100.00"))
    detail = app.sales.get_sale(result.sale_id, actor=actor)

    immediate = build_receipt_document(
        detail,
        pharmacy=PharmacyInfo.from_settings(app.settings),
        change_amount=result.change_amount,
    )
    reprint = build_receipt_document(
        detail,
        pharmacy=PharmacyInfo.from_settings(app.settings),
    ).as_reprint()

    assert result.change_amount == Money("75.00")
    assert detail.change_amount == Money("75.00")
    assert immediate.totals.change_amount is not None
    assert immediate.totals.change_amount.value == Money("75.00")
    assert immediate.totals.change_amount.text == "75.00"
    assert reprint.totals.change_amount is not None
    assert reprint.totals.change_amount.value == Money("75.00")
    assert reprint.totals.change_amount.text == "75.00"
    assert reprint.is_reprint is True


def test_building_a_document_never_changes_the_saved_sale(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, name="أوميبرازول 20 مجم", barcode="910007")
    stock_in(app, actor, product_id, qty="10")
    open_shift(app, actor)

    cart = app.pos.new_cart()
    _scan(app, actor, cart, "910007", "2")
    result = app.sales.post_sale(actor, cart, payment_type="cash", tendered=Money("100.00"))

    before = app.sales.get_sale(result.sale_id, actor=actor)
    _detail, document = _build(app, result.sale_id, actor)
    after = app.sales.get_sale(result.sale_id, actor=actor)

    assert before == after
    assert document.totals.total.value == before.total
    assert document.paper is PAPER_80MM


def test_fifty_eight_millimetres_spec_is_recorded_on_the_document(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, name="أسبرين 75 مجم", barcode="910008")
    stock_in(app, actor, product_id, qty="10")
    open_shift(app, actor)

    cart = app.pos.new_cart()
    _scan(app, actor, cart, "910008", "1")
    result = app.sales.post_sale(actor, cart, payment_type="cash", tendered=Money("25.00"))
    detail = app.sales.get_sale(result.sale_id, actor=actor)

    document = build_receipt_document(
        detail,
        pharmacy=PharmacyInfo.from_settings(app.settings),
        paper=PAPER_58MM,
    )

    assert document.paper is PAPER_58MM
    assert document.paper.nominal_width_mm == 58
    assert document.paper.printable_width_mm is None
    assert document.paper.is_calibrated is False


def test_cashier_name_comes_from_the_sale_snapshot(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, name="فيتامين د 1000", barcode="910009")
    stock_in(app, actor, product_id, qty="10")
    open_shift(app, actor)

    cart = app.pos.new_cart()
    _scan(app, actor, cart, "910009", "1")
    result = app.sales.post_sale(actor, cart, payment_type="cash", tendered=Money("25.00"))

    detail, document = _build(app, result.sale_id, actor)

    assert cast(str, document.cashier_name) == detail.cashier_name
    assert document.cashier_name == "مدير النظام"
