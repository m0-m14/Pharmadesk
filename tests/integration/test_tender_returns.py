"""Part 3 tender-aware returns, credit notes, voids and legacy unlinked refunds."""

from __future__ import annotations

import pytest
from sqlalchemy import delete, func, select
from tests.support import add_customer, add_product, open_shift, stock_in

from pharmadesk.application.dto import PaymentInput, ReturnLineInput
from pharmadesk.application.errors import ValidationError
from pharmadesk.application.permissions import Actor
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.infrastructure.persistence.models import (
    CashMovement,
    CustomerLedger,
    Payment,
    SaleReturn,
)


def _app(container: object) -> AppContainer:
    assert isinstance(container, AppContainer)
    return container


def _actor(admin: object) -> Actor:
    assert isinstance(admin, Actor)
    return admin


def _cart(app: AppContainer, actor: Actor, barcode: str, quantity: str = "1"):
    cart = app.pos.new_cart()
    app.pos.scan(actor, cart, barcode, Quantity(quantity))
    return cart


def _line_id(app: AppContainer, actor: Actor, sale_id: int) -> int:
    return app.sales.get_sale(sale_id, actor=actor).lines[0].id


def _payments(app: AppContainer, sale_id: int) -> list[Payment]:
    with app.db.read() as session:
        return list(
            session.scalars(
                select(Payment).where(Payment.sale_id == sale_id).order_by(Payment.id)
            ).all()
        )


def _movements(app: AppContainer, shift_id: int) -> list[CashMovement]:
    with app.db.read() as session:
        return list(
            session.scalars(
                select(CashMovement)
                .where(CashMovement.shift_id == shift_id)
                .order_by(CashMovement.id)
            ).all()
        )


def _count(app: AppContainer, model: type[object], *conditions: object) -> int:
    with app.db.read() as session:
        statement = select(func.count()).select_from(model)
        for condition in conditions:
            statement = statement.where(condition)
        return int(session.scalar(statement) or 0)


def _balance(app: AppContainer, actor: Actor, customer_id: int) -> Money:
    return next(
        row.balance for row in app.customers.list_customers(actor=actor) if row.id == customer_id
    )


def test_original_mode_refunds_each_tender_proportionally_and_only_cash_leaves_drawer(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="932001", price="100.00")
    stock_in(app, actor, product_id, qty="10", cost="40.00")
    shift_id = open_shift(app, actor, opening_float="500")
    sale = app.sales.post_sale(
        actor,
        _cart(app, actor, "932001"),
        payment_type="cash",
        payments=[
            PaymentInput("cash", Money("60.00")),
            PaymentInput("card", Money("40.00"), "CARD-R1"),
        ],
    )

    return_id = app.sales.return_sale(
        actor,
        sale_id=sale.sale_id,
        lines=[
            ReturnLineInput(
                sale_item_id=_line_id(app, actor, sale.sale_id), qty_units=Quantity("1")
            )
        ],
        refund_mode="original",
        reason="مرتجع بنفس وسائل الدفع",
    )

    payments = _payments(app, sale.sale_id)
    assert [(p.direction, p.method, p.amount) for p in payments] == [
        ("in", "cash", Money("60.00")),
        ("in", "card", Money("40.00")),
        ("out", "cash", Money("60.00")),
        ("out", "card", Money("40.00")),
    ]
    assert all(p.sale_return_id == return_id for p in payments[2:])
    movements = _movements(app, shift_id)
    assert [(m.direction, m.category, m.amount) for m in movements] == [
        ("in", "sale", Money("60.00")),
        ("out", "sale_return", Money("60.00")),
    ]
    row = app.sales.list_sale_returns(actor=actor, sale_id=sale.sale_id)[0]
    assert row.refund_mode == "original"
    assert row.total == Money("100.00")
    assert row.refund_amount == Money("100.00")
    summary = app.cash.current_shift(actor=actor)
    assert summary is not None
    assert summary.expected_cash == Money("500.00")
    assert summary.tender_totals == ()

    today = app.clock.today().isoformat()
    dashboard = app.dashboard.operations(actor, date_from=today, date_to=today)
    assert {
        (row.source, row.method): (row.amount, row.count) for row in dashboard.daily.receipts
    } == {
        ("sale", "cash"): (Money("60.00"), 1),
        ("sale", "card"): (Money("40.00"), 1),
    }
    assert dashboard.daily.returns_total == Money("100.00")


