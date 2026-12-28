"""The receipt document is an immutable, formatting-only view of a SaleDetail."""

from __future__ import annotations

from dataclasses import FrozenInstanceError

import pytest

from pharmadesk.application.dto import SaleDetail, SaleLineRow
from pharmadesk.application.printing.paper import PAPER_58MM
from pharmadesk.application.printing.receipt_model import (
    FormattedMoney,
    FormattedQuantity,
    PharmacyInfo,
    ReceiptKind,
    build_receipt_document,
    build_receipt_documents,
)
from pharmadesk.domain.formatting import money_text, qty_text
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity


def _line(**overrides: object) -> SaleLineRow:
    values: dict[str, object] = {
        "id": 1,
        "product_id": 10,
        "product_name": "باراسيتامول 500 مجم أقراص",
        "unit_name": "علبة",
        "qty_units": Quantity("2"),
        "qty_base": Quantity("2"),
        "unit_price": Money("25.00"),
        "line_discount": Money("5.00"),
        "line_tax": Money("0"),
        "line_total": Money("45.00"),
        "unit_cost_wac": Money("10.00"),
        "cost_total": Money("20.00"),
        "returned_base": Quantity.zero(),
    }
    values.update(overrides)
    return SaleLineRow(**values)  # type: ignore[arg-type]


def _detail(**overrides: object) -> SaleDetail:
    values: dict[str, object] = {
        "id": 7,
        "doc_no": "SAL-2026-000007",
        "uid": "sale-uid-7",
        "business_date": "2026-11-18",
        "created_at": "2026-11-18T10:15:00+00:00",
        "customer_id": None,
        "customer_name": "",
        "cashier_name": "مدير النظام",
        "type": "cash",
        "subtotal": Money("50.00"),
        "line_discount_total": Money("5.00"),
        "invoice_discount": Money("0"),
        "tax_total": Money("0"),
        "rounding_adj": Money("0"),
        "total": Money("45.00"),
        "paid_total": Money("45.00"),
        "due_total": Money("0"),
        "payment_status": "paid",
        "status": "posted",
        "notes": "",
        "lines": (_line(),),
        "payments": (("cash", Money("45.00")),),
    }
    values.update(overrides)
    return SaleDetail(**values)  # type: ignore[arg-type]


def test_document_copies_every_boxed_value_and_text_from_the_sale() -> None:
    sale = _detail()
    document = build_receipt_document(
        sale,
        pharmacy=PharmacyInfo(name="صيدلية النور", phone="0222222222", address="القاهرة"),
        footer="شكرًا لتعاملكم معنا",
    )

    assert document.kind is ReceiptKind.SALE
    assert document.is_reprint is False
    assert document.sale_id == sale.id
    assert document.sale_uid == sale.uid
    assert document.doc_no == sale.doc_no
    assert document.sold_at == sale.created_at
    assert document.business_date == sale.business_date
    assert document.payment_type == "cash"
    assert document.payment_type_text == "نقدي"
    assert document.status == "posted"
    assert document.footer == "شكرًا لتعاملكم معنا"
    assert document.item_count == 1
    assert document.has_returns is False

    assert document.totals.subtotal.value == sale.subtotal
    assert document.totals.subtotal.text == money_text(sale.subtotal)
    assert document.totals.line_discount_total.value == sale.line_discount_total
    assert document.totals.invoice_discount.value == sale.invoice_discount
    assert document.totals.tax_total.value == sale.tax_total
    assert document.totals.rounding_adj.value == sale.rounding_adj
    assert document.totals.total.value == sale.total
    assert document.totals.total.text == "45.00"
    assert document.totals.paid_total.value == sale.paid_total
    assert document.totals.due_total.value == sale.due_total
    assert document.totals.change_amount is None

    line = document.lines[0]
    assert line.line_id == sale.lines[0].id
    assert line.product_id == sale.lines[0].product_id
    assert line.product_name == sale.lines[0].product_name
    assert line.unit_name == sale.lines[0].unit_name
    assert line.quantity.value == sale.lines[0].qty_units
    assert line.quantity.text == qty_text(sale.lines[0].qty_units)
    assert line.unit_price.value == sale.lines[0].unit_price
    assert line.unit_price.text == "25.0000"
    assert line.discount.value == sale.lines[0].line_discount
    assert line.line_total.value == sale.lines[0].line_total
    assert line.line_total.text == "45.00"


def test_money_and_quantity_text_follow_the_shared_formatters() -> None:
    sale = _detail(
        lines=(
            _line(
                product_name="Amoxicillin 500mg",
                qty_units=Quantity("1.500"),
                unit_price=Money("1234.5"),
                line_discount=Money("0"),
                line_total=Money("1851.75"),
            ),
        ),
        subtotal=Money("1851.75"),
        line_discount_total=Money("0"),
        total=Money("1851.75"),
        paid_total=Money("1851.75"),
    )

    document = build_receipt_document(sale, pharmacy=PharmacyInfo())

    assert document.lines[0].quantity.text == "1.5"
    assert document.lines[0].unit_price.text == "1,234.5000"
    assert document.lines[0].line_total.text == "1,851.75"
    assert document.totals.total.text == "1,851.75"


def test_missing_customer_and_cashier_become_none_instead_of_empty_strings() -> None:
    document = build_receipt_document(
        _detail(customer_name="  ", cashier_name=""), pharmacy=PharmacyInfo()
    )

    assert document.customer_name is None
    assert document.cashier_name is None


