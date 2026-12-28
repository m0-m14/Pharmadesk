"""P1 return reversal: posted sale returns are reversed, never deleted."""

from __future__ import annotations

import json

import pytest
from sqlalchemy import func, select
from tests.support import (
    add_customer,
    add_product,
    add_supplier,
    open_shift,
    stock_in,
    user_with_role,
)

from pharmadesk.application.dto import BatchRow, ReturnLineInput, SaleDetail
from pharmadesk.application.errors import ShiftRequiredError, ValidationError
from pharmadesk.application.permissions import Actor, PermissionDeniedError
from pharmadesk.application.sql_utils import money_from_sum
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.infrastructure.persistence.models import (
    AuditLog,
    CashMovement,
    CustomerLedger,
    Payment,
    SaleReturn,
    StockMovement,
)


def _app(container: object) -> AppContainer:
    assert isinstance(container, AppContainer)
    return container


def _actor(admin: object) -> Actor:
    assert isinstance(admin, Actor)
    return admin


def _cash_sale(
    app: AppContainer,
    actor: Actor,
    *,
    barcodes: tuple[str, ...],
    quantity: str = "4",
    discount: str | None = None,
) -> int:
    cart = app.pos.new_cart()
    for barcode in barcodes:
        app.pos.scan(actor, cart, barcode, Quantity(quantity))
    if discount is not None:
        app.pos.set_invoice_discount(actor, cart, Money(discount))
    return app.sales.post_sale(actor, cart, payment_type="cash", tendered=Money("500")).sale_id


def _credit_sale(
    app: AppContainer,
    actor: Actor,
    *,
    barcode: str,
    quantity: str,
    customer_id: int,
    down_payment: str = "0",
) -> int:
    cart = app.pos.new_cart()
    app.pos.scan(actor, cart, barcode, Quantity(quantity))
    return app.sales.post_sale(
        actor,
        cart,
        payment_type="credit",
        customer_id=customer_id,
        down_payment=Money(down_payment),
    ).sale_id


def _return(
    app: AppContainer,
    actor: Actor,
    *,
    sale_id: int,
    lines: list[ReturnLineInput],
    refund_mode: str = "cash",
    reason: str = "مرتجع بيع اختبار",
) -> int:
    return app.sales.return_sale(
        actor,
        sale_id=sale_id,
        lines=lines,
        refund_mode=refund_mode,
        reason=reason,
    )


def _batch(app: AppContainer, actor: Actor, product_id: int, batch_no: str) -> BatchRow:
    rows = app.inventory.list_batches(product_id=product_id, actor=actor, include_empty=True)
    return next(row for row in rows if row.batch_no == batch_no)


def _payment_count(app: AppContainer, sale_id: int) -> int:
    with app.db.read() as session:
        return int(
            session.scalar(
                select(func.count()).select_from(Payment).where(Payment.sale_id == sale_id)
            )
            or 0
        )


def _payment_out_total(app: AppContainer, sale_id: int) -> Money:
    with app.db.read() as session:
        total = session.scalar(
            select(func.coalesce(func.sum(Payment.amount), 0)).where(
                Payment.sale_id == sale_id,
                Payment.direction == "out",
            )
        )
    return money_from_sum(total)


def _count(app: AppContainer, model: type[object], *conditions: object) -> int:
    with app.db.read() as session:
        statement = select(func.count()).select_from(model)
        for condition in conditions:
            statement = statement.where(condition)
        return int(session.scalar(statement) or 0)


def _latest_reverse_audit(app: AppContainer) -> AuditLog:
    with app.db.read() as session:
        entry = session.scalar(
            select(AuditLog)
            .where(AuditLog.action == "sale.return.reverse")
            .order_by(AuditLog.id.desc())
            .limit(1)
        )
        assert entry is not None
        return entry


def _latest_return_audit(app: AppContainer) -> dict[str, object]:
    with app.db.read() as session:
        entry = session.scalar(
            select(AuditLog)
            .where(AuditLog.action == "sale.return")
            .order_by(AuditLog.id.desc())
            .limit(1)
        )
        assert entry is not None and entry.after_json is not None
        return json.loads(entry.after_json)