def test_partial_original_returns_use_remaining_tender_balances_without_negative_refunds(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="932002", price="25.00")
    stock_in(app, actor, product_id, qty="10", cost="10.00")
    shift_id = open_shift(app, actor, opening_float="500")
    sale = app.sales.post_sale(
        actor,
        _cart(app, actor, "932002", "4"),
        payment_type="cash",
        payments=[
            PaymentInput("cash", Money("60.00")),
            PaymentInput("card", Money("40.00"), "CARD-R2"),
        ],
    )
    line_id = _line_id(app, actor, sale.sale_id)

    first = app.sales.return_sale(
        actor,
        sale_id=sale.sale_id,
        lines=[ReturnLineInput(sale_item_id=line_id, qty_units=Quantity("1"))],
        refund_mode="original",
        reason="مرتجع جزئي أول",
    )
    second = app.sales.return_sale(
        actor,
        sale_id=sale.sale_id,
        lines=[ReturnLineInput(sale_item_id=line_id, qty_units=Quantity("3"))],
        refund_mode="original",
        reason="مرتجع جزئي ثان",
    )
    assert first != second

    payments = _payments(app, sale.sale_id)
    outs = [(p.method, p.amount, p.sale_return_id) for p in payments if p.direction == "out"]
    assert outs == [
        ("cash", Money("15.00"), first),
        ("card", Money("10.00"), first),
        ("cash", Money("45.00"), second),
        ("card", Money("30.00"), second),
    ]
    assert sum((amount for method, amount, _ in outs if method == "cash"), Money.zero()) == Money(
        "60.00"
    )
    assert sum((amount for method, amount, _ in outs if method == "card"), Money.zero()) == Money(
        "40.00"
    )
    movements = _movements(app, shift_id)
    assert [(m.direction, m.amount) for m in movements] == [
        ("in", Money("60.00")),
        ("out", Money("15.00")),
        ("out", Money("45.00")),
    ]
    returns = app.sales.list_sale_returns(actor=actor, sale_id=sale.sale_id)
    assert {row.id for row in returns} == {first, second}
    assert sum((row.total for row in returns), Money.zero()) == Money("100.00")


def test_original_mode_on_credit_sale_reduces_receivable_before_refunding_paid_tender(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="932003", price="25.00")
    stock_in(app, actor, product_id, qty="10", cost="10.00")
    shift_id = open_shift(app, actor, opening_float="500")
    customer_id = add_customer(app, actor, credit_limit="1000")
    sale = app.sales.post_sale(
        actor,
        _cart(app, actor, "932003", "4"),
        payment_type="credit",
        customer_id=customer_id,
        down_payment=Money("30.00"),
    )
    assert sale.due_total == Money("70.00")
    line_id = _line_id(app, actor, sale.sale_id)

    first = app.sales.return_sale(
        actor,
        sale_id=sale.sale_id,
        lines=[ReturnLineInput(sale_item_id=line_id, qty_units=Quantity("1"))],
        refund_mode="original",
        reason="مرتجع آجل يخصم المستحق",
    )
    assert _count(app, Payment, Payment.sale_return_id == first) == 0
    assert _balance(app, actor, customer_id) == Money("45.00")
    detail = app.sales.get_sale(sale.sale_id, actor=actor)
    assert detail.due_total == Money("45.00")
    assert detail.payment_status == "partial"

    second = app.sales.return_sale(
        actor,
        sale_id=sale.sale_id,
        lines=[ReturnLineInput(sale_item_id=line_id, qty_units=Quantity("2"))],
        refund_mode="original",
        reason="مرتجع آجل يتجاوز المتبقي فيرد النقد المدفوع",
    )
    assert _count(app, SaleReturn) == 2
    outs = [
        (p.method, p.amount)
        for p in _payments(app, sale.sale_id)
        if p.direction == "out" and p.sale_return_id == second
    ]
    assert outs == [("cash", Money("5.00"))]
    assert _balance(app, actor, customer_id) == Money.zero()
    detail = app.sales.get_sale(sale.sale_id, actor=actor)
    assert detail.due_total == Money.zero()
    movements = _movements(app, shift_id)
    assert [(m.direction, m.category, m.amount) for m in movements] == [
        ("in", "sale_down_payment", Money("30.00")),
        ("out", "sale_return", Money("5.00")),
    ]
    with app.db.read() as session:
        ledger = session.scalars(
            select(CustomerLedger)
            .where(CustomerLedger.customer_id == customer_id)
            .order_by(CustomerLedger.id)
        ).all()
        assert [(entry.entry_type, entry.credit) for entry in ledger] == [
            ("sale", Money("30.00")),
            ("return", Money("25.00")),
            ("return", Money("45.00")),
        ]