def test_registered_customer_is_preserved() -> None:
    document = build_receipt_document(
        _detail(customer_name="أحمد علي", customer_id=3),
        pharmacy=PharmacyInfo(),
    )

    assert document.customer_name == "أحمد علي"


def test_pharmacy_identity_defaults_to_empty_and_reports_legal_data_presence() -> None:
    blank = PharmacyInfo()
    assert blank.name == ""
    assert blank.phone == ""
    assert blank.address == ""
    assert blank.has_legal_identity is False

    with_license = PharmacyInfo(license_no="LIC-1")
    assert with_license.has_legal_identity is True


def test_change_uses_the_stored_sale_value_or_an_explicit_override() -> None:
    unrecorded = _detail()
    stored = _detail(change_amount=Money("5.00"))

    missing = build_receipt_document(unrecorded, pharmacy=PharmacyInfo())
    reprint = build_receipt_document(stored, pharmacy=PharmacyInfo())
    immediate = build_receipt_document(
        stored,
        pharmacy=PharmacyInfo(),
        change_amount=Money("2.50"),
    )

    assert missing.totals.change_amount is None
    assert reprint.totals.change_amount is not None
    assert reprint.totals.change_amount.value == Money("5.00")
    assert reprint.totals.change_amount.text == "5.00"
    assert immediate.totals.change_amount is not None
    assert immediate.totals.change_amount.value == Money("2.50")
    assert immediate.totals.change_amount.text == "2.50"


def test_tax_rounding_and_discount_flags_follow_stored_values() -> None:
    plain = build_receipt_document(_detail(), pharmacy=PharmacyInfo())
    taxed = build_receipt_document(
        _detail(
            tax_total=Money("2.25"),
            rounding_adj=Money("-0.05"),
            total=Money("47.20"),
        ),
        pharmacy=PharmacyInfo(),
    )

    assert plain.totals.has_discounts is True  # the line carries a 5.00 discount
    assert plain.totals.has_tax is False
    assert plain.totals.has_rounding is False

    assert taxed.totals.has_tax is True
    assert taxed.totals.has_rounding is True
    assert taxed.totals.tax_total.text == "2.25"
    assert taxed.totals.rounding_adj.text == "-0.05"


def test_credit_sale_keeps_paid_and_due_without_recalculation() -> None:
    sale = _detail(
        type="credit",
        customer_id=9,
        customer_name="مريم حسن",
        total=Money("200.00"),
        paid_total=Money("50.00"),
        due_total=Money("150.00"),
        payment_status="partial",
        subtotal=Money("200.00"),
        line_discount_total=Money("0"),
        lines=(_line(line_discount=Money("0"), line_total=Money("200.00")),),
    )

    document = build_receipt_document(sale, pharmacy=PharmacyInfo())

    assert document.is_credit is True
    assert document.payment_type_text == "آجل"
    assert document.totals.paid_total.value == Money("50.00")
    assert document.totals.due_total.value == Money("150.00")


def test_partially_returned_sale_is_represented_from_returned_quantities() -> None:
    sale = _detail(
        lines=(_line(returned_base=Quantity("1")), _line(id=2, product_id=11)),
        total=Money("45.00"),
    )

    document = build_receipt_document(sale, pharmacy=PharmacyInfo())

    assert document.has_returns is True
    assert document.lines[0].is_returned is True
    assert document.lines[0].returned_quantity_base == Quantity("1")
    assert document.lines[1].is_returned is False


def test_document_is_frozen_and_lines_are_a_tuple() -> None:
    document = build_receipt_document(_detail(), pharmacy=PharmacyInfo())

    assert isinstance(document.lines, tuple)
    with pytest.raises(FrozenInstanceError):
        document.doc_no = "CHANGED"  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        document.lines[0].product_name = "CHANGED"  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        document.totals.total = Money("0")  # type: ignore[misc]


def test_reprint_returns_a_new_document_and_leaves_the_original_alone() -> None:
    original = build_receipt_document(_detail(), pharmacy=PharmacyInfo())

    reprint = original.as_reprint()

    assert reprint is not original
    assert reprint.kind is ReceiptKind.REPRINT
    assert reprint.is_reprint is True
    assert reprint.doc_no == original.doc_no
    assert original.kind is ReceiptKind.SALE
    assert original.is_reprint is False


def test_paper_and_footer_are_stored_without_change() -> None:
    document = build_receipt_document(
        _detail(),
        pharmacy=PharmacyInfo(name="صيدلية"),
        footer="تذييل",
        paper=PAPER_58MM,
    )

    assert document.paper is PAPER_58MM
    assert document.footer == "تذييل"


def test_bulk_builder_uses_one_shared_context() -> None:
    documents = build_receipt_documents(
        [_detail(), _detail(id=8, doc_no="SAL-2026-000008")],
        pharmacy=PharmacyInfo(name="صيدلية"),
        footer="تذييل",
        paper=PAPER_58MM,
    )

    assert len(documents) == 2
    assert {document.doc_no for document in documents} == {
        "SAL-2026-000007",
        "SAL-2026-000008",
    }
    assert all(document.paper is PAPER_58MM for document in documents)


def test_formatted_value_objects_reject_wrong_types() -> None:
    with pytest.raises(TypeError):
        FormattedMoney(value="45.00", text="45.00")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        FormattedMoney(value=Money("45.00"), text=45)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        FormattedQuantity(value="2", text="2")  # type: ignore[arg-type]


def test_builder_rejects_a_non_sale_detail() -> None:
    with pytest.raises(TypeError):
        build_receipt_document(object(), pharmacy=PharmacyInfo())  # type: ignore[arg-type]