def _customer_balance(app: AppContainer, customer_id: int) -> Money:
    return next(
        row.balance
        for row in app.customers.list_customers(actor=app.require_actor())
        if row.id == customer_id
    )


def _sale_detail(app: AppContainer, actor: Actor, sale_id: int) -> SaleDetail:
    return app.sales.get_sale(sale_id, actor=actor)


def test_reverse_cash_sale_return_restores_stock_cash_audit_and_is_idempotent(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="870001", price="25.00")
    stock_in(app, actor, product_id, qty="10", cost="10.00", batch_no="SR-1")
    shift_id = open_shift(app, actor, opening_float="500")
    sale_id = _cash_sale(app, actor, barcodes=("870001",))
    detail = _sale_detail(app, actor, sale_id)
    assert detail.total == Money("100")
    assert detail.paid_total == Money("100")
    assert app.sales.expected_cash_for_shift(shift_id, actor=actor) == Money("600")

    return_id = _return(
        app,
        actor,
        sale_id=sale_id,
        lines=[ReturnLineInput(sale_item_id=detail.lines[0].id, qty_units=Quantity("1"))],
        reason="مرتجع بحاجة لمراجعة",
    )
    assert _batch(app, actor, product_id, "SR-1").qty_on_hand == Quantity("7")
    assert _batch(app, actor, product_id, "SR-1").status == "quarantined"
    assert app.sales.expected_cash_for_shift(shift_id, actor=actor) == Money("575")
    assert _payment_count(app, sale_id) == 2
    assert _payment_out_total(app, sale_id) == Money("25")

    row = app.sales.list_sale_returns(actor=actor, sale_id=sale_id)[0]
    assert row.id == return_id
    assert row.status == "posted"
    assert row.total == Money("25")
    assert row.refund_mode == "cash"
    assert row.refund_amount == Money("25")
    assert row.reason == "مرتجع بحاجة لمراجعة"
    assert row.reversal_reason == ""
    assert row.reversed_at is None
    assert row.user_name == actor.full_name

    with pytest.raises(ValidationError, match="سبب عكس"):
        app.sales.reverse_sale_return(actor, return_id, reason="   ")
    assert app.sales.list_sale_returns(actor=actor, sale_id=sale_id)[0].status == "posted"
    assert _count(app, AuditLog, AuditLog.action == "sale.return.reverse") == 0

    reversed_id = app.sales.reverse_sale_return(
        actor, return_id, reason="عكس المرتجع بعد مراجعة المستند"
    )
    assert reversed_id == return_id

    batch = _batch(app, actor, product_id, "SR-1")
    assert batch.qty_on_hand == Quantity("6")
    assert batch.status == "quarantined"
    assert app.catalog.get_product(product_id, actor=actor).on_hand == Quantity("6")
    assert app.sales.expected_cash_for_shift(shift_id, actor=actor) == Money("600")
    # The refund Payment is an immutable original document; reversal posts an
    # offsetting cash-in Payment row plus the cash-in CashMovement.
    assert _payment_count(app, sale_id) == 3
    assert _payment_out_total(app, sale_id) == Money("25")
    with app.db.read() as session:
        offsetting = session.scalars(
            select(Payment).where(Payment.sale_id == sale_id).order_by(Payment.id.desc()).limit(1)
        ).one()
        assert offsetting.direction == "in"
        assert offsetting.method == "cash"
        assert offsetting.amount == Money("25")

    after = _sale_detail(app, actor, sale_id)
    assert after.lines[0].returned_base == Quantity.zero()
    assert after.due_total == Money.zero()
    assert after.paid_total == Money("100")
    assert after.payment_status == "paid"

    with app.db.read() as session:
        movement = session.scalar(
            select(StockMovement)
            .where(StockMovement.movement_type == "sale_return_reversal")
            .order_by(StockMovement.id.desc())
            .limit(1)
        )
        assert movement is not None
        assert movement.qty_delta_base == Quantity("-1")
        assert movement.unit_cost_base == Money("10")
        assert movement.ref_type == "sale_return"
        assert movement.ref_id == return_id
        assert movement.shift_id == shift_id
        cash_movement = session.scalar(
            select(CashMovement)
            .where(CashMovement.category == "sale_return_reversal")
            .order_by(CashMovement.id.desc())
            .limit(1)
        )
        assert cash_movement is not None
        assert cash_movement.direction == "in"
        assert cash_movement.amount == Money("25")
        assert cash_movement.ref_type == "sale_return"
        assert cash_movement.ref_id == return_id
        assert cash_movement.shift_id == shift_id

    reversed_row = app.sales.list_sale_returns(actor=actor, sale_id=sale_id)[0]
    assert reversed_row.status == "reversed"
    assert reversed_row.reversed_at is not None
    assert reversed_row.reversal_reason == "عكس المرتجع بعد مراجعة المستند"
    assert reversed_row.reason == "مرتجع بحاجة لمراجعة"

    audit = _latest_reverse_audit(app)
    assert audit.reason == "عكس المرتجع بعد مراجعة المستند"
    assert audit.after_json is not None
    payload = json.loads(audit.after_json)
    assert payload["status"] == "reversed"
    assert Money(payload["cash_reversed"]) == Money("25")
    assert Money(payload["receivable_restored"]) == Money.zero()
    assert payload["stock_lines"][0]["batch_status_after"] == "quarantined"

    reversed_at = reversed_row.reversed_at
    snapshot = (
        _count(app, AuditLog),
        _count(app, Payment),
        _count(app, CashMovement),
        _count(app, StockMovement),
        app.sales.expected_cash_for_shift(shift_id, actor=actor),
    )
    assert app.sales.reverse_sale_return(actor, return_id, reason="محاولة تكرار") == return_id
    assert snapshot == (
        _count(app, AuditLog),
        _count(app, Payment),
        _count(app, CashMovement),
        _count(app, StockMovement),
        app.sales.expected_cash_for_shift(shift_id, actor=actor),
    )
    repeated = app.sales.list_sale_returns(actor=actor, sale_id=sale_id)[0]
    assert repeated.reversed_at == reversed_at
    assert repeated.reversal_reason == "عكس المرتجع بعد مراجعة المستند"


