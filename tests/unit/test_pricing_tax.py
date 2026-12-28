"""Part 3 tax architecture: categories, basis-point rates and invoice totals."""

from __future__ import annotations

from decimal import Decimal

import pytest

from pharmadesk.domain.cart import Cart, CartItem
from pharmadesk.domain.money import Money
from pharmadesk.domain.pricing import (
    calculate_invoice,
    calculate_line,
    normalize_tax_category,
    tax_rate_from_bp,
)
from pharmadesk.domain.quantity import Quantity


def test_tax_rate_from_bp_is_exact_decimal_and_bounded() -> None:
    assert tax_rate_from_bp(0) == Decimal("0")
    assert tax_rate_from_bp(1400) == Decimal("0.14")
    assert tax_rate_from_bp(10000) == Decimal("1")
    for invalid in (True, False, 1.5, "1400", None):
        with pytest.raises(TypeError):
            tax_rate_from_bp(invalid)  # type: ignore[arg-type]
    for invalid in (-1, 10001):
        with pytest.raises(ValueError):
            tax_rate_from_bp(invalid)


def test_unknown_and_legacy_tax_categories_normalize_to_exempt() -> None:
    assert normalize_tax_category("exempt") == "exempt"
    assert normalize_tax_category(" Inclusive ") == "inclusive"
    assert normalize_tax_category("EXCLUSIVE") == "exclusive"
    for legacy in ("", None, "standard", "zero", 123):
        assert normalize_tax_category(legacy) == "exempt"


def test_exclusive_tax_is_added_on_top_of_discounted_net() -> None:
    amounts = calculate_line(
        unit_price=Money("100.00"),
        quantity=Quantity("2"),
        unit_cost=Money("40.00"),
        discount=Money("20.00"),
        tax_rate=Decimal("0.14"),
        tax_category="exclusive",
    )
    assert amounts.gross == Money("200.00")
    assert amounts.discount == Money("20.00")
    assert amounts.line_total == Money("180.00")
    assert amounts.tax == Money("25.20")
    assert amounts.cost_total == Money("80.00")


def test_inclusive_tax_is_extracted_from_price() -> None:
    amounts = calculate_line(
        unit_price=Money("114.00"),
        quantity=Quantity("1"),
        tax_rate=Decimal("0.14"),
        tax_category="inclusive",
    )
    assert amounts.gross == Money("114.00")
    assert amounts.tax == Money("14.00")
    assert amounts.line_total == Money("100.00")


def test_exempt_line_never_charges_tax() -> None:
    amounts = calculate_line(
        unit_price=Money("100.00"),
        quantity=Quantity("1"),
        tax_rate=Decimal("0.14"),
        tax_category="exempt",
    )
    assert amounts.tax == Money.zero()
    assert amounts.line_total == Money("100.00")


def test_calculate_line_default_category_is_exclusive_and_rounds_half_up() -> None:
    amounts = calculate_line(
        unit_price=Money("10.05"),
        quantity=Quantity("1"),
        tax_rate=Decimal("0.14"),
    )
    assert amounts.tax == Money("1.41")
    assert amounts.line_total == Money("10.05")
    legacy = calculate_line(
        unit_price=Money("100.00"),
        quantity=Quantity("1"),
        tax_rate=Decimal("0.14"),
        tax_category="legacy-unknown",
    )
    assert legacy.tax == Money.zero()
    assert legacy.line_total == Money("100.00")


def test_calculate_line_rejects_negative_inputs_and_float_rates() -> None:
    with pytest.raises(TypeError):
        calculate_line(
            unit_price=Money("10"),
            quantity=Quantity("1"),
            tax_rate=0.14,  # type: ignore[arg-type]
        )
    with pytest.raises(ValueError):
        calculate_line(unit_price=Money("10"), quantity=Quantity("1"), tax_rate=Decimal("-0.1"))
    with pytest.raises(ValueError):
        calculate_line(
            unit_price=Money("10"),
            quantity=Quantity("1"),
            discount=Money("11"),
        )


def test_invoice_totals_apply_invoice_discount_post_tax() -> None:
    exclusive = calculate_line(
        unit_price=Money("100.00"),
        quantity=Quantity("1"),
        tax_rate=Decimal("0.14"),
        tax_category="exclusive",
    )
    inclusive = calculate_line(
        unit_price=Money("114.00"),
        quantity=Quantity("1"),
        tax_rate=Decimal("0.14"),
        tax_category="inclusive",
    )
    exempt = calculate_line(
        unit_price=Money("50.00"),
        quantity=Quantity("1"),
        tax_rate=Decimal("0.14"),
        tax_category="exempt",
    )
    totals = calculate_invoice(
        [exclusive, inclusive, exempt],
        invoice_discount=Money("14.00"),
    )
    assert totals.taxable_total == Money("250.00")
    assert totals.tax_total == Money("28.00")
    assert totals.invoice_discount == Money("14.00")
    assert totals.total == Money("264.00")
    assert totals.rounding_adj == Money.zero()


def test_invoice_discount_is_rounded_and_cannot_exceed_taxable_net() -> None:
    line = calculate_line(unit_price=Money("100"), quantity=Quantity("1"))
    totals = calculate_invoice([line], invoice_discount=Money("10.005"))
    assert totals.invoice_discount == Money("10.01")
    assert totals.total == Money("89.99")
    assert totals.rounding_adj == Money.zero()
    with pytest.raises(ValueError):
        calculate_invoice([line], invoice_discount=Money("100.01"))
    with pytest.raises(ValueError):
        calculate_invoice([line], invoice_discount=Money("-0.01"))


def test_cart_merges_lines_and_refreshes_the_tax_snapshot() -> None:
    cart = Cart(uid="cart-tax")
    first = CartItem(
        product_id=1,
        unit_id=2,
        product_name="دواء",
        unit_name="علبة",
        factor=Quantity("1"),
        qty_units=Quantity("1"),
        unit_price=Money("100.00"),
        tax_category="exempt",
        tax_rate_bp=0,
    )
    merged = cart.add(first)
    assert cart.totals().tax_total == Money.zero()

    refreshed = CartItem(
        product_id=1,
        unit_id=2,
        product_name="دواء",
        unit_name="علبة",
        factor=Quantity("1"),
        qty_units=Quantity("1"),
        unit_price=Money("115.00"),
        tax_category="inclusive",
        tax_rate_bp=1500,
    )
    same = cart.add(refreshed)
    assert same is merged
    assert same.qty_units == Quantity("2")
    assert same.unit_price == Money("115.00")
    assert same.tax_category == "inclusive"
    assert same.tax_rate_bp == 1500
    totals = cart.totals()
    assert totals.subtotal == Money("230.00")
    assert totals.taxable_total == Money("200.00")
    assert totals.tax_total == Money("30.00")
    assert totals.total == Money("230.00")
