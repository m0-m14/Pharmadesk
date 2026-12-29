"""Deterministic pricing, tax placeholders and rounding boundaries.

``ROUND_HALF_UP`` is applied at exactly two boundaries: the net of a sale line
and the invoice total.  All intermediate money values remain exact ``Decimal``
values.  Tax rates are supplied by the caller because the Egyptian tax model is
still an open decision (OD-03 / OD-11); the default is zero, never an assumed
rate.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Context, Decimal, localcontext

from pharmadesk.domain.money import MONEY_SCALE, Money
from pharmadesk.domain.quantity import Quantity

_CONTEXT = Context(prec=50, rounding=ROUND_HALF_UP)
TAX_CATEGORIES = ("exempt", "inclusive", "exclusive")
DEFAULT_TAX_CATEGORY = "exempt"


def normalize_tax_category(value: object) -> str:
    """Return a supported tax category; legacy/unknown values are exempt."""
    category = str(value or "").strip().lower()
    return category if category in TAX_CATEGORIES else DEFAULT_TAX_CATEGORY


def tax_rate_from_bp(value: int) -> Decimal:
    """Convert an integer basis-point rate (0..10000) to an exact Decimal."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError("tax rate basis points must be an integer")
    if not 0 <= value <= 10000:
        raise ValueError("tax rate basis points must be between 0 and 10000")
    return Decimal(value) / Decimal(10000)


def multiply_money(amount: Money, factor: Decimal | int | str, *, places: int = 4) -> Money:
    """Return ``amount * factor`` rounded at ``places`` with ROUND_HALF_UP."""
    if isinstance(factor, float):
        raise TypeError("float is forbidden in money paths")
    with localcontext(_CONTEXT):
        raw = amount.amount * Decimal(factor)
    return Money.rounded(raw, places=places)


def divide_money(amount: Money, divisor: Decimal | int | str, *, places: int = 4) -> Money:
    if isinstance(divisor, float):
        raise TypeError("float is forbidden in money paths")
    decimal_divisor = Decimal(divisor)
    if decimal_divisor.is_zero():
        raise ZeroDivisionError("cannot divide money by zero")
    with localcontext(_CONTEXT):
        raw = amount.amount / decimal_divisor
    return Money.rounded(raw, places=places)


def multiply_quantity(quantity: Quantity, factor: Decimal | int | str) -> Quantity:
    if isinstance(factor, float):
        raise TypeError("float is forbidden in quantity paths")
    with localcontext(_CONTEXT):
        raw = quantity.amount * Decimal(factor)
    return Quantity.rounded(raw, places=3)


def divide_quantity(quantity: Quantity, divisor: Decimal | int | str) -> Quantity:
    if isinstance(divisor, float):
        raise TypeError("float is forbidden in quantity paths")
    decimal_divisor = Decimal(divisor)
    if decimal_divisor.is_zero():
        raise ZeroDivisionError("cannot divide quantity by zero")
    with localcontext(_CONTEXT):
        raw = quantity.amount / decimal_divisor
    return Quantity.rounded(raw, places=3)


def reciprocal_divisor(factor: Quantity | Decimal | int | str) -> int | None:
    """Return ``N`` when ``factor`` is the 3-decimal reciprocal of ``N``.

    Strip-style sub-units cannot store ``1/3`` exactly; they store ``0.333``.
    Recognising that factor as ``1 / N`` keeps stock conversion and pricing
    exact (3 strips consume 1.000 box instead of 0.999).
    """
    if isinstance(factor, Quantity):
        value = factor.amount
    else:
        if isinstance(factor, float):
            raise TypeError("float is forbidden in quantity paths")
        value = Decimal(factor)
    if value <= Decimal(0):
        return None
    with localcontext(_CONTEXT):
        exact = Decimal(1) / value
        candidate = int(exact.to_integral_value(rounding=ROUND_HALF_UP))
    if candidate < 2:
        return None
    if divide_quantity(Quantity("1"), candidate).amount == value:
        return candidate
    return None


