"""Render a :class:`ReceiptDocument` to a self-contained HTML document.

All markup lives in ``templates/``; this module only decides which template
fragments to include and fills them with already-formatted, HTML-escaped text.
It performs no financial arithmetic: every amount is the ``text`` stored on the
document, produced by the shared formatters.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from functools import cache
from importlib import resources

from pharmadesk.application.printing.receipt_model import (
    PharmacyInfo,
    ReceiptDocument,
    ReceiptLine,
)
from pharmadesk.domain.formatting import qty_text
from pharmadesk.domain.money import Money
from pharmadesk.printing.errors import ReceiptRenderError
from pharmadesk.printing.layout import ReceiptLayout, format_mm, layout_for

_TOKEN = re.compile(r"\{\{([A-Z0-9_]+)\}\}")
_TEMPLATE_PACKAGE = "pharmadesk.printing"
_TEMPLATE_FOLDER = "templates"

SALE_TITLE = "فاتورة بيع"
REPRINT_TITLE = "إيصال إعادة طباعة"
REPRINT_BANNER = "نسخة معاد طباعتها — القيم كما وردت في الفاتورة الأصلية"
VOID_BANNER = "فاتورة ملغاة"
NON_TAX_NOTICE = "إيصال بيع غير ضريبي — ليس فاتورة ضريبية أو رسمية"


@dataclass(frozen=True, slots=True)
class RenderedReceiptHtml:
    """Finished markup plus the layout it was built for."""

    html: str
    layout: ReceiptLayout


@cache
def _template(name: str) -> str:
    path = resources.files(_TEMPLATE_PACKAGE).joinpath(_TEMPLATE_FOLDER, name)
    try:
        return path.read_text(encoding="utf-8")
    except (FileNotFoundError, OSError) as exc:  # pragma: no cover - packaging guard
        raise ReceiptRenderError(f"قالب الإيصال غير موجود: {name}") from exc


def read_measure_script() -> str:
    """Return the measurement JavaScript as a standalone string."""
    return _template("measure.js")


def _escape(value: str) -> str:
    return html.escape(value, quote=True)


def _escape_multiline(value: str) -> str:
    return _escape(value).replace("\n", "<br>")


def _fill(template: str, values: dict[str, str]) -> str:
    # Validate the *template* before substitution: a product name or footer
    # that literally contains ``{{TOTAL}}`` is plain user text and must never
    # make the receipt look like an unfilled template.
    missing = sorted({match.group(1) for match in _TOKEN.finditer(template)} - values.keys())
    if missing:
        raise ReceiptRenderError(f"قالب الإيصال يطلب قيمة غير متوفرة: {', '.join(missing)}")

    def replace(match: re.Match[str]) -> str:
        return values[match.group(1)]

    return _TOKEN.sub(replace, template)


def _has_unresolved_tokens(markup: str) -> bool:
    return bool(_TOKEN.search(markup))


def _meta_row(label: str, value: str) -> str:
    return _fill(
        _template("receipt_meta_row.html"),
        {"LABEL": _escape(label), "VALUE": _escape(value)},
    )


def _banner(css_class: str, text: str) -> str:
    return _fill(
        _template("receipt_banner.html"),
        {"BANNER_CLASS": css_class, "BANNER_TEXT": _escape(text)},
    )


def _total_row(label: str, value: str, css_class: str = "") -> str:
    return _fill(
        _template("receipt_total_row.html"),
        {
            "LABEL": _escape(label),
            "VALUE": _escape(value),
            "ROW_CLASS": css_class,
        },
    )


def _note(text: str) -> str:
    return _fill(_template("receipt_note.html"), {"NOTE_TEXT": _escape_multiline(text)})


def _line_row(line: ReceiptLine, *, show_discount: bool = True) -> str:
    returned_note = ""
    if line.is_returned:
        returned_note = f"مرتجع: {qty_text(line.returned_quantity_base)} (وحدة أساسية)"
    return _fill(
        _template("receipt_item_row.html"),
        {
            "PRODUCT_NAME": _escape(line.product_name),
            "UNIT_NAME": _escape(line.unit_name),
            "QUANTITY": _escape(line.quantity.text),
            "UNIT_PRICE": _escape(line.unit_price.text),
            "DISCOUNT": _escape(
                line.discount.text if show_discount and line.discount.value > Money.zero() else "?"
            ),
            "LINE_TOTAL": _escape(line.line_total.text),
            "RETURNED_NOTE": _escape(returned_note),
        },
    )


def _legal_line(pharmacy: PharmacyInfo) -> str:
    parts: list[str] = []
    if pharmacy.license_no.strip():
        parts.append(f"ترخيص: {pharmacy.license_no.strip()}")
    if pharmacy.cr_no.strip():
        parts.append(f"سجل تجاري: {pharmacy.cr_no.strip()}")
    if pharmacy.tax_id.strip():
        parts.append(f"الرقم الضريبي: {pharmacy.tax_id.strip()}")
    return " · ".join(parts)


def _sale_time_text(sold_at: str, utc_offset_minutes: int | None) -> str | None:
    """Local clock time of the recorded sale, never the printing time.

    The stored ``sold_at`` is UTC.  Without an explicit offset the row is
    omitted rather than mislabelled; the business date remains authoritative.
    """
    if utc_offset_minutes is None:
        return None
    try:
        instant = datetime.fromisoformat(sold_at.replace("Z", "+00:00"))
    except ValueError:
        return None
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=UTC)
    local = instant.astimezone(timezone(timedelta(minutes=utc_offset_minutes)))
    return local.strftime("%H:%M")


def _styles(layout: ReceiptLayout) -> str:
    css = _template("receipt.css")
    filled = css.replace("{{CONTENT_WIDTH_MM}}", format_mm(layout.content_width_mm)).replace(
        "{{CONTENT_PADDING_MM}}", format_mm(layout.content_padding_mm)
    )
    # CSS only ever contains template placeholders, never user text, so any
    # remaining token is a real packaging/template defect.
    if _has_unresolved_tokens(filled):
        raise ReceiptRenderError("ملف تنسيق الإيصال يحتوي على رموز غير مستبدلة.")
    return filled


def _totals_rows(document: ReceiptDocument) -> list[str]:
    totals = document.totals
    rows = [_total_row("الإجمالي قبل الخصم", totals.subtotal.text, "muted")]
    if document.show_discount and totals.line_discount_total.value > Money.zero():
        rows.append(_total_row("خصم البنود", totals.line_discount_total.text, "discount"))
    if document.show_discount and totals.invoice_discount.value > Money.zero():
        rows.append(_total_row("خصم الفاتورة", totals.invoice_discount.text, "discount"))
    if document.show_tax and totals.has_tax:
        rows.append(_total_row("الضريبة", totals.tax_total.text, "muted"))
    if totals.has_rounding:
        rows.append(_total_row("التقريب", totals.rounding_adj.text, "muted"))
    rows.append(_total_row("الإجمالي", totals.total.text, "grand"))
    rows.append(_total_row("المدفوع", totals.paid_total.text))
    if totals.due_total.value > Money.zero():
        rows.append(_total_row("المتبقي", totals.due_total.text, "due"))
    if totals.change_amount is not None and totals.change_amount.value > Money.zero():
        rows.append(_total_row("الباقي للعميل", totals.change_amount.text))
    return rows


def render_receipt_html(
    document: ReceiptDocument,
    *,
    layout: ReceiptLayout | None = None,
    utc_offset_minutes: int | None = None,
) -> RenderedReceiptHtml:
    """Build the complete HTML for one receipt document."""
    resolved = layout or layout_for(document.paper)
    if resolved.paper.kind is not document.paper.kind:
        raise ReceiptRenderError("تخطيط الورق لا يطابق ورقة الإيصال.")

    banners: list[str] = []
    if document.is_reprint:
        banners.append(_banner("reprint", REPRINT_BANNER))
    if document.status == "voided":
        banners.append(_banner("void", VOID_BANNER))

    meta: list[str] = [_meta_row("رقم الفاتورة", document.doc_no)]
    meta.append(_meta_row("التاريخ", document.business_date))
    sale_time = _sale_time_text(document.sold_at, utc_offset_minutes)
    if sale_time is not None:
        meta.append(_meta_row("الوقت", sale_time))
    if document.cashier_name:
        meta.append(_meta_row("الكاشير", document.cashier_name))
    if document.customer_name:
        meta.append(_meta_row("العميل", document.customer_name))
    meta.append(_meta_row("نوع الدفع", document.payment_type_text))

    has_line_discounts = document.show_discount and any(
        line.discount.value > Money.zero() for line in document.lines
    )

    notes: list[str] = []
    if document.notes.strip():
        notes.append(_note(f"ملاحظات: {document.notes.strip()}"))

    values = {
        "PAPER_KIND": document.paper.kind.value,
        "PAPER_MODE": resolved.mode,
        "TITLE": _escape(REPRINT_TITLE if document.is_reprint else SALE_TITLE),
        "STYLES": _styles(resolved),
        "PHARMACY_NAME": _escape(document.pharmacy.name.strip()),
        "PHARMACY_ADDRESS": _escape(document.pharmacy.address.strip()),
        "PHARMACY_PHONE": _escape(document.pharmacy.phone.strip()),
        "LEGAL_LINE": _escape(_legal_line(document.pharmacy)),
        "BANNERS": "".join(banners),
        "META_ROWS": "".join(meta),
        "DISCOUNT_CLASS": "has-line-discounts" if has_line_discounts else "no-line-discounts",
        "ITEM_ROWS": "".join(
            _line_row(line, show_discount=document.show_discount) for line in document.lines
        ),
        "TOTAL_ROWS": "".join(_totals_rows(document)),
        "NOTES": "".join(notes),
        "FOOTER": _escape_multiline(
            f"{document.footer.strip()}\n{NON_TAX_NOTICE}"
            if document.footer.strip()
            else NON_TAX_NOTICE
        ),
    }
    markup = _fill(_template("receipt.html"), values)
    return RenderedReceiptHtml(html=markup, layout=resolved)


class ReceiptHtmlRenderer:
    """Small facade so callers can inject the renderer in tests."""

    def render(
        self,
        document: ReceiptDocument,
        *,
        layout: ReceiptLayout | None = None,
        utc_offset_minutes: int | None = None,
    ) -> RenderedReceiptHtml:
        return render_receipt_html(
            document,
            layout=layout,
            utc_offset_minutes=utc_offset_minutes,
        )


__all__ = [
    "NON_TAX_NOTICE",
    "REPRINT_BANNER",
    "REPRINT_TITLE",
    "SALE_TITLE",
    "VOID_BANNER",
    "ReceiptHtmlRenderer",
    "RenderedReceiptHtml",
    "read_measure_script",
    "render_receipt_html",
]
