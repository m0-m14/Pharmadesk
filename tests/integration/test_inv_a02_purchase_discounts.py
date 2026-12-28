"""INV-A-02: purchase discounts reduce acquisition cost, tax is not assumed.

Line and invoice discounts are reflected in the batch unit cost and therefore
in the moving-average cost used by sales and reports.  Tax remains excluded
from cost because the schema does not record whether it is recoverable; that
accounting decision is documented as open instead of being guessed.
"""

from __future__ import annotations

import json

import pytest
from sqlalchemy import select
from tests.support import add_product, add_supplier

from pharmadesk.application.dto import BatchRow, PurchaseLineInput
from pharmadesk.application.errors import ValidationError
from pharmadesk.application.permissions import Actor
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.infrastructure.persistence.models import AuditLog
from pharmadesk.infrastructure.persistence.session import local_today_iso


def _app(container: object) -> AppContainer:
    assert isinstance(container, AppContainer)
    return container


def _actor(admin: object) -> Actor:
    assert isinstance(admin, Actor)
    return admin


def _product(app: AppContainer, actor: Actor, barcode: str) -> int:
    return add_product(app, actor, barcode=barcode, price="40.00", min_stock="1")


def _unit_id(app: AppContainer, actor: Actor, product_id: int) -> int:
    detail = app.catalog.get_product(product_id, actor=actor)
    return next(unit.id for unit in detail.units if unit.is_default_sale)


def _line(
    app: AppContainer,
    actor: Actor,
    product_id: int,
    *,
    qty: str,
    cost: str,
    batch_no: str,
    line_discount: str | None = None,
) -> PurchaseLineInput:
    return PurchaseLineInput(
        product_id=product_id,
        unit_id=_unit_id(app, actor, product_id),
        qty_units=Quantity(qty),
        unit_cost=Money(cost),
        batch_no=batch_no,
        expiry_date="2035-12-31",
        line_discount=Money(line_discount) if line_discount is not None else Money.zero(),
    )


def _purchase(
    app: AppContainer,
    actor: Actor,
    supplier_id: int,
    lines: list[PurchaseLineInput],
    *,
    discount: str | None = None,
    tax: str | None = None,
) -> int:
    return app.purchasing.create_purchase(
        actor,
        supplier_id=supplier_id,
        invoice_date=local_today_iso(),
        items=lines,
        discount_total=Money(discount) if discount is not None else None,
        tax_total=Money(tax) if tax is not None else None,
        auto_post=True,
    )


def _latest_audit(app: AppContainer, action: str) -> AuditLog:
    with app.db.read() as session:
        row = session.scalar(
            select(AuditLog).where(AuditLog.action == action).order_by(AuditLog.id.desc())
        )
    assert row is not None
    return row


def _supplier_balance(app: AppContainer, actor: Actor, supplier_id: int) -> Money:
    return next(
        row.balance for row in app.purchasing.list_suppliers(actor=actor) if row.id == supplier_id
    )


def _batch_row(app: AppContainer, actor: Actor, product_id: int, batch_no: str) -> BatchRow:
    rows = app.inventory.list_batches(product_id=product_id, actor=actor, include_empty=True)
    return next(row for row in rows if row.batch_no == batch_no)