def test_reverse_credit_note_return_without_shift_restores_receivable(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="870002", price="25.00")
    stock_in(app, actor, product_id, qty="10", cost="10.00", batch_no="SR-2")
    shift_id = open_shift(app, actor, opening_float="500")
    customer_id = add_customer(app, actor, name="عميل إشعار دائن", credit_limit="1000")
    sale_id = _credit_sale(
        app,
        actor,
        barcode="870002",
        quantity="4",
        customer_id=customer_id,
    )
    detail = _sale_detail(app, actor, sale_id)
    return_id = _return(
        app,
        actor,
        sale_id=sale_id,
        lines=[ReturnLineInput(sale_item_id=detail.lines[0].id, qty_units=Quantity("4"))],
        refund_mode="credit_note",
        reason="مرتجع بإشعار دائن",
    )
    row = app.sales.list_sale_returns(actor=actor, sale_id=sale_id)[0]
    assert row.refund_mode == "credit_note"
    assert row.refund_amount == Money.zero()
    assert row.total == Money("100")
    assert _customer_balance(app, customer_id) == Money.zero()
    assert _sale_detail(app, actor, sale_id).due_total == Money.zero()

    expected = app.sales.expected_cash_for_shift(shift_id, actor=actor)
    assert expected == Money("500")
    app.cash.close_shift(actor, counted_cash=expected, reason="إغلاق قبل عكس إشعار دائن")

    payment_count_before = _count(app, Payment)
    cash_movement_count_before = _count(app, CashMovement)
    assert (
        app.sales.reverse_sale_return(actor, return_id, reason="عكس إشعار دائن بدون وردية")
        == return_id
    )

    after = _sale_detail(app, actor, sale_id)
    assert after.due_total == Money("100")
    assert after.paid_total == Money.zero()
    assert after.payment_status == "unpaid"
    assert after.lines[0].returned_base == Quantity.zero()
    assert _customer_balance(app, customer_id) == Money("100")
    assert app.catalog.get_product(product_id, actor=actor).on_hand == Quantity("6")
    batch = _batch(app, actor, product_id, "SR-2")
    assert batch.qty_on_hand == Quantity("6")
    assert batch.status == "quarantined"
    assert _count(app, Payment) == payment_count_before
    assert _count(app, CashMovement) == cash_movement_count_before
    with app.db.read() as session:
        entry = session.scalar(select(CustomerLedger).order_by(CustomerLedger.id.desc()).limit(1))
        assert entry is not None
        assert entry.entry_type == "return_reversal"
        assert entry.debit == Money("100")
        assert entry.credit == Money.zero()
        assert entry.ref_id == return_id
    assert app.sales.list_sale_returns(actor=actor, sale_id=sale_id)[0].status == "reversed"