def convert_to_base_quantity(
    qty_units: Quantity, factor: Quantity | Decimal | int | str
) -> Quantity:
    """Convert a package-unit quantity to base units.

    Reciprocal factors such as ``0.333`` (one strip out of three per box) are
    converted by exact division by their integer denominator, so one strip is
    ``0.333``, two strips are ``0.667`` and three strips are exactly ``1.000``
    box.  Every other factor uses the ordinary rounded multiplication.
    """
    divisor = reciprocal_divisor(factor)
    if divisor is not None:
        return divide_quantity(qty_units, divisor)
    raw_factor = factor.amount if isinstance(factor, Quantity) else factor
    return multiply_quantity(qty_units, raw_factor)


def derived_sub_unit_count(reference_factor: Quantity, candidate_factor: Quantity) -> int | None:
    """Return ``N`` when ``candidate_factor == round(reference_factor / N, 3)``.

    Used to recognise a derived strip (local sub-unit) that follows its parent
    unit's price: for a box with factor 1 and a strip with factor 0.333 the
    count is 3.
    """
    if (
        reference_factor <= Quantity.zero()
        or candidate_factor <= Quantity.zero()
        or candidate_factor >= reference_factor
    ):
        return None
    with localcontext(_CONTEXT):
        ratio = reference_factor.amount / candidate_factor.amount
        count = int(ratio.to_integral_value(rounding=ROUND_HALF_UP))
    if count < 2:
        return None
    if divide_quantity(reference_factor, count) != candidate_factor:
        return None
    return count


def round_money_2(amount: Money) -> Money:
    return Money.rounded(amount.amount, places=2)


def prorate_money(amount: Money, part: Quantity, whole: Quantity, *, places: int = 2) -> Money:
    """Return the share of ``amount`` that belongs to ``part`` out of ``whole``.

    The calculation is done in one exact decimal step before rounding at
    ``places``.  A caller that prorates cumulative quantities (instead of
    rounding every partial event) avoids the classic repeated-return drift.
    """
    if whole <= Quantity.zero():
        raise ValueError("whole quantity must be positive")
    if part < Quantity.zero():
        raise ValueError("part quantity must not be negative")
    with localcontext(_CONTEXT):
        raw = amount.amount * part.amount / whole.amount
    return Money.rounded(raw, places=places)


def allocate_proportionally(
    total: Money, weights: Iterable[Money], *, places: int = 4
) -> list[Money]:
    """Split ``total`` across ``weights`` with an exact deterministic remainder.

    The returned values always sum to ``total`` when expressed at ``places``
    decimals.  The fractional part is assigned by the largest-remainder method;
    ties go to the earliest weight so the result never depends on set/dict
    iteration order.
    """
    if total < Money.zero():
        raise ValueError("total must not be negative")
    if not 0 <= places <= MONEY_SCALE:
        raise ValueError("places is outside the storage scale")
    weight_list = list(weights)
    for weight in weight_list:
        if weight < Money.zero():
            raise ValueError("weights must not be negative")
    with localcontext(_CONTEXT):
        raw_target = total.amount.scaleb(places)
    if raw_target != raw_target.to_integral_value():
        raise ValueError(f"total has more than {places} decimal places")
    target = int(raw_target)
    scale = 10 ** (MONEY_SCALE - places)
    weight_units = [weight.to_storage() for weight in weight_list]
    total_weight = sum(weight_units)
    if total_weight == 0:
        if target != 0:
            raise ValueError("cannot distribute a non-zero total across zero weights")
        return [Money.zero() for _ in weight_list]
    with localcontext(_CONTEXT):
        exact = [
            Decimal(target) * Decimal(weight) / Decimal(total_weight) for weight in weight_units
        ]
    units = [int(share) for share in exact]
    remainders = [share - Decimal(floor) for share, floor in zip(exact, units, strict=True)]
    leftover = target - sum(units)
    if leftover:
        order = sorted(range(len(weight_list)), key=lambda index: (-remainders[index], index))
        for index in order[:leftover]:
            units[index] += 1
    return [Money.from_storage(value * scale) for value in units]