def test_credit_note_only_absorbs_receivable_and_reversal_restores_it(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="932004", price="25.00")
    stock_in(app, actor, product_id, qty="10", cost="10.00")
    open_shift(app, actor, opening_float="500")
    customer_id = add_customer(app, actor, credit_limit="1000")
    sale = app.sales.post_sale(
        actor,
        _cart(app, actor, "932004", "4"),
        payment_type="credit",
        customer_id=customer_id,
        payments=[],
    )
    line_id = _line_id(app, actor, sale.sale_id)

    return_id = app.sales.return_sale(
        actor,
        sale_id=sale.sale_id,
        lines=[ReturnLineInput(sale_item_id=line_id, qty_units=Quantity("1"))],
        refund_mode="credit_note",
        reason="إشعار دائن على الحساب",
    )
    assert _count(app, Payment, Payment.sale_return_id == return_id) == 0
    assert _balance(app, actor, customer_id) == Money("75.00")
    detail = app.sales.get_sale(sale.sale_id, actor=actor)
    assert detail.due_total == Money("75.00")
    row = app.sales.list_sale_returns(actor=actor, sale_id=sale.sale_id)[0]
    assert row.refund_mode == "credit_note"
    assert row.total == Money("25.00")
    assert row.refund_amount == Money.zero()

    reversed_id = app.sales.reverse_sale_return(actor, return_id, reason="عكس إشعار دائن")
    assert reversed_id == return_id
    assert _balance(app, actor, customer_id) == Money("100.00")
    detail = app.sales.get_sale(sale.sale_id, actor=actor)
    assert detail.due_total == Money("100.00")
    row = app.sales.list_sale_returns(actor=actor, sale_id=sale.sale_id)[0]
    assert row.status == "reversed"
    assert _count(app, Payment, Payment.direction == "out") == 0
    with app.db.read() as session:
        ledger = session.scalars(
            select(CustomerLedger)
            .where(CustomerLedger.customer_id == customer_id)
            .order_by(CustomerLedger.id)
        ).all()
        assert [(e.entry_type, e.debit, e.credit) for e in ledger] == [
            ("sale", Money("100.00"), Money.zero()),
            ("return", Money.zero(), Money("25.00")),
            ("return_reversal", Money("25.00"), Money.zero()),
        ]