def test_reverse_mixed_down_payment_return_restores_due_customer_and_cash(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="870003", price="25.00")
    stock_in(app, actor, product_id, qty="10", cost="10.00", batch_no="SR-3")
    shift_id = open_shift(app, actor, opening_float="500")
    customer_id = add_customer(app, actor, name="عميل دفعة وعكس", credit_limit="1000")
    sale_id = _credit_sale(
        app,
        actor,
        barcode="870003",
        quantity="4",
        customer_id=customer_id,
        down_payment="30",
    )
    detail = _sale_detail(app, actor, sale_id)
    assert detail.paid_total == Money("30")
    assert detail.due_total == Money("70")
    return_id = _return(
        app,
        actor,
        sale_id=sale_id,
        lines=[ReturnLineInput(sale_item_id=detail.lines[0].id, qty_units=Quantity("4"))],
        reason="مرتجع كامل لفاتورة بدفعة",
    )
    row = app.sales.list_sale_returns(actor=actor, sale_id=sale_id)[0]
    assert row.total == Money("100")
    assert row.refund_amount == Money("30")
    assert _sale_detail(app, actor, sale_id).due_total == Money.zero()
    assert _customer_balance(app, customer_id) == Money.zero()
    assert app.sales.expected_cash_for_shift(shift_id, actor=actor) == Money("500")

    assert (
        app.sales.reverse_sale_return(actor, return_id, reason="عكس مرتجع الدفعة المقدمة")
        == return_id
    )

    after = _sale_detail(app, actor, sale_id)
    assert after.total == Money("100")
    assert after.paid_total == Money("30")
    assert after.due_total == Money("70")
    assert after.payment_status == "partial"
    assert _customer_balance(app, customer_id) == Money("70")
    assert app.sales.expected_cash_for_shift(shift_id, actor=actor) == Money("530")
    assert _payment_out_total(app, sale_id) == Money("30")
    with app.db.read() as session:
        ledger = session.scalar(select(CustomerLedger).order_by(CustomerLedger.id.desc()).limit(1))
        assert ledger is not None
        assert ledger.entry_type == "return_reversal"
        assert ledger.debit == Money("70")
        assert ledger.ref_id == return_id
        movement = session.scalar(
            select(CashMovement)
            .where(CashMovement.category == "sale_return_reversal")
            .order_by(CashMovement.id.desc())
            .limit(1)
        )
        assert movement is not None
        assert movement.direction == "in"
        assert movement.amount == Money("30")


