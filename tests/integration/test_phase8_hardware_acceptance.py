"""Phase 8 hardware acceptance: software-side scanner and receipt checks.

No physical USB scanner or receipt printer was available in this environment,
so this module deliberately does not claim a hardware pass.  It verifies the
parts that can be verified without hardware:

* the barcode parser recognises EAN-13, EAN-8, UPC-A, Code 128 and GS1
  DataMatrix payloads and rejects a bad check digit;
* the POS receipt document is a standalone, UTF-8, RTL Arabic HTML document with
  the pharmacy identity, line items and money totals, produced from the
  persisted sale rather than from screen state;

The pilot must still repeat these checks with the customer's real scanner and
printer, on the actual paper width, before commercial launch.
"""

from __future__ import annotations

from typing import cast

import pytest
from tests.support import add_product, make_ean13, open_shift, stock_in

from pharmadesk.application.permissions import Actor
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.domain.barcode import BarcodeError, BarcodeSymbology, parse_barcode
from pharmadesk.domain.money import Money
from pharmadesk.printing.service import PreparedReceipt
from pharmadesk.ui.pages import pos as pos_module
from pharmadesk.ui.pages.pos import PosPage

GS = "\x1d"


def _digits_check_digit(body: str) -> str:
    total = 0
    for index, character in enumerate(reversed(body)):
        total += int(character) * (3 if index % 2 == 0 else 1)
    return str((10 - total % 10) % 10)


def _ean8(body: str) -> str:
    return body + _digits_check_digit(body)


def _upc_a(body: str) -> str:
    return body + _digits_check_digit(body)


def test_all_supported_symbologies_parse_without_hardware() -> None:
    gtin13 = make_ean13("622356789012")
    gs1_raw = f"010{gtin13}1728123110LOT-HW1{GS}21SER-HW1"
    cases = [
        (make_ean13("622100000001"), BarcodeSymbology.EAN13),
        (_ean8("6223000"), BarcodeSymbology.EAN8),
        (_upc_a("62220000001"), BarcodeSymbology.UPCA),
        ("AMOX-SYR-60", BarcodeSymbology.CODE128),
        (gs1_raw, BarcodeSymbology.GS1_DATAMATRIX),
    ]
    for raw, expected in cases:
        parsed = parse_barcode(raw)
        assert parsed.symbology is expected
    parsed_gs1 = parse_barcode(gs1_raw)
    assert parsed_gs1.gtin is not None
    assert len(parsed_gs1.gtin) == 14
    assert parsed_gs1.gtin[1:] == gtin13  # GTIN-14 pads the printed EAN-13 with a zero
    assert parsed_gs1.batch_no == "LOT-HW1"
    assert parsed_gs1.serial == "SER-HW1"
    assert parsed_gs1.expiry_date is not None

    with pytest.raises(BarcodeError):
        parse_barcode("622100000000")  # wrong EAN-13 check digit


def test_receipt_is_a_standalone_rtl_arabic_document(
    qtbot: object, container: AppContainer, admin: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    actor = cast(Actor, admin)
    product_id = add_product(
        container, actor, name="أموكسيسيلين 500 مجم", barcode="710001", price="25.00"
    )
    stock_in(container, actor, product_id, qty="10")
    open_shift(container, actor)

    page = PosPage(container)
    assert hasattr(qtbot, "addWidget")
    qtbot.addWidget(page)  # type: ignore[attr-defined]
    page.show()
    page.refresh()
    page._scan_code("710001")
    result = container.sales.post_sale(
        actor, page.cart, payment_type="cash", tendered=Money("25.00")
    )

    captured: dict[str, PreparedReceipt] = {}

    class FakePreview:
        def __init__(self, prepared: PreparedReceipt, parent: object = None) -> None:
            captured["prepared"] = prepared

        def exec(self) -> int:
            return 0

    monkeypatch.setattr(pos_module, "ReceiptPreviewDialog", FakePreview)
    page._finish_sale(result)

    prepared = captured["prepared"]
    html = prepared.html
    assert prepared.document.doc_no == result.doc_no
    assert prepared.document.sale_id == result.sale_id
    assert prepared.document.totals.total.value == Money("25.00")
    assert "<!DOCTYPE html>" in html
    assert 'lang="ar" dir="rtl"' in html
    assert '<meta charset="utf-8">' in html
    assert "أموكسيسيلين 500 مجم" in html
    assert "فاتورة بيع" in html
    assert "الإجمالي" in html
    assert "25.00" in html
    assert result.doc_no in html
    assert "<script>" not in html
