"""Cashier cart as a pure domain object.

The cart owns quantities, prices, discounts and totals but knows nothing about
Qt, databases or the shift.  The application layer converts a cart into a posted
sale; the UI only renders it and forwards user intent.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

from pharmadesk.domain.errors import DomainError
from pharmadesk.domain.money import Money
from pharmadesk.domain.pricing import (
    InvoiceTotals,
    LineAmounts,
    calculate_invoice,
    calculate_line,
    convert_to_base_quantity,
    tax_rate_from_bp,
)
from pharmadesk.domain.quantity import Quantity


class CartError(DomainError):
    """An invalid cart operation."""


LineKey = tuple[int, int]


@dataclass(slots=True)
class CartItem:
    product_id: int
    unit_id: int
    product_name: str
    unit_name: str
    factor: Quantity
    qty_units: Quantity
    unit_price: Money
    barcode: str = ""
    discount: Money = field(default_factory=Money.zero)
    available_base: Quantity = field(default_factory=Quantity.zero)
    is_prescription: bool = False
    tax_rate: Decimal = Decimal(0)
    tax_category: str = "exempt"
    tax_rate_bp: int = 0

    @property
    def key(self) -> LineKey:
        return (self.product_id, self.unit_id)

    @property
    def qty_base(self) -> Quantity:
        return convert_to_base_quantity(self.qty_units, self.factor)

    def amounts(self) -> LineAmounts:
        rate = tax_rate_from_bp(self.tax_rate_bp) if self.tax_rate_bp else self.tax_rate
        return calculate_line(
            unit_price=self.unit_price,
            quantity=self.qty_units,
            discount=self.discount,
            tax_rate=rate,
            tax_category=self.tax_category,
        )


@dataclass(slots=True)
class Cart:
    """An in-memory sale draft owned by one cashier screen."""

    uid: str
    items: list[CartItem] = field(default_factory=list)
    invoice_discount: Money = field(default_factory=Money.zero)
    notes: str = ""
    posted_sale_id: int | None = None

    def _find(self, key: LineKey) -> CartItem | None:
        for item in self.items:
            if item.key == key:
                return item
        return None

    def item(self, product_id: int, unit_id: int) -> CartItem:
        found = self._find((product_id, unit_id))
        if found is None:
            raise CartError("الصنف غير موجود في الفاتورة")
        return found

    def add(self, item: CartItem, quantity: Quantity | None = None) -> CartItem:
        """Add an item; a repeated barcode of the same unit increases quantity."""
        increment = Quantity("1") if quantity is None else quantity
        if increment <= Quantity.zero():
            raise CartError("الكمية يجب أن تكون أكبر من صفر")
        existing = self._find(item.key)
        if existing is None:
            item.qty_units = increment
            self.items.append(item)
            return item
        existing.qty_units = existing.qty_units + increment
        existing.unit_price = item.unit_price
        existing.available_base = item.available_base
        existing.tax_rate = item.tax_rate
        existing.tax_category = item.tax_category
        existing.tax_rate_bp = item.tax_rate_bp
        return existing

    def set_quantity(self, product_id: int, unit_id: int, quantity: Quantity) -> None:
        if quantity <= Quantity.zero():
            raise CartError("الكمية يجب أن تكون أكبر من صفر")
        item = self.item(product_id, unit_id)
        item.qty_units = quantity

    def set_discount(self, product_id: int, unit_id: int, discount: Money) -> None:
        if discount < Money.zero():
            raise CartError("الخصم لا يكون سالبًا")
        item = self.item(product_id, unit_id)
        if discount > item.amounts().gross:
            raise CartError("الخصم أكبر من قيمة البند")
        item.discount = discount

    def remove(self, product_id: int, unit_id: int) -> None:
        item = self.item(product_id, unit_id)
        self.items.remove(item)

    def set_invoice_discount(self, discount: Money) -> None:
        if discount < Money.zero():
            raise CartError("الخصم لا يكون سالبًا")
        if discount > self.net_before_discount():
            raise CartError("خصم الفاتورة أكبر من صافي البنود")
        self.invoice_discount = discount

    def net_before_discount(self) -> Money:
        return Money.sum([item.amounts().line_total for item in self.items])

    def line_amounts(self) -> list[LineAmounts]:
        return [item.amounts() for item in self.items]

    def totals(self) -> InvoiceTotals:
        return calculate_invoice(self.line_amounts(), invoice_discount=self.invoice_discount)

    def total_base_quantity(self) -> Quantity:
        total = Quantity.zero()
        for item in self.items:
            total = total + item.qty_base
        return total

    def is_empty(self) -> bool:
        return not self.items

    def clear(self) -> None:
        self.items.clear()
        self.invoice_discount = Money.zero()
        self.notes = ""
        self.posted_sale_id = None
