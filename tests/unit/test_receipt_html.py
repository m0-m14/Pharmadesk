"""HTML rendering: templates, escaping and exact financial text."""

from __future__ import annotations

import re

import pytest

from pharmadesk.application.dto import SaleDetail, SaleLineRow
from pharmadesk.application.printing.paper import (
    PAPER_58MM,
    PAPER_80MM,
    PAPER_A4,
    PaperSpec,
)
from pharmadesk.application.printing.receipt_model import (
    PharmacyInfo,
    ReceiptKind,
    build_receipt_document,
)
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.printing.errors import ReceiptRenderError
from pharmadesk.printing.html import (
    REPRINT_BANNER,
    REPRINT_TITLE,
    SALE_TITLE,
    VOID_BANNER,
    read_measure_script,
    render_receipt_html,
)
from pharmadesk.printing.layout import format_mm, layout_for


def _line(**overrides: object) -> SaleLineRow:
    values: dict[str, object] = {
        "id": 1,
        "product_id": 10,
        "product_name": "باراسيتامول 500 مجم",
        "unit_name": "علبة",
        "qty_units": Quantity("2"),
        "qty_base": Quantity("2"),
        "unit_price": Money("25.00"),
        "line_discount": Money("0"),
        "line_tax": Money("0"),
        "line_total": Money("50.00"),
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
        "line_discount_total": Money("0"),
        "invoice_discount": Money("0"),
        "tax_total": Money("0"),
        "rounding_adj": Money("0"),
        "total": Money("50.00"),
        "paid_total": Money("50.00"),
        "due_total": Money("0"),
        "payment_status": "paid",
        "status": "posted",
        "notes": "",
        "lines": (_line(),),
        "payments": (("cash", Money("50.00")),),
    }
    values.update(overrides)
    return SaleDetail(**values)  # type: ignore[arg-type]


def _render(
    detail: SaleDetail | None = None,
    *,
    paper: PaperSpec = PAPER_80MM,
    kind: ReceiptKind = ReceiptKind.SALE,
    change_amount: Money | None = None,
    footer: str = "شكرًا لتعاملكم معنا",
) -> str:
    document = build_receipt_document(
        detail or _detail(),
        pharmacy=PharmacyInfo(
            name="صيدلية النور",
            phone="0222222222",
            address="القاهرة - مدينة نصر",
            license_no="LIC-77",
            tax_id="TAX-900",
        ),
        footer=footer,
        paper=paper,
        kind=kind,
        change_amount=change_amount,
    )
    return render_receipt_html(document).html


def test_document_is_arabic_rtl_and_has_no_unresolved_placeholders() -> None:
    html = _render()

    assert '<html lang="ar" dir="rtl"' in html
    assert "<title>فاتورة بيع</title>" in html
    assert "{{" not in html
    assert "}}" not in html
    assert '<main id="receipt" class="receipt">' in html


def test_user_text_that_looks_like_template_tokens_is_printed_verbatim() -> None:
    # L-1: a product name or footer is plain text.  A literal ``{{TITLE}}``
    # must never be mistaken for an unfilled template placeholder.
    hostile = "{{TITLE}} {{TOTAL}} < > & \" '"
    html = _render(
        detail=_detail(lines=(_line(product_name=hostile),)),
        footer=hostile,
    )

    assert "{{TITLE}}" in html
    assert "{{TOTAL}}" in html
    assert "&lt;" in html and "&gt;" in html
    assert "&amp;" in html
    assert "&quot;" in html and "&#x27;" in html
    assert "<title>فاتورة بيع</title>" in html
    assert "الإجمالي" in html


@pytest.mark.parametrize(
    ("paper", "expected_width"),
    [
        (PAPER_80MM, "74mm"),
        (PAPER_58MM, "52mm"),
        (PAPER_A4, f"{format_mm(layout_for(PAPER_A4).content_width_mm)}mm"),
    ],
)
def test_each_paper_size_gets_its_own_content_width(paper: PaperSpec, expected_width: str) -> None:
    html = _render(paper=paper)

    assert f'data-paper="{paper.kind.value}"' in html
    assert f"width: {expected_width}" in html


def test_a4_is_rendered_as_a_fixed_page() -> None:
    html = _render(paper=PAPER_A4)

    assert 'data-paper="a4"' in html
    assert 'data-mode="page"' in html
    assert "width: 180mm" in html