def test_reverse_rejects_document_with_any_destroy_line_without_partial_effect(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    first_product = add_product(app, actor, barcode="870004", price="25.00")
    second_product = add_product(app, actor, barcode="870005", price="25.00")
    supplier_id = add_supplier(app, actor, name="مورد اختبار الإتلاف")
    stock_in(
        app,
        actor,
        first_product,
        qty="5",
        cost="10.00",
        batch_no="SR-D1",
        supplier_id=supplier_id,
    )
    stock_in(
        app,
        actor,
        second_product,
        qty="5",
        cost="10.00",
        batch_no="SR-D2",
        supplier_id=supplier_id,
    )
    shift_id = open_shift(app, actor, opening_float="500")
    sale_id = _cash_sale(app, actor, barcodes=("870004", "870005"), quantity="1")
    detail = _sale_detail(app, actor, sale_id)
    assert len(detail.lines) == 2
    return_id = _return(
        app,
        actor,
        sale_id=sale_id,
        lines=[
            ReturnLineInput(
                sale_item_id=detail.lines[0].id,
                qty_units=Quantity("1"),
                disposition="quarantine",
            ),
            ReturnLineInput(
                sale_item_id=detail.lines[1].id,
                qty_units=Quantity("1"),
                disposition="destroy",
            ),
        ],
        reason="مرتجع مختلط فيه إتلاف",
    )
    assert _batch(app, actor, first_product, "SR-D1").qty_on_hand == Quantity("5")
    assert _batch(app, actor, first_product, "SR-D1").status == "quarantined"
    assert _batch(app, actor, second_product, "SR-D2").qty_on_hand == Quantity("4")
    assert app.sales.expected_cash_for_shift(shift_id, actor=actor) == Money("500")

    movements_before = _count(app, StockMovement)
    cash_before = _count(app, CashMovement)
    with pytest.raises(ValidationError, match="إتلاف"):
        app.sales.reverse_sale_return(actor, return_id, reason="محاولة عكس مختلط")

    assert _batch(app, actor, first_product, "SR-D1").qty_on_hand == Quantity("5")
    assert _batch(app, actor, first_product, "SR-D1").status == "quarantined"
    assert _batch(app, actor, second_product, "SR-D2").qty_on_hand == Quantity("4")
    assert app.sales.expected_cash_for_shift(shift_id, actor=actor) == Money("500")
    assert _count(app, StockMovement) == movements_before
    assert _count(app, CashMovement) == cash_before
    assert _count(app, AuditLog, AuditLog.action == "sale.return.reverse") == 0
    assert _count(app, SaleReturn, SaleReturn.status == "posted") == 1
    after = _sale_detail(app, actor, sale_id)
    assert tuple(line.returned_base for line in after.lines) == (Quantity("1"), Quantity("1"))


def test_reverse_cash_return_requires_open_shift_then_succeeds_in_new_shift(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="870006", price="25.00")
    stock_in(app, actor, product_id, qty="10", cost="10.00", batch_no="SR-6")
    shift_id = open_shift(app, actor, opening_float="500")
    sale_id = _cash_sale(app, actor, barcodes=("870006",))
    detail = _sale_detail(app, actor, sale_id)
    return_id = _return(
        app,
        actor,
        sale_id=sale_id,
        lines=[ReturnLineInput(sale_item_id=detail.lines[0].id, qty_units=Quantity("1"))],
        reason="مرتجع قبل إغلاق الوردية",
    )
    expected = app.sales.expected_cash_for_shift(shift_id, actor=actor)
    assert expected == Money("575")
    app.cash.close_shift(actor, counted_cash=expected, reason="إغلاق قبل العكس")

    with pytest.raises(ShiftRequiredError, match="وردية"):
        app.sales.reverse_sale_return(actor, return_id, reason="عكس بلا وردية")
    assert app.sales.list_sale_returns(actor=actor, sale_id=sale_id)[0].status == "posted"
    assert _batch(app, actor, product_id, "SR-6").qty_on_hand == Quantity("7")
    assert app.sales.expected_cash_for_shift(shift_id, actor=actor) == Money("575")
    assert _count(app, AuditLog, AuditLog.action == "sale.return.reverse") == 0
    assert _count(app, CashMovement, CashMovement.category == "sale_return_reversal") == 0

    new_shift_id = open_shift(app, actor, opening_float="300")
    assert new_shift_id != shift_id
    assert (
        app.sales.reverse_sale_return(actor, return_id, reason="عكس بعد فتح وردية جديدة")
        == return_id
    )
    assert _batch(app, actor, product_id, "SR-6").qty_on_hand == Quantity("6")
    assert app.sales.expected_cash_for_shift(shift_id, actor=actor) == Money("575")
    assert app.sales.expected_cash_for_shift(new_shift_id, actor=actor) == Money("325")
    with app.db.read() as session:
        cash_movement = session.scalar(
            select(CashMovement)
            .where(CashMovement.category == "sale_return_reversal")
            .order_by(CashMovement.id.desc())
            .limit(1)
        )
        assert cash_movement is not None
        assert cash_movement.shift_id == new_shift_id


def test_reverse_sale_return_requires_reverse_permission(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="870007", price="25.00")
    stock_in(app, actor, product_id, qty="10", cost="10.00", batch_no="SR-7")
    shift_id = open_shift(app, actor, opening_float="500")
    sale_id = _cash_sale(app, actor, barcodes=("870007",))
    detail = _sale_detail(app, actor, sale_id)
    return_id = _return(
        app,
        actor,
        sale_id=sale_id,
        lines=[ReturnLineInput(sale_item_id=detail.lines[0].id, qty_units=Quantity("1"))],
        reason="مرتجع لاختبار الصلاحية",
    )
    allowed_order = app.sales.list_sale_returns(actor=actor, sale_id=sale_id)[0].status == "posted"
    assert allowed_order

    cashier = user_with_role(app, actor, username="reverse_cashier", role_code="CASHIER")
    pharmacist = user_with_role(app, actor, username="reverse_pharmacist", role_code="PHARMACIST")
    for denied_actor in (cashier, pharmacist):
        assert app.sales.list_sale_returns(actor=denied_actor, sale_id=sale_id)[0].id == return_id
        with pytest.raises(PermissionDeniedError):
            app.sales.reverse_sale_return(denied_actor, return_id, reason="غير مصرح")
        assert app.sales.list_sale_returns(actor=actor, sale_id=sale_id)[0].status == "posted"
        assert _batch(app, actor, product_id, "SR-7").qty_on_hand == Quantity("7")
        assert app.sales.expected_cash_for_shift(shift_id, actor=actor) == Money("575")
        assert _count(app, AuditLog, AuditLog.action == "sale.return.reverse") == 0

    assert app.sales.reverse_sale_return(actor, return_id, reason="عكس بصلاحية المدير") == return_id
    assert app.sales.list_sale_returns(actor=actor, sale_id=sale_id)[0].status == "reversed"


def test_re_return_after_reversal_uses_posted_only_quantity_and_cash_totals(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="870008", price="25.00")
    stock_in(app, actor, product_id, qty="10", cost="10.00", batch_no="SR-8")
    shift_id = open_shift(app, actor, opening_float="500")
    sale_id = _cash_sale(app, actor, barcodes=("870008",), discount="10")
    detail = _sale_detail(app, actor, sale_id)
    assert detail.total == Money("90")
    assert app.sales.expected_cash_for_shift(shift_id, actor=actor) == Money("590")
    first_return = _return(
        app,
        actor,
        sale_id=sale_id,
        lines=[ReturnLineInput(sale_item_id=detail.lines[0].id, qty_units=Quantity("1"))],
        reason="مرتجع جزئي أول",
    )
    assert app.sales.expected_cash_for_shift(shift_id, actor=actor) == Money("567.50")
    assert (
        app.sales.reverse_sale_return(actor, first_return, reason="عكس المرتجع الجزئي")
        == first_return
    )
    assert _sale_detail(app, actor, sale_id).lines[0].returned_base == Quantity.zero()
    assert app.sales.expected_cash_for_shift(shift_id, actor=actor) == Money("590")

    second_return = _return(
        app,
        actor,
        sale_id=sale_id,
        lines=[ReturnLineInput(sale_item_id=detail.lines[0].id, qty_units=Quantity("4"))],
        reason="مرتجع كامل بعد العكس",
    )
    assert second_return != first_return
    after = _sale_detail(app, actor, sale_id)
    assert after.lines[0].returned_base == Quantity("4")
    assert app.sales.expected_cash_for_shift(shift_id, actor=actor) == Money("500")
    assert _payment_out_total(app, sale_id) == Money("112.50")
    rows = app.sales.list_sale_returns(actor=actor, sale_id=sale_id)
    assert [(row.id, row.status) for row in rows] == [
        (second_return, "posted"),
        (first_return, "reversed"),
    ]
    assert rows[0].total == Money("90")
    assert rows[0].refund_amount == Money("90")
    audit = _latest_return_audit(app)
    assert Money(str(audit["previous_cash_refund"])) == Money.zero()
    assert Money(str(audit["refundable_cash_before"])) == Money("90")
    assert Money(str(audit["lines"][0]["refund_now"])) == Money("90")  # type: ignore[index]
    assert _batch(app, actor, product_id, "SR-8").qty_on_hand == Quantity("10")