def test_credit_note_is_rejected_when_cash_part_exceeds_remaining_receivable(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="932005", price="100.00")
    stock_in(app, actor, product_id, qty="10", cost="40.00")
    shift_id = open_shift(app, actor, opening_float="500")
    customer_id = add_customer(app, actor, credit_limit="1000")
    sale = app.sales.post_sale(
        actor,
        _cart(app, actor, "932005"),
        payment_type="credit",
        customer_id=customer_id,
        down_payment=Money("70.00"),
    )
    assert sale.due_total == Money("30.00")

    with pytest.raises(ValidationError):
        app.sales.return_sale(
            actor,
            sale_id=sale.sale_id,
            lines=[
                ReturnLineInput(
                    sale_item_id=_line_id(app, actor, sale.sale_id),
                    qty_units=Quantity("1"),
                )
            ],
            refund_mode="credit_note",
            reason="إشعار دائن أكبر من المستحق",
        )

    assert _count(app, SaleReturn) == 0
    assert _balance(app, actor, customer_id) == Money("30.00")
    detail = app.sales.get_sale(sale.sale_id, actor=actor)
    assert detail.due_total == Money("30.00")
    assert _count(app, Payment, Payment.direction == "out") == 0
    assert _count(app, CashMovement, CashMovement.direction == "out") == 0
    batches = app.inventory.list_batches(product_id=product_id, actor=actor)
    assert sum((row.qty_on_hand for row in batches), Quantity.zero()) == Quantity("9")
    movements = _movements(app, shift_id)
    assert [(m.direction, m.amount) for m in movements] == [("in", Money("70.00"))]


def test_cash_refund_mode_is_rejected_for_a_mixed_tender_sale(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="932006", price="25.00")
    stock_in(app, actor, product_id, qty="10", cost="10.00")
    open_shift(app, actor, opening_float="500")
    sale = app.sales.post_sale(
        actor,
        _cart(app, actor, "932006", "4"),
        payment_type="cash",
        payments=[
            PaymentInput("cash", Money("60.00")),
            PaymentInput("card", Money("40.00"), "CARD-R6"),
        ],
    )

    with pytest.raises(ValidationError):
        app.sales.return_sale(
            actor,
            sale_id=sale.sale_id,
            lines=[
                ReturnLineInput(
                    sale_item_id=_line_id(app, actor, sale.sale_id),
                    qty_units=Quantity("1"),
                )
            ],
            refund_mode="cash",
            reason="نقدي على فاتورة مختلطة",
        )

    assert _count(app, SaleReturn) == 0
    assert _count(app, Payment, Payment.direction == "out") == 0
    assert _count(app, CashMovement, CashMovement.category == "sale_return") == 0


def test_legacy_unlinked_return_is_treated_as_cash_and_reversal_offsets_it(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="932007", price="25.00")
    stock_in(app, actor, product_id, qty="10", cost="10.00")
    shift_id = open_shift(app, actor, opening_float="500")
    sale = app.sales.post_sale(
        actor, _cart(app, actor, "932007", "4"), payment_type="cash", tendered=Money("100.00")
    )
    line_id = _line_id(app, actor, sale.sale_id)
    return_id = app.sales.return_sale(
        actor,
        sale_id=sale.sale_id,
        lines=[ReturnLineInput(sale_item_id=line_id, qty_units=Quantity("1"))],
        refund_mode="cash",
        reason="مرتجع نقدي قديم",
    )
    # Simulate a pre-Part-3 legacy return row that has no linked Payment(out).
    with app.db.transaction() as session:
        session.execute(delete(Payment).where(Payment.sale_return_id == return_id))
    assert _count(app, Payment, Payment.sale_return_id == return_id) == 0

    second_id = app.sales.return_sale(
        actor,
        sale_id=sale.sale_id,
        lines=[ReturnLineInput(sale_item_id=line_id, qty_units=Quantity("1"))],
        refund_mode="original",
        reason="مرتجع بعد ترقية قديم",
    )
    outs = [
        (p.method, p.amount, p.sale_return_id)
        for p in _payments(app, sale.sale_id)
        if p.direction == "out"
    ]
    assert outs == [("cash", Money("25.00"), second_id)]

    # Reversing the legacy unlinked return restores cash with an offsetting row.
    app.sales.reverse_sale_return(actor, return_id, reason="عكس مرتجع قديم")
    payment_rows = [
        (p.direction, p.method, p.amount, p.sale_return_id)
        for p in _payments(app, sale.sale_id)
        if p.method == "cash"
    ]
    assert payment_rows == [
        ("in", "cash", Money("100.00"), None),
        ("out", "cash", Money("25.00"), second_id),
        ("in", "cash", Money("25.00"), return_id),
    ]
    movements = _movements(app, shift_id)
    assert [(m.direction, m.category, m.amount) for m in movements] == [
        ("in", "sale", Money("100.00")),
        ("out", "sale_return", Money("25.00")),
        ("out", "sale_return", Money("25.00")),
        ("in", "sale_return_reversal", Money("25.00")),
    ]