def test_pharmacy_identity_and_legal_data_are_shown() -> None:
    html = _render()

    assert "صيدلية النور" in html
    assert "القاهرة - مدينة نصر" in html
    assert "0222222222" in html
    assert "ترخيص: LIC-77" in html
    assert "الرقم الضريبي: TAX-900" in html


def test_missing_customer_omits_the_customer_row_entirely() -> None:
    html = _render()

    assert '<span class="meta-label">العميل</span>' not in html
    assert "العميل" not in html.split("الباقي للعميل")[0]


def test_registered_customer_is_shown() -> None:
    html = _render(_detail(customer_id=3, customer_name="أحمد علي"))

    assert '<span class="meta-label">العميل</span>' in html
    assert "أحمد علي" in html


def test_sale_time_uses_the_supplied_utc_offset() -> None:
    document = build_receipt_document(
        _detail(created_at="2026-11-18T10:15:00+00:00"),
        pharmacy=PharmacyInfo(name="صيدلية"),
    )
    html = render_receipt_html(document, utc_offset_minutes=120).html

    assert '<span class="meta-label">الوقت</span>' in html
    assert ">12:15<" in html
    assert ">10:15<" not in html


def test_sale_time_is_omitted_without_an_offset_instead_of_showing_utc() -> None:
    html = _render(_detail(created_at="2026-11-18T10:15:00+00:00"))

    assert '<span class="meta-label">الوقت</span>' not in html


def test_every_item_and_its_prices_are_rendered() -> None:
    detail = _detail(
        lines=(
            _line(id=1, product_name="أول صنف", line_total=Money("50.00")),
            _line(
                id=2,
                product_id=11,
                product_name="ثاني صنف طويل جدًا مع تفاصيل إضافية",
                qty_units=Quantity("1.5"),
                unit_price=Money("1234.50"),
                line_total=Money("1851.75"),
            ),
        ),
        subtotal=Money("1901.75"),
        total=Money("1901.75"),
        paid_total=Money("1901.75"),
    )

    html = _render(detail)

    assert "أول صنف" in html
    assert "ثاني صنف طويل جدًا مع تفاصيل إضافية" in html
    assert "1.5" in html
    assert "1,234.5000" in html
    assert "1,851.75" in html
    assert html.count('class="item-row"') == 2


def test_html_from_product_customer_notes_and_footer_is_escaped() -> None:
    detail = _detail(
        customer_name='<img src=x onerror="alert(1)">',
        notes="<script>alert('note')</script>",
        lines=(_line(product_name='<script>alert("item")</script>'),),
    )

    html = _render(detail)

    assert "<script>" not in html
    assert "<img src=x" not in html
    assert "&lt;script&gt;alert(&quot;item&quot;)&lt;/script&gt;" in html
    assert "&lt;img src=x onerror=&quot;alert(1)&quot;&gt;" in html
    assert "&lt;script&gt;alert(&#x27;note&#x27;)&lt;/script&gt;" in html


def test_pharmacy_fields_are_escaped_too() -> None:
    document = build_receipt_document(
        _detail(),
        pharmacy=PharmacyInfo(name="<b>صيدلية</b>", address="<i>x</i>"),
        footer="<marquee>footer</marquee>",
    )

    html = render_receipt_html(document).html

    assert "<b>صيدلية</b>" not in html
    assert "&lt;b&gt;صيدلية&lt;/b&gt;" in html
    assert "&lt;i&gt;x&lt;/i&gt;" in html
    assert "&lt;marquee&gt;footer&lt;/marquee&gt;" in html


def test_discounts_tax_rounding_and_paid_values_come_from_the_document() -> None:
    detail = _detail(
        subtotal=Money("100.00"),
        line_discount_total=Money("5.00"),
        invoice_discount=Money("3.00"),
        tax_total=Money("2.25"),
        rounding_adj=Money("-0.05"),
        total=Money("94.20"),
        paid_total=Money("94.20"),
        lines=(_line(line_discount=Money("5.00"), line_total=Money("95.00")),),
    )
    document = build_receipt_document(detail, pharmacy=PharmacyInfo())
    html = render_receipt_html(document).html

    assert '<span class="total-label">خصم البنود</span>' in html
    assert '<span class="total-label">خصم الفاتورة</span>' in html
    assert '<span class="total-label">الضريبة</span>' in html
    assert '<span class="total-label">التقريب</span>' in html
    for value in (
        document.totals.subtotal,
        document.totals.line_discount_total,
        document.totals.invoice_discount,
        document.totals.tax_total,
        document.totals.rounding_adj,
        document.totals.total,
        document.totals.paid_total,
    ):
        assert f'<span class="total-value">{value.text}</span>' in html
    assert "has-line-discounts" in html


