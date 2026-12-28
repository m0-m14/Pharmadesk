"""Immutable receipt data built from a persisted sale.

The single source of truth is :class:`~pharmadesk.application.dto.SaleDetail`,
the snapshot returned by ``SalesService.get_sale``.  Nothing is recomputed
here: every amount and quantity is copied from the sale together with the text
produced by the shared formatters, so a later HTML/PDF renderer only has to lay
out values it receives.

This module is deliberately free of Qt, HTML, JavaScript and database access.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import Protocol

from pharmadesk.application.dto import SaleDetail, SaleLineRow
from pharmadesk.application.printing.paper import DEFAULT_PAPER, PaperSpec
from pharmadesk.domain.formatting import (
    money_text,
    payment_text,
    qty_text,
    unit_money_text,
)
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity


class ReceiptKind(StrEnum):
    """Why the document was produced."""

    SALE = "sale"
    REPRINT = "reprint"


@dataclass(frozen=True, slots=True)
class FormattedMoney:
    """An exact amount paired with its final display text."""

    value: Money
    text: str

    def __post_init__(self) -> None:
        if not isinstance(self.value, Money):
            raise TypeError("FormattedMoney.value must be a Money")
        if not isinstance(self.text, str):
            raise TypeError("FormattedMoney.text must be a string")


@dataclass(frozen=True, slots=True)
class FormattedQuantity:
    """An exact quantity paired with its final display text."""

    value: Quantity
    text: str

    def __post_init__(self) -> None:
        if not isinstance(self.value, Quantity):
            raise TypeError("FormattedQuantity.value must be a Quantity")
        if not isinstance(self.text, str):
            raise TypeError("FormattedQuantity.text must be a string")


class SettingsReader(Protocol):
    """The read-only slice of ``SettingsService`` this module needs."""

    def get_str(self, key: str, default: str = "") -> str: ...
    def get_bool(self, key: str, default: bool = False) -> bool: ...


@dataclass(frozen=True, slots=True)
class PharmacyInfo:
    """Pharmacy identity exactly as configured; missing values stay empty."""

    name: str = ""
    phone: str = ""
    address: str = ""
    license_no: str = ""
    cr_no: str = ""
    tax_id: str = ""

    @classmethod
    def from_settings(cls, settings: SettingsReader) -> PharmacyInfo:
        return cls(
            name=settings.get_str("pharmacy.name"),
            phone=settings.get_str("pharmacy.phone"),
            address=settings.get_str("pharmacy.address"),
            license_no=settings.get_str("pharmacy.license_no"),
            cr_no=settings.get_str("pharmacy.cr_no"),
            tax_id=settings.get_str("pharmacy.tax_id"),
        )

    @property
    def has_legal_identity(self) -> bool:
        return bool(self.license_no.strip() or self.cr_no.strip() or self.tax_id.strip())


@dataclass(frozen=True, slots=True)
class ReceiptLine:
    """One sold line, with the values stored on the sale snapshot."""

    line_id: int
    product_id: int
    product_name: str
    unit_name: str
    quantity: FormattedQuantity
    unit_price: FormattedMoney
    discount: FormattedMoney
    tax: FormattedMoney
    line_total: FormattedMoney
    returned_quantity_base: Quantity

    @property
    def is_returned(self) -> bool:
        return self.returned_quantity_base > Quantity.zero()


@dataclass(frozen=True, slots=True)
class ReceiptTotals:
    """Invoice totals copied verbatim from the sale; never recalculated."""

    subtotal: FormattedMoney
    line_discount_total: FormattedMoney
    invoice_discount: FormattedMoney
    tax_total: FormattedMoney
    rounding_adj: FormattedMoney
    total: FormattedMoney
    paid_total: FormattedMoney
    due_total: FormattedMoney
    # ``None`` means "the source does not record it", not zero.
    change_amount: FormattedMoney | None = None

    @property
    def has_discounts(self) -> bool:
        return (
            self.line_discount_total.value > Money.zero()
            or self.invoice_discount.value > Money.zero()
        )

    @property
    def has_tax(self) -> bool:
        return not self.tax_total.value.is_zero()

    @property
    def has_rounding(self) -> bool:
        return not self.rounding_adj.value.is_zero()


@dataclass(frozen=True, slots=True)
class ReceiptDocument:
    """The complete printable snapshot of one sale."""

    kind: ReceiptKind
    sale_id: int
    sale_uid: str
    doc_no: str
    sold_at: str
    business_date: str
    pharmacy: PharmacyInfo
    customer_name: str | None
    cashier_name: str | None
    payment_type: str
    payment_type_text: str
    status: str
    notes: str
    lines: tuple[ReceiptLine, ...]
    totals: ReceiptTotals
    footer: str
    paper: PaperSpec
    show_tax: bool = True
    show_discount: bool = True

    @property
    def is_reprint(self) -> bool:
        return self.kind is ReceiptKind.REPRINT

    @property
    def item_count(self) -> int:
        return len(self.lines)

    @property
    def has_returns(self) -> bool:
        return any(line.is_returned for line in self.lines)

    @property
    def is_credit(self) -> bool:
        return self.payment_type == "credit"

    def as_reprint(self) -> ReceiptDocument:
        """Return the same document marked as a reprint."""
        return replace(self, kind=ReceiptKind.REPRINT)


def _money(value: Money) -> FormattedMoney:
    return FormattedMoney(value=value, text=money_text(value))


def _unit_money(value: Money) -> FormattedMoney:
    return FormattedMoney(value=value, text=unit_money_text(value))


def _quantity(value: Quantity) -> FormattedQuantity:
    return FormattedQuantity(value=value, text=qty_text(value))


def _optional_text(value: str) -> str | None:
    cleaned = value.strip()
    return cleaned or None


def _line(row: SaleLineRow) -> ReceiptLine:
    return ReceiptLine(
        line_id=row.id,
        product_id=row.product_id,
        product_name=row.product_name,
        unit_name=row.unit_name,
        quantity=_quantity(row.qty_units),
        unit_price=_unit_money(row.unit_price),
        discount=_money(row.line_discount),
        tax=_money(row.line_tax),
        line_total=_money(row.line_total),
        returned_quantity_base=row.returned_base,
    )


def build_receipt_document(
    sale: SaleDetail,
    *,
    pharmacy: PharmacyInfo,
    footer: str = "",
    paper: PaperSpec = DEFAULT_PAPER,
    kind: ReceiptKind = ReceiptKind.SALE,
    change_amount: Money | None = None,
    show_tax: bool = True,
    show_discount: bool = True,
) -> ReceiptDocument:
    """Convert a persisted sale into the single object a renderer consumes.

    ``change_amount`` overrides the stored value for the immediate checkout
    path, which may pass the change from ``CheckoutResult.change_amount``.
    When it is omitted, the value recorded on ``SaleDetail.change_amount``
    (the incoming payment's stored change) is used, so a reprint reproduces
    the recorded change instead of inventing a number.  ``None`` on both means
    the source does not record a change at all.
    """
    if not isinstance(sale, SaleDetail):
        raise TypeError("sale must be a SaleDetail")

    recorded_change = sale.change_amount if change_amount is None else change_amount
    lines: tuple[ReceiptLine, ...] = tuple(_line(row) for row in sale.lines)
    totals = ReceiptTotals(
        subtotal=_money(sale.subtotal),
        line_discount_total=_money(sale.line_discount_total),
        invoice_discount=_money(sale.invoice_discount),
        tax_total=_money(sale.tax_total),
        rounding_adj=_money(sale.rounding_adj),
        total=_money(sale.total),
        paid_total=_money(sale.paid_total),
        due_total=_money(sale.due_total),
        change_amount=None if recorded_change is None else _money(recorded_change),
    )
    return ReceiptDocument(
        kind=kind,
        sale_id=sale.id,
        sale_uid=sale.uid,
        doc_no=sale.doc_no,
        sold_at=sale.created_at,
        business_date=sale.business_date,
        pharmacy=pharmacy,
        customer_name=_optional_text(sale.customer_name),
        cashier_name=_optional_text(sale.cashier_name),
        payment_type=sale.type,
        payment_type_text=payment_text(sale.type),
        status=sale.status,
        notes=sale.notes,
        lines=lines,
        totals=totals,
        footer=footer,
        paper=paper,
        show_tax=show_tax,
        show_discount=show_discount,
    )


def build_receipt_documents(
    sales: Sequence[SaleDetail],
    *,
    pharmacy: PharmacyInfo,
    footer: str = "",
    paper: PaperSpec = DEFAULT_PAPER,
    kind: ReceiptKind = ReceiptKind.SALE,
) -> tuple[ReceiptDocument, ...]:
    """Build several documents with the same printer context."""
    return tuple(
        build_receipt_document(
            sale,
            pharmacy=pharmacy,
            footer=footer,
            paper=paper,
            kind=kind,
        )
        for sale in sales
    )


__all__ = [
    "FormattedMoney",
    "FormattedQuantity",
    "PharmacyInfo",
    "ReceiptDocument",
    "ReceiptKind",
    "ReceiptLine",
    "ReceiptTotals",
    "SettingsReader",
    "build_receipt_document",
    "build_receipt_documents",
]