def test_line_discount_reduces_batch_cost_and_wac(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = _product(app, actor, "950001")
    supplier_id = add_supplier(app, actor, name="مورد خصم البند")

    invoice_id = _purchase(
        app,
        actor,
        supplier_id,
        [_line(app, actor, product_id, qty="10", cost="10.00", batch_no="D-1", line_discount="20")],
    )

    detail = app.purchasing.get_invoice(invoice_id, actor=actor)
    assert detail.subtotal == Money("80")
    assert detail.discount_total == Money.zero()
    assert detail.total == Money("80")
    assert detail.lines[0].line_total == Money("80")
    assert detail.lines[0].unit_cost_base == Money("8")

    product = app.catalog.get_product(product_id, actor=actor)
    assert product.on_hand == Quantity("10")
    assert product.cost_wac == Money("8")
    assert _batch_row(app, actor, product_id, "D-1").unit_cost == Money("8")

    audit = json.loads(_latest_audit(app, "purchase.create").after_json or "{}")
    assert Money(audit["cost_basis"][0]["unit_cost_base"]) == Money("8")


def test_invoice_discount_is_allocated_by_line_net_value(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    first = _product(app, actor, "950002")
    second = _product(app, actor, "950003")
    supplier_id = add_supplier(app, actor, name="مورد خصم الفاتورة")

    invoice_id = _purchase(
        app,
        actor,
        supplier_id,
        [
            _line(app, actor, first, qty="10", cost="10.00", batch_no="E-1"),
            _line(app, actor, second, qty="10", cost="30.00", batch_no="E-2"),
        ],
        discount="40",
    )

    detail = app.purchasing.get_invoice(invoice_id, actor=actor)
    assert detail.subtotal == Money("400")
    assert detail.discount_total == Money("40")
    assert detail.total == Money("360")
    assert detail.lines[0].unit_cost_base == Money("9")
    assert detail.lines[1].unit_cost_base == Money("27")

    assert app.catalog.get_product(first, actor=actor).cost_wac == Money("9")
    assert app.catalog.get_product(second, actor=actor).cost_wac == Money("27")

    audit = json.loads(_latest_audit(app, "purchase.create").after_json or "{}")
    shares = [Money(row["invoice_discount_share"]) for row in audit["cost_basis"]]
    assert shares == [Money("10"), Money("30")]
    assert Money.sum(shares) == Money("40")


def test_largest_remainder_keeps_the_allocated_discount_exact(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    products = [_product(app, actor, f"95001{index}") for index in range(3)]
    supplier_id = add_supplier(app, actor, name="مورد كسور الخصم")

    _purchase(
        app,
        actor,
        supplier_id,
        [
            _line(app, actor, product_id, qty="10", cost="10.00", batch_no=f"F-{index}")
            for index, product_id in enumerate(products)
        ],
        discount="10",
    )

    audit = json.loads(_latest_audit(app, "purchase.create").after_json or "{}")
    shares = [Money(row["invoice_discount_share"]) for row in audit["cost_basis"]]
    # Equal weights: the leftover piastre goes to the earliest line, so the
    # result is deterministic and still adds up to the invoice discount.
    assert shares == [Money("3.34"), Money("3.33"), Money("3.33")]
    assert Money.sum(shares) == Money("10")

    assert app.catalog.get_product(products[0], actor=actor).cost_wac == Money("9.666")
    assert app.catalog.get_product(products[1], actor=actor).cost_wac == Money("9.667")


def test_discount_above_subtotal_is_rejected_without_partial_writes(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = _product(app, actor, "950020")
    supplier_id = add_supplier(app, actor, name="مورد خصم زائد")

    with pytest.raises(ValidationError, match="أكبر من صافي"):
        _purchase(
            app,
            actor,
            supplier_id,
            [_line(app, actor, product_id, qty="10", cost="10.00", batch_no="G-1")],
            discount="100.01",
        )

    assert app.purchasing.list_invoices(actor=actor) == []
    product = app.catalog.get_product(product_id, actor=actor)
    assert product.on_hand == Quantity.zero()
    assert product.cost_wac == Money.zero()
    assert _supplier_balance(app, actor, supplier_id) == Money.zero()


def test_tax_is_excluded_from_acquisition_cost_and_documented(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = _product(app, actor, "950030")
    supplier_id = add_supplier(app, actor, name="مورد ضريبة")

    invoice_id = _purchase(
        app,
        actor,
        supplier_id,
        [_line(app, actor, product_id, qty="10", cost="10.00", batch_no="H-1")],
        tax="14",
    )

    detail = app.purchasing.get_invoice(invoice_id, actor=actor)
    assert detail.tax_total == Money("14")
    assert detail.total == Money("114")
    # No tax rate or recoverability is assumed: the recorded cost stays 10.
    assert detail.lines[0].unit_cost_base == Money("10")
    assert app.catalog.get_product(product_id, actor=actor).cost_wac == Money("10")
    assert _batch_row(app, actor, product_id, "H-1").unit_cost == Money("10")

    audit = json.loads(_latest_audit(app, "purchase.create").after_json or "{}")
    assert audit["tax_total"] == "14.0000"
    assert audit["tax_cost_policy"]


def test_purchase_return_uses_the_discounted_recorded_cost(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = _product(app, actor, "950040")
    supplier_id = add_supplier(app, actor, name="مورد مرتجع مخصوم")

    invoice_id = _purchase(
        app,
        actor,
        supplier_id,
        [_line(app, actor, product_id, qty="10", cost="10.00", batch_no="I-1", line_discount="20")],
    )
    assert _supplier_balance(app, actor, supplier_id) == Money("80")
    line_id = app.purchasing.get_invoice(invoice_id, actor=actor).lines[0].id

    app.purchasing.create_return(
        actor, invoice_id=invoice_id, lines=[(line_id, Quantity("4"))], reason="مرتجع مخصوم"
    )

    # Four units leave at the recorded discounted cost of 8, not at 10.
    assert _supplier_balance(app, actor, supplier_id) == Money("48")
    assert _batch_row(app, actor, product_id, "I-1").qty_on_hand == Quantity("6")
    audit = json.loads(_latest_audit(app, "purchase.return").after_json or "{}")
    assert Money(audit["total"]) == Money("32")


def test_invoice_discount_flows_into_moving_average_cost(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = _product(app, actor, "950050")
    supplier_id = add_supplier(app, actor, name="مورد WAC مخصوم")

    _purchase(
        app,
        actor,
        supplier_id,
        [_line(app, actor, product_id, qty="10", cost="10.00", batch_no="J-1")],
    )
    assert app.catalog.get_product(product_id, actor=actor).cost_wac == Money("10")

    _purchase(
        app,
        actor,
        supplier_id,
        [_line(app, actor, product_id, qty="10", cost="20.00", batch_no="J-2")],
        discount="50",
    )

    product = app.catalog.get_product(product_id, actor=actor)
    assert product.on_hand == Quantity("20")
    # First layer 100, second layer 200 - 50 = 150, so (100 + 150) / 20 = 12.5.
    assert product.cost_wac == Money("12.5")


def test_full_discount_creates_zero_cost_stock(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = _product(app, actor, "950060")
    supplier_id = add_supplier(app, actor, name="مورد خصم كامل")

    invoice_id = _purchase(
        app,
        actor,
        supplier_id,
        [_line(app, actor, product_id, qty="10", cost="10.00", batch_no="K-1")],
        discount="100",
    )

    detail = app.purchasing.get_invoice(invoice_id, actor=actor)
    assert detail.total == Money.zero()
    assert detail.lines[0].unit_cost_base == Money.zero()
    product = app.catalog.get_product(product_id, actor=actor)
    assert product.on_hand == Quantity("10")
    assert product.cost_wac == Money.zero()
