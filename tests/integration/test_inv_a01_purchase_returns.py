"""INV-A-01: purchase returns are capped by the quantity actually received.

The cap is cumulative per purchase line, not per return document, and it is
evaluated inside the same transaction that writes the return.
"""

from __future__ import annotations

import pytest
from tests.support import add_product, add_supplier, stock_in

from pharmadesk.application.errors import ValidationError
from pharmadesk.application.permissions import Actor
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity


def _app(container: object) -> AppContainer:
    assert isinstance(container, AppContainer)
    return container


def _actor(admin: object) -> Actor:
    assert isinstance(admin, Actor)
    return admin


def _purchase(
    app: AppContainer,
    admin: Actor,
    *,
    qty: str,
    batch_no: str,
    product_id: int | None = None,
    supplier_id: int | None = None,
) -> tuple[int, int, int]:
    """Create a posted purchase and return ``(invoice_id, line_id, product_id)``."""
    if product_id is None:
        product_id = add_product(
            app, admin, barcode=f"8800{len(batch_no)}1", price="30.00", min_stock="1"
        )
    if supplier_id is None:
        supplier_id = add_supplier(app, admin, name=f"مورد {batch_no}")
    invoice_id = stock_in(
        app,
        admin,
        product_id,
        qty=qty,
        cost="18.00",
        batch_no=batch_no,
        expiry_date="2035-06-30",
        supplier_id=supplier_id,
    )
    detail = app.purchasing.get_invoice(invoice_id, actor=admin)
    return invoice_id, detail.lines[0].id, product_id


def _batch_qty(app: AppContainer, admin: Actor, product_id: int, batch_no: str) -> Quantity:
    rows = app.inventory.list_batches(product_id=product_id, actor=admin, include_empty=True)
    row = next(candidate for candidate in rows if candidate.batch_no == batch_no)
    return row.qty_on_hand


def _return(
    app: AppContainer, admin: Actor, invoice_id: int, lines: list[tuple[int, Quantity]]
) -> int:
    return app.purchasing.create_return(
        admin, invoice_id=invoice_id, lines=lines, reason="مرتجع اختبار"
    )


def test_partial_returns_cannot_exceed_received_quantity(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    invoice_id, line_id, product_id = _purchase(app, actor, qty="10", batch_no="A-1")
    supplier_id = app.purchasing.get_invoice(invoice_id, actor=actor).supplier_id

    _return(app, actor, invoice_id, [(line_id, Quantity("4"))])
    assert _batch_qty(app, actor, product_id, "A-1") == Quantity("6")
    balance_after_first = next(
        row.balance for row in app.purchasing.list_suppliers(actor=actor) if row.id == supplier_id
    )
    assert balance_after_first == Money("108")

    _return(app, actor, invoice_id, [(line_id, Quantity("6"))])
    assert _batch_qty(app, actor, product_id, "A-1") == Quantity.zero()

    with pytest.raises(ValidationError):
        _return(app, actor, invoice_id, [(line_id, Quantity("1"))])


def test_over_return_is_rejected_and_rolls_back_everything(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    invoice_id, line_id, product_id = _purchase(app, actor, qty="10", batch_no="B-1")
    detail = app.purchasing.get_invoice(invoice_id, actor=actor)
    before_balance = next(
        row.balance
        for row in app.purchasing.list_suppliers(actor=actor)
        if row.id == detail.supplier_id
    )

    with pytest.raises(ValidationError, match="يتجاوز الكمية المستلمة"):
        _return(app, actor, invoice_id, [(line_id, Quantity("11"))])

    assert _batch_qty(app, actor, product_id, "B-1") == Quantity("10")
    after_balance = next(
        row.balance
        for row in app.purchasing.list_suppliers(actor=actor)
        if row.id == detail.supplier_id
    )
    assert after_balance == before_balance

    # The rollback left no phantom return behind: the full quantity is still
    # returnable exactly once.
    _return(app, actor, invoice_id, [(line_id, Quantity("10"))])
    assert _batch_qty(app, actor, product_id, "B-1") == Quantity.zero()


def test_repeated_lines_for_same_purchase_item_are_summed(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    invoice_id, line_id, product_id = _purchase(app, actor, qty="10", batch_no="C-1")

    with pytest.raises(ValidationError, match="يتجاوز الكمية المستلمة"):
        _return(
            app,
            actor,
            invoice_id,
            [(line_id, Quantity("6")), (line_id, Quantity("5"))],
        )
    assert _batch_qty(app, actor, product_id, "C-1") == Quantity("10")

    _return(app, actor, invoice_id, [(line_id, Quantity("6")), (line_id, Quantity("4"))])
    assert _batch_qty(app, actor, product_id, "C-1") == Quantity.zero()


def test_cap_is_per_purchase_line_not_per_product_stock(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    invoice_a, line_a, product_id = _purchase(app, actor, qty="10", batch_no="D-1")
    supplier_id = app.purchasing.get_invoice(invoice_a, actor=actor).supplier_id
    invoice_b, _line_b, _ = _purchase(
        app,
        actor,
        qty="10",
        batch_no="D-2",
        product_id=product_id,
        supplier_id=supplier_id,
    )
    assert invoice_a != invoice_b

    _return(app, actor, invoice_a, [(line_a, Quantity("10"))])
    assert _batch_qty(app, actor, product_id, "D-1") == Quantity.zero()
    # Batch D-2 still holds ten units, but they belong to another purchase
    # line and cannot legitimise returning line A again.
    assert _batch_qty(app, actor, product_id, "D-2") == Quantity("10")
    with pytest.raises(ValidationError, match="يتجاوز الكمية المستلمة"):
        _return(app, actor, invoice_a, [(line_a, Quantity("1"))])