@dataclass(frozen=True, slots=True)
class LineAmounts:
    gross: Money
    discount: Money
    tax: Money
    line_total: Money
    cost_total: Money


def calculate_line(
    *,
    unit_price: Money,
    quantity: Quantity,
    unit_cost: Money | None = None,
    discount: Money | None = None,
    tax_rate: Decimal | int | str = Decimal(0),
    tax_category: str = "exclusive",
) -> LineAmounts:
    """Calculate one sale line under its product tax category.

    ``line_total`` always excludes tax.  ``exclusive`` adds tax on top of the
    discounted net, ``inclusive`` extracts it from the discounted price, and
    ``exempt`` charges none.  The invoice adds ``tax_total`` separately so that
    ``taxable_total + tax_total - invoice_discount + rounding_adj`` is the
    invoice total (INV-02).
    """
    if unit_cost is None:
        unit_cost = Money.zero()
    if discount is None:
        discount = Money.zero()
    if isinstance(tax_rate, float):
        raise TypeError("float is forbidden in money paths")
    rate = Decimal(tax_rate)
    if rate < Decimal(0):
        raise ValueError("tax rate must not be negative")
    if quantity < Quantity.zero():
        raise ValueError("quantity must not be negative")
    if discount < Money.zero():
        raise ValueError("discount must not be negative")
    gross = Money.rounded(unit_price.amount * quantity.amount, places=2)
    if discount > gross:
        raise ValueError("discount exceeds the line gross amount")
    net = gross - discount
    category = normalize_tax_category(tax_category)
    if category == "exclusive":
        with localcontext(_CONTEXT):
            raw_tax = net.amount * rate
        tax = Money.rounded(raw_tax, places=2)
        line_total = net
    elif category == "inclusive":
        with localcontext(_CONTEXT):
            raw_tax = net.amount * rate / (Decimal(1) + rate)
        tax = Money.rounded(raw_tax, places=2)
        line_total = net - tax
    else:
        tax = Money.zero()
        line_total = net
    cost_total = Money.rounded(unit_cost.amount * quantity.amount, places=2)
    return LineAmounts(
        gross=gross,
        discount=discount,
        tax=tax,
        line_total=line_total,
        cost_total=cost_total,
    )


@dataclass(frozen=True, slots=True)
class InvoiceTotals:
    subtotal: Money
    line_discount_total: Money
    invoice_discount: Money
    tax_total: Money
    rounding_adj: Money
    total: Money
    cost_total: Money
    taxable_total: Money = field(default_factory=Money.zero)


def calculate_invoice(
    lines: Iterable[LineAmounts], *, invoice_discount: Money | None = None
) -> InvoiceTotals:
    """Aggregate line amounts and apply the invoice-level rounding boundary."""
    if invoice_discount is None:
        invoice_discount = Money.zero()
    gross_values: list[Money] = []
    discounts: list[Money] = []
    taxes: list[Money] = []
    nets: list[Money] = []
    costs: list[Money] = []
    for line in lines:
        gross_values.append(line.gross)
        discounts.append(line.discount)
        taxes.append(line.tax)
        nets.append(line.line_total)
        costs.append(line.cost_total)
    subtotal = Money.sum(gross_values)
    line_discount_total = Money.sum(discounts)
    tax_total = Money.sum(taxes)
    taxable_total = Money.sum(nets)
    if invoice_discount < Money.zero():
        raise ValueError("invoice discount must not be negative")
    if invoice_discount > taxable_total:
        raise ValueError("invoice discount exceeds the taxable net")
    rounded_invoice_discount = round_money_2(invoice_discount)
    total = round_money_2(taxable_total + tax_total - rounded_invoice_discount)
    rounding_adj = total - (taxable_total + tax_total - rounded_invoice_discount)
    return InvoiceTotals(
        subtotal=subtotal,
        line_discount_total=line_discount_total,
        invoice_discount=rounded_invoice_discount,
        tax_total=tax_total,
        rounding_adj=rounding_adj,
        total=total,
        cost_total=Money.sum(costs),
        taxable_total=taxable_total,
    )
