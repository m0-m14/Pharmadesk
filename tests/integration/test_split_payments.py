"""Part 3 split tenders: allocation, change, drawer movements and validation."""

from __future__ import annotations

import pytest
from sqlalchemy import func, select
from tests.support import add_customer, add_product, open_shift, stock_in

from pharmadesk.application.dto import PaymentInput
from pharmadesk.application.errors import ValidationError
from pharmadesk.application.permissions import Actor
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.infrastructure.persistence.models import (
    AuditLog,
    CashMovement,
    CustomerLedger,
    Payment,
    Sale,
    SaleItem,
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


def _payments(app: AppContainer, sale_id: int) -> list[Payment]:
    with app.db.read() as session:
        return list(
            session.scalars(
                select(Payment).where(Payment.sale_id == sale_id).order_by(Payment.id)
            ).all()
        )


def _cash_movements(app: AppContainer, shift_id: int) -> list[CashMovement]:
    with app.db.read() as session:
        return list(
            session.scalars(
                select(CashMovement)
                .where(CashMovement.shift_id == shift_id)
                .order_by(CashMovement.id)
            ).all()
        )


def _count(app: AppContainer, model: type[object]) -> int:
    with app.db.read() as session:
        return int(session.scalar(select(func.count()).select_from(model)) or 0)


def test_four_way_split_records_each_tender_and_only_cash_moves_the_drawer(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="930001", price="100.00")
    stock_in(app, actor, product_id, qty="10", cost="40.00")
    shift_id = open_shift(app, actor, opening_float="500")
    cart = _cart(app, actor, "930001", "2")

    result = app.sales.post_sale(
        actor,
        cart,
        payment_type="cash",
        payments=[
            PaymentInput("cash", Money("60.00")),
            PaymentInput("card", Money("50.00"), "CARD-01"),
            PaymentInput("wallet", Money("30.00"), "WALLET-01"),
            PaymentInput("instapay", Money("60.00"), "IP-01"),
        ],
    )

    assert result.total == Money("200.00")
    assert result.paid_total == Money("200.00")
    assert result.due_total == Money.zero()
    assert result.change_amount == Money.zero()

    payments = _payments(app, result.sale_id)
    assert [(p.direction, p.method, p.amount, p.reference) for p in payments] == [
        ("in", "cash", Money("60.00"), ""),
        ("in", "card", Money("50.00"), "CARD-01"),
        ("in", "wallet", Money("30.00"), "WALLET-01"),
        ("in", "instapay", Money("60.00"), "IP-01"),
    ]
    assert all(p.change_amount == Money.zero() for p in payments)

    movements = _cash_movements(app, shift_id)
    assert len(movements) == 1
    assert movements[0].direction == "in"
    assert movements[0].category == "sale"
    assert movements[0].amount == Money("60.00")

    detail = app.sales.get_sale(result.sale_id, actor=actor)
    assert detail.paid_total == Money("200.00")
    assert detail.change_amount == Money.zero()
    assert detail.payments == (
        ("cash", Money("60.00")),
        ("card", Money("50.00")),
        ("wallet", Money("30.00")),
        ("instapay", Money("60.00")),
    )

    summary = app.cash.current_shift(actor=actor)
    assert summary is not None
    assert summary.expected_cash == Money("560.00")
    assert summary.sales_total == Money("200.00")
    assert summary.sales_count == 1
    assert summary.tender_totals == (
        ("cash", Money("60.00")),
        ("card", Money("50.00")),
        ("wallet", Money("30.00")),
        ("instapay", Money("60.00")),
    )
    assert summary.tender_breakdown == summary.tender_totals

    today = app.clock.today().isoformat()
    dashboard = app.dashboard.operations(actor, date_from=today, date_to=today)
    receipt_rows = {
        (row.source, row.method): (row.amount, row.count) for row in dashboard.daily.receipts
    }
    assert receipt_rows == {
        ("sale", "cash"): (Money("60.00"), 1),
        ("sale", "card"): (Money("50.00"), 1),
        ("sale", "wallet"): (Money("30.00"), 1),
        ("sale", "instapay"): (Money("60.00"), 1),
    }

    with app.db.read() as session:
        audit = session.scalar(
            select(AuditLog).where(AuditLog.action == "sale.post").order_by(AuditLog.id.desc())
        )
        assert audit is not None
        assert audit.after_json is not None
        assert '"paid":"200.0000"' in audit.after_json


def test_cash_overpayment_in_a_split_is_change_and_only_applied_cash_is_recorded(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="930002", price="100.00")
    stock_in(app, actor, product_id, qty="10", cost="40.00")
    shift_id = open_shift(app, actor, opening_float="500")
    cart = _cart(app, actor, "930002")

    result = app.sales.post_sale(
        actor,
        cart,
        payment_type="cash",
        payments=[
            PaymentInput("card", Money("40.00"), "CARD-02"),
            PaymentInput("cash", Money("100.00")),
        ],
    )

    assert result.total == Money("100.00")
    assert result.paid_total == Money("100.00")
    assert result.due_total == Money.zero()
    assert result.change_amount == Money("40.00")

    payments = _payments(app, result.sale_id)
    assert [(p.method, p.amount, p.tendered, p.change_amount, p.reference) for p in payments] == [
        ("card", Money("40.00"), Money("40.00"), Money.zero(), "CARD-02"),
        ("cash", Money("60.00"), Money("100.00"), Money("40.00"), ""),
    ]
    movements = _cash_movements(app, shift_id)
    assert len(movements) == 1
    assert movements[0].category == "sale"
    assert movements[0].amount == Money("60.00")
    summary = app.cash.current_shift(actor=actor)
    assert summary is not None
    assert summary.expected_cash == Money("560.00")
    assert summary.tender_totals == (
        ("cash", Money("60.00")),
        ("card", Money("40.00")),
    )

    detail = app.sales.get_sale(result.sale_id, actor=actor)
    assert detail.change_amount == Money("40.00")


def test_split_payment_validation_never_leaves_a_partial_sale(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="930003", price="50.00")
    stock_in(app, actor, product_id, qty="10", cost="20.00")
    open_shift(app, actor)
    customer_id = add_customer(app, actor)

    invalid_payments = [
        [PaymentInput("cheque", Money("50.00"))],
        [PaymentInput("cash", Money("0.00"))],
        [PaymentInput("cash", Money("-5.00"))],
        [PaymentInput("card", Money("60.00"))],
        [PaymentInput("cash", Money("50.00")), PaymentInput("card", Money("1.00"))],
        [PaymentInput("cash", Money("20.00"))],
        [],
    ]
    for payments in invalid_payments:
        cart = _cart(app, actor, "930003")
        with pytest.raises(ValidationError):
            app.sales.post_sale(actor, cart, payment_type="cash", payments=payments)

    cart = _cart(app, actor, "930003")
    with pytest.raises(ValidationError):
        app.sales.post_sale(
            actor,
            cart,
            payment_type="cash",
            payments=[PaymentInput("cash", Money("50.00"))],
            tendered=Money("50.00"),
        )
    with pytest.raises(ValidationError):
        app.sales.post_sale(
            actor,
            cart,
            payment_type="credit",
            customer_id=customer_id,
            payments=[PaymentInput("cash", Money("20.00"))],
            down_payment=Money("20.00"),
        )
    with pytest.raises(ValidationError):
        app.sales.post_sale(
            actor,
            cart,
            payment_type="credit",
            payments=[],
            customer_id=customer_id,
            tendered=Money("0"),
        )

    assert _count(app, Sale) == 0
    assert _count(app, SaleItem) == 0
    assert _count(app, Payment) == 0
    assert _count(app, CashMovement) == 0
    batches = app.inventory.list_batches(product_id=product_id, actor=actor)
    assert sum((row.qty_on_hand for row in batches), Quantity.zero()) == Quantity("10")


def test_credit_split_payment_allocates_down_payment_then_receivable(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="930004", price="100.00")
    stock_in(app, actor, product_id, qty="10", cost="40.00")
    shift_id = open_shift(app, actor, opening_float="500")
    customer_id = add_customer(app, actor, credit_limit="1000")
    cart = _cart(app, actor, "930004")

    result = app.sales.post_sale(
        actor,
        cart,
        payment_type="credit",
        customer_id=customer_id,
        payments=[
            PaymentInput("card", Money("30.00"), "CARD-04"),
            PaymentInput("cash", Money("20.00")),
        ],
    )

    assert result.total == Money("100.00")
    assert result.paid_total == Money("50.00")
    assert result.due_total == Money("50.00")
    assert result.change_amount == Money.zero()
    detail = app.sales.get_sale(result.sale_id, actor=actor)
    assert detail.type == "credit"
    assert detail.payment_status == "partial"
    assert detail.payments == (("card", Money("30.00")), ("cash", Money("20.00")))

    movements = _cash_movements(app, shift_id)
    assert len(movements) == 1
    assert movements[0].category == "sale_down_payment"
    assert movements[0].amount == Money("20.00")

    customer = next(
        row for row in app.customers.list_customers(actor=actor) if row.id == customer_id
    )
    assert customer.balance == Money("50.00")
    with app.db.read() as session:
        ledger = session.scalars(
            select(CustomerLedger).where(CustomerLedger.customer_id == customer_id)
        ).all()
        assert len(ledger) == 1
        assert ledger[0].entry_type == "sale"
        assert ledger[0].debit == Money("100.00")
        assert ledger[0].credit == Money("50.00")
        assert ledger[0].ref_id == result.sale_id


def test_empty_explicit_payments_on_credit_sale_is_full_credit(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="930005", price="60.00")
    stock_in(app, actor, product_id, qty="5", cost="20.00")
    shift_id = open_shift(app, actor)
    customer_id = add_customer(app, actor)
    cart = _cart(app, actor, "930005")

    result = app.sales.post_sale(
        actor,
        cart,
        payment_type="credit",
        customer_id=customer_id,
        payments=[],
    )
    assert result.paid_total == Money.zero()
    assert result.due_total == Money("60.00")
    assert _payments(app, result.sale_id) == []
    assert _cash_movements(app, shift_id) == []
    detail = app.sales.get_sale(result.sale_id, actor=actor)
    assert detail.payment_status == "unpaid"


def test_legacy_cash_tendered_and_credit_down_payment_still_work(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="930006", price="40.00")
    stock_in(app, actor, product_id, qty="10", cost="10.00")
    shift_id = open_shift(app, actor, opening_float="100")
    customer_id = add_customer(app, actor)

    cash = app.sales.post_sale(
        actor, _cart(app, actor, "930006"), payment_type="cash", tendered=Money("100.00")
    )
    assert cash.paid_total == Money("40.00")
    assert cash.change_amount == Money("60.00")
    cash_payments = _payments(app, cash.sale_id)
    assert len(cash_payments) == 1
    assert cash_payments[0].method == "cash"
    assert cash_payments[0].tendered == Money("100.00")
    assert cash_payments[0].change_amount == Money("60.00")

    credit = app.sales.post_sale(
        actor,
        _cart(app, actor, "930006"),
        payment_type="credit",
        customer_id=customer_id,
        down_payment=Money("15.00"),
    )
    assert credit.paid_total == Money("15.00")
    assert credit.due_total == Money("25.00")
    credit_payments = _payments(app, credit.sale_id)
    assert [(p.method, p.amount, p.change_amount) for p in credit_payments] == [
        ("cash", Money("15.00"), Money.zero())
    ]
    movements = _cash_movements(app, shift_id)
    assert [(m.category, m.amount) for m in movements] == [
        ("sale", Money("40.00")),
        ("sale_down_payment", Money("15.00")),
    ]