def test_zero_discount_columns_are_not_shown() -> None:
    html = _render()

    assert "no-line-discounts" in html
    assert '<th class="col-discount">' in html  # hidden by CSS
    assert '<span class="total-label">خصم البنود</span>' not in html


def test_credit_sale_shows_paid_and_due() -> None:
    detail = _detail(
        type="credit",
        customer_id=9,
        customer_name="مريم حسن",
        subtotal=Money("200.00"),
        total=Money("200.00"),
        paid_total=Money("50.00"),
        due_total=Money("150.00"),
        payment_status="partial",
        lines=(_line(qty_units=Quantity("8"), qty_base=Quantity("8"), line_total=Money("200.00")),),
    )

    html = _render(detail)

    assert "آجل" in html
    assert '<span class="total-label">المدفوع</span>' in html
    assert '<span class="total-value">50.00</span>' in html
    assert '<span class="total-label">المتبقي</span>' in html
    assert '<span class="total-value">150.00</span>' in html


def test_returned_quantities_are_marked_on_the_line() -> None:
    html = _render(_detail(lines=(_line(returned_base=Quantity("1")),)))

    assert "مرتجع: 1 (وحدة أساسية)" in html


def test_cash_change_only_appears_when_it_is_supplied() -> None:
    immediate = _render(change_amount=Money("5.00"))
    reprint = _render()

    assert '<span class="total-label">الباقي للعميل</span>' in immediate
    assert '<span class="total-value">5.00</span>' in immediate
    assert "الباقي للعميل" not in reprint


def test_stored_change_is_shown_on_a_reprint_without_explicit_argument() -> None:
    html = _render(_detail(change_amount=Money("5.00")), kind=ReceiptKind.REPRINT)

    assert "نسخة معاد طباعتها" in html
    assert '<span class="total-label">الباقي للعميل</span>' in html
    assert '<span class="total-value">5.00</span>' in html


def test_reprint_document_gets_its_own_title_and_banner() -> None:
    document = build_receipt_document(
        _detail(), pharmacy=PharmacyInfo(name="صيدلية"), kind=ReceiptKind.REPRINT
    )

    html = render_receipt_html(document).html

    assert f"<title>{REPRINT_TITLE}</title>" in html
    assert REPRINT_BANNER in html
    assert f"<title>{SALE_TITLE}</title>" not in html


def test_voided_sale_is_banner_marked() -> None:
    html = _render(_detail(status="voided"))

    assert VOID_BANNER in html


def test_notes_and_footer_are_rendered_only_when_present() -> None:
    with_notes = _render(_detail(notes="يُحفظ في الثلاجة"))
    without = _render()

    assert "ملاحظات: يُحفظ في الثلاجة" in with_notes
    assert "يُحفظ في الثلاجة" not in without
    assert "شكرًا لتعاملكم معنا" in without


def test_layout_must_match_the_document_paper() -> None:
    document = build_receipt_document(_detail(), pharmacy=PharmacyInfo(), paper=PAPER_80MM)

    with pytest.raises(ReceiptRenderError, match="لا يطابق"):
        render_receipt_html(document, layout=layout_for(PAPER_58MM))


def test_measurement_script_is_geometry_only() -> None:
    script = read_measure_script()

    assert 'getElementById("receipt")' in script
    assert "scrollHeight" in script
    assert "document.fonts" in script
    assert "__pharmadeskMeasureState" in script
    assert "eval(" not in script
    assert not re.search(r"\b(total|price|money|amount|quantity)\b", script, re.IGNORECASE)


def test_receipt_includes_non_tax_notice_and_cr_number() -> None:
    from pharmadesk.printing.html import NON_TAX_NOTICE

    document = build_receipt_document(
        _detail(),
        pharmacy=PharmacyInfo(
            name="صيدلية النور",
            license_no="LIC-77",
            cr_no="CR-5566",
            tax_id="TAX-900",
        ),
        footer="",
    )
    rendered = render_receipt_html(document).html
    assert NON_TAX_NOTICE in rendered
    assert "سجل تجاري: CR-5566" in rendered