def test_void_split_cash_sale_reverses_payments_stock_and_drawer(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="932008", price="50.00")
    stock_in(app, actor, product_id, qty="10", cost="20.00")
    shift_id = open_shift(app, actor, opening_float="500")
    sale = app.sales.post_sale(
        actor,
        _cart(app, actor, "932008", "2"),
        payment_type="cash",
        payments=[
            PaymentInput("cash", Money("60.00")),
            PaymentInput("card", Money("40.00"), "CARD-V1"),
        ],
    )
    app.sales.void_sale(actor, sale.sale_id, "إلغاء فاتورة مقسمة")

    detail = app.sales.get_sale(sale.sale_id, actor=actor)
    assert detail.status == "voided"
    assert detail.due_total == Money.zero()
    payments = _payments(app, sale.sale_id)
    assert [(p.direction, p.method, p.amount) for p in payments] == [
        ("in", "cash", Money("60.00")),
        ("in", "card", Money("40.00")),
        ("out", "cash", Money("60.00")),
        ("out", "card", Money("40.00")),
    ]
    movements = _movements(app, shift_id)
    assert [(m.direction, m.category, m.amount) for m in movements] == [
        ("in", "sale", Money("60.00")),
        ("out", "sale_void", Money("60.00")),
    ]
    batches = app.inventory.list_batches(product_id=product_id, actor=actor)
    assert sum((row.qty_on_hand for row in batches), Quantity.zero()) == Quantity("10")
    summary = app.cash.current_shift(actor=actor)
    assert summary is not None
    assert summary.expected_cash == Money("500.00")
    assert summary.tender_totals == ()


def test_void_split_credit_sale_refunds_tenders_and_clears_receivable(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="932009", price="100.00")
    stock_in(app, actor, product_id, qty="10", cost="40.00")
    shift_id = open_shift(app, actor, opening_float="500")
    customer_id = add_customer(app, actor, credit_limit="1000")
    sale = app.sales.post_sale(
        actor,
        _cart(app, actor, "932009"),
        payment_type="credit",
        customer_id=customer_id,
        payments=[
            PaymentInput("card", Money("30.00"), "CARD-V2"),
            PaymentInput("cash", Money("20.00")),
        ],
    )
    assert sale.due_total == Money("50.00")
    app.sales.void_sale(actor, sale.sale_id, "إلغاء فاتورة آجلة مقسمة")

    detail = app.sales.get_sale(sale.sale_id, actor=actor)
    assert detail.status == "voided"
    assert detail.due_total == Money.zero()
    assert _balance(app, actor, customer_id) == Money.zero()
    outs = [(p.method, p.amount) for p in _payments(app, sale.sale_id) if p.direction == "out"]
    assert outs == [("cash", Money("20.00")), ("card", Money("30.00"))]
    movements = _movements(app, shift_id)
    assert [(m.direction, m.category, m.amount) for m in movements] == [
        ("in", "sale_down_payment", Money("20.00")),
        ("out", "sale_void", Money("20.00")),
    ]
    batches = app.inventory.list_batches(product_id=product_id, actor=actor)
    assert sum((row.qty_on_hand for row in batches), Quantity.zero()) == Quantity("10")
    with app.db.read() as session:
        ledger = session.scalars(
            select(CustomerLedger)
            .where(CustomerLedger.customer_id == customer_id)
            .order_by(CustomerLedger.id)
        ).all()
        assert [(e.entry_type, e.debit, e.credit) for e in ledger] == [
            ("sale", Money("100.00"), Money("50.00")),
            ("void", Money("50.00"), Money("100.00")),
        ]
