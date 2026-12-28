"""Phase 6A: supplier payables, allocations, reversals, statements and aging."""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import func, select
from tests.support import (
    add_product,
    add_supplier,
    open_shift,
    user_with_role,
)

from pharmadesk.application.dto import (
    CashMovementRow,
    PurchaseLineInput,
    SupplierAccount,
)
from pharmadesk.application.errors import ValidationError
from pharmadesk.application.permissions import Actor, PermissionDeniedError
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.infrastructure.persistence.models import (
    SupplierLedger,
    SupplierPayment,
    SupplierPaymentAllocation,
)
from pharmadesk.infrastructure.persistence.session import local_today_iso

METHODS = ("cash", "card", "transfer", "cheque", "wallet")


def _app(container: object) -> AppContainer:
    assert isinstance(container, AppContainer)
    return container


def _actor(admin: object) -> Actor:
    assert isinstance(admin, Actor)
    return admin


def _product(app: AppContainer, actor: Actor, barcode: str, price: str = "30.00") -> int:
    return add_product(app, actor, barcode=barcode, price=price, min_stock="1")


def _unit_id(app: AppContainer, actor: Actor, product_id: int) -> int:
    detail = app.catalog.get_product(product_id, actor=actor)
    return next(unit.id for unit in detail.units if unit.is_default_sale)


def _purchase(
    app: AppContainer,
    actor: Actor,
    supplier_id: int,
    *,
    qty: str = "10",
    cost: str = "10.00",
    barcode: str = "123456",
    batch_no: str = "B-001",
    invoice_date: str | None = None,
    due_date: str | None = None,
    paid_at_purchase: str | None = None,
    payment_method: str = "cash",
    auto_post: bool = True,
) -> int:
    product_id = _product(app, actor, barcode)
    return app.purchasing.create_purchase(
        actor,
        supplier_id=supplier_id,
        invoice_date=invoice_date or local_today_iso(app.clock),
        items=[
            PurchaseLineInput(
                product_id=product_id,
                unit_id=_unit_id(app, actor, product_id),
                qty_units=Quantity(qty),
                unit_cost=Money(cost),
                batch_no=batch_no,
                expiry_date="2035-12-31",
            )
        ],
        auto_post=auto_post,
        due_date=due_date,
        paid_at_purchase=Money(paid_at_purchase) if paid_at_purchase else None,
        payment_method=payment_method,
    )


def _supplier(app: AppContainer, actor: Actor, *, name: str = "مورد اختبار") -> int:
    return add_supplier(app, actor, name=name)


def _balance(app: AppContainer, actor: Actor, supplier_id: int) -> Money:
    return next(
        row.balance for row in app.purchasing.list_suppliers(actor=actor) if row.id == supplier_id
    )


def _payment_count(app: AppContainer, actor: Actor, supplier_id: int) -> int:
    return len(app.purchasing.list_supplier_payments(supplier_id, actor=actor))


def _cash_rows(app: AppContainer, actor: Actor, shift_id: int) -> list[CashMovementRow]:
    return [
        row
        for row in app.cash.list_movements(actor=actor, shift_id=shift_id)
        if row.category in {"supplier_payment", "supplier_payment_reversal"}
    ]


def _ledger_count(app: AppContainer, supplier_id: int) -> int:
    with app.db.read() as session:
        count = session.scalar(
            select(func.count(SupplierLedger.id)).where(SupplierLedger.supplier_id == supplier_id)
        )
    return int(count or 0)


def _invoice(app: AppContainer, actor: Actor, invoice_id: int):
    return app.purchasing.get_invoice(invoice_id, actor=actor)


# --------------------------------------------------------------- purchases
def test_cash_paid_at_purchase_creates_payment_and_cash_movement(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    shift_id = open_shift(app, actor)
    supplier_id = _supplier(app, actor)
    invoice_id = _purchase(
        app,
        actor,
        supplier_id,
        qty="10",
        cost="10.00",
        paid_at_purchase="40.00",
        payment_method="cash",
    )

    detail = _invoice(app, actor, invoice_id)
    assert detail.total == Money("100.00")
    assert detail.paid_total == Money("40.00")
    assert detail.paid_at_purchase == Money("40.00")
    assert detail.due_total == Money("60.00")
    assert detail.payment_status == "partial"
    assert _balance(app, actor, supplier_id) == Money("60.00")

    payments = app.purchasing.list_supplier_payments(supplier_id, actor=actor)
    assert len(payments) == 1
    assert payments[0].amount == Money("40.00")
    assert payments[0].allocated_total == Money("40.00")
    assert payments[0].unallocated_total == Money.zero()
    assert payments[0].method == "cash"

    rows = _cash_rows(app, actor, shift_id)
    assert len(rows) == 1
    assert rows[0].direction == "out"
    assert rows[0].amount == Money("40.00")
    assert app.cash.shift_summary(shift_id, actor=actor).expected_cash == Money("460.00")


def test_credit_purchase_has_no_cash_movement(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    supplier_id = _supplier(app, actor)
    invoice_id = _purchase(app, actor, supplier_id)
    detail = _invoice(app, actor, invoice_id)
    assert detail.due_total == Money("100.00")
    assert detail.payment_status == "unpaid"
    assert _balance(app, actor, supplier_id) == Money("100.00")
    assert app.purchasing.list_supplier_payments(supplier_id, actor=actor) == []
    assert app.cash.current_shift(actor=actor) is None


def test_draft_paid_at_purchase_waits_for_posting(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    supplier_id = _supplier(app, actor)
    invoice_id = _purchase(
        app,
        actor,
        supplier_id,
        paid_at_purchase="25.00",
        auto_post=False,
    )
    assert app.purchasing.list_supplier_payments(supplier_id, actor=actor) == []
    open_shift(app, actor)
    app.purchasing.post_invoice(actor, invoice_id, reason="ترحيل اختبار")
    detail = _invoice(app, actor, invoice_id)
    assert detail.paid_total == Money("25.00")
    assert _balance(app, actor, supplier_id) == Money("75.00")
    assert len(app.purchasing.list_supplier_payments(supplier_id, actor=actor)) == 1


# ---------------------------------------------------------------- payments
def test_partial_and_full_manual_allocation(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    supplier_id = _supplier(app, actor)
    invoice_id = _purchase(app, actor, supplier_id)
    open_shift(app, actor)

    app.purchasing.pay_supplier(
        actor,
        supplier_id=supplier_id,
        amount=Money("40.00"),
        method="cash",
        manual_allocations=[(invoice_id, Money("40.00"))],
    )
    detail = _invoice(app, actor, invoice_id)
    assert detail.paid_total == Money("40.00")
    assert detail.due_total == Money("60.00")
    assert detail.payment_status == "partial"
    assert _balance(app, actor, supplier_id) == Money("60.00")

    app.purchasing.pay_supplier(
        actor,
        supplier_id=supplier_id,
        amount=Money("60.00"),
        method="card",
        manual_allocations=[(invoice_id, Money("60.00"))],
    )
    detail = _invoice(app, actor, invoice_id)
    assert detail.paid_total == Money("100.00")
    assert detail.due_total == Money.zero()
    assert detail.payment_status == "paid"
    assert _balance(app, actor, supplier_id) == Money.zero()
    assert app.purchasing.list_open_invoices(supplier_id, actor=actor) == []


def test_one_payment_allocated_across_two_invoices(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    supplier_id = _supplier(app, actor)
    first = _purchase(app, actor, supplier_id, barcode="301001", batch_no="M-1")
    second = _purchase(app, actor, supplier_id, qty="5", barcode="301002", batch_no="M-2")

    payment_id = app.purchasing.pay_supplier(
        actor,
        supplier_id=supplier_id,
        amount=Money("120.00"),
        method="transfer",
        manual_allocations=[(first, Money("100.00")), (second, Money("20.00"))],
    )
    assert payment_id > 0
    assert _invoice(app, actor, first).payment_status == "paid"
    second_detail = _invoice(app, actor, second)
    assert second_detail.paid_total == Money("20.00")
    assert second_detail.due_total == Money("30.00")
    assert second_detail.payment_status == "partial"
    assert _balance(app, actor, supplier_id) == Money("30.00")

    rows = app.purchasing.list_supplier_payments(supplier_id, actor=actor)
    assert len(rows) == 1
    assert rows[0].allocated_total == Money("120.00")
    assert rows[0].unallocated_total == Money.zero()


def test_unallocated_remainder_is_supplier_credit(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    supplier_id = _supplier(app, actor)
    _purchase(app, actor, supplier_id)

    app.purchasing.pay_supplier(
        actor,
        supplier_id=supplier_id,
        amount=Money("150.00"),
        method="transfer",
        notes="دفعة زائدة",
    )
    account = app.purchasing.supplier_account(supplier_id, actor=actor)
    assert isinstance(account, SupplierAccount)
    assert account.balance == Money("-50.00")
    assert account.credit_balance == Money("50.00")
    assert account.total_paid == Money("150.00")

    payments = app.purchasing.list_supplier_payments(supplier_id, actor=actor)
    assert payments[0].unallocated_total == Money("150.00")
    assert payments[0].allocated_total == Money.zero()

    statement = app.purchasing.statement(actor, supplier_id)
    assert statement.closing_balance == Money("-50.00")
    assert any(row.entry_type == "payment" for row in statement.rows)


def test_allocation_cannot_exceed_invoice_due(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    supplier_id = _supplier(app, actor)
    invoice_id = _purchase(app, actor, supplier_id)
    before_ledger = _ledger_count(app, supplier_id)

    with pytest.raises(ValidationError, match="أكبر من المتبقي"):
        app.purchasing.pay_supplier(
            actor,
            supplier_id=supplier_id,
            amount=Money("110.00"),
            method="transfer",
            manual_allocations=[(invoice_id, Money("110.00"))],
        )
    assert _payment_count(app, actor, supplier_id) == 0
    assert _balance(app, actor, supplier_id) == Money("100.00")
    assert _ledger_count(app, supplier_id) == before_ledger


def test_allocation_to_another_supplier_is_rejected(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    supplier_a = _supplier(app, actor, name="مورد أ")
    supplier_b = _supplier(app, actor, name="مورد ب")
    invoice_b = _purchase(app, actor, supplier_b, barcode="302001")

    with pytest.raises(ValidationError, match="لا تتبع هذا المورد"):
        app.purchasing.pay_supplier(
            actor,
            supplier_id=supplier_a,
            amount=Money("50.00"),
            method="transfer",
            manual_allocations=[(invoice_b, Money("50.00"))],
        )
    assert _payment_count(app, actor, supplier_a) == 0


def test_duplicate_allocation_and_total_over_allocation_are_rejected(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    supplier_id = _supplier(app, actor)
    first = _purchase(app, actor, supplier_id, barcode="303001", batch_no="X-1")
    second = _purchase(app, actor, supplier_id, barcode="303002", batch_no="X-2")

    with pytest.raises(ValidationError, match="أكثر من مرة"):
        app.purchasing.pay_supplier(
            actor,
            supplier_id=supplier_id,
            amount=Money("50.00"),
            method="transfer",
            manual_allocations=[(first, Money("20.00")), (first, Money("10.00"))],
        )
    with pytest.raises(ValidationError, match="إجمالي التخصيص"):
        app.purchasing.pay_supplier(
            actor,
            supplier_id=supplier_id,
            amount=Money("50.00"),
            method="transfer",
            manual_allocations=[(first, Money("40.00")), (second, Money("20.00"))],
        )
    assert _payment_count(app, actor, supplier_id) == 0
    assert _balance(app, actor, supplier_id) == Money("200.00")


def test_idempotency_key_prevents_duplicate_payment(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    supplier_id = _supplier(app, actor)
    invoice_id = _purchase(app, actor, supplier_id)
    open_shift(app, actor)

    first = app.purchasing.pay_supplier(
        actor,
        supplier_id=supplier_id,
        amount=Money("30.00"),
        method="cash",
        idempotency_key="pay-once-001",
        manual_allocations=[(invoice_id, Money("30.00"))],
    )
    second = app.purchasing.pay_supplier(
        actor,
        supplier_id=supplier_id,
        amount=Money("30.00"),
        method="cash",
        idempotency_key="pay-once-001",
        manual_allocations=[(invoice_id, Money("30.00"))],
    )
    assert second == first
    assert _payment_count(app, actor, supplier_id) == 1
    assert _invoice(app, actor, invoice_id).paid_total == Money("30.00")
    assert _balance(app, actor, supplier_id) == Money("70.00")
    assert len(app.cash.list_movements(actor=actor)) == 1


# ---------------------------------------------------------------- reversal
def test_cash_payment_reversal_restores_balances_and_cash(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    shift_id = open_shift(app, actor)
    supplier_id = _supplier(app, actor)
    invoice_id = _purchase(app, actor, supplier_id)
    payment_id = app.purchasing.pay_supplier(
        actor,
        supplier_id=supplier_id,
        amount=Money("40.00"),
        method="cash",
        manual_allocations=[(invoice_id, Money("40.00"))],
    )

    app.purchasing.reverse_payment(actor, payment_id, reason="خطأ في المبلغ")
    detail = _invoice(app, actor, invoice_id)
    assert detail.paid_total == Money.zero()
    assert detail.due_total == Money("100.00")
    assert _balance(app, actor, supplier_id) == Money("100.00")
    rows = app.purchasing.list_supplier_payments(supplier_id, actor=actor)
    assert rows[0].status == "reversed"

    statement = app.purchasing.statement(actor, supplier_id)
    assert any(row.entry_type == "payment_reversal" for row in statement.rows)
    assert app.cash.shift_summary(shift_id, actor=actor).expected_cash == Money("500.00")

    # Reversing again is idempotent and writes nothing new.
    ledger_before = _ledger_count(app, supplier_id)
    app.purchasing.reverse_payment(actor, payment_id, reason="إعادة محاولة")
    assert _ledger_count(app, supplier_id) == ledger_before


def test_transfer_reversal_does_not_need_a_shift(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    supplier_id = _supplier(app, actor)
    invoice_id = _purchase(app, actor, supplier_id)
    payment_id = app.purchasing.pay_supplier(
        actor,
        supplier_id=supplier_id,
        amount=Money("100.00"),
        method="transfer",
        manual_allocations=[(invoice_id, Money("100.00"))],
    )
    app.purchasing.reverse_payment(actor, payment_id, reason="مرتجع بنكي")
    assert _balance(app, actor, supplier_id) == Money("100.00")


def test_cash_payment_requires_open_shift_but_transfer_does_not(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    supplier_id = _supplier(app, actor)
    _purchase(app, actor, supplier_id)
    with pytest.raises(ValidationError, match="افتح وردية"):
        app.purchasing.pay_supplier(
            actor,
            supplier_id=supplier_id,
            amount=Money("10.00"),
            method="cash",
        )
    transfer_id = app.purchasing.pay_supplier(
        actor,
        supplier_id=supplier_id,
        amount=Money("10.00"),
        method="transfer",
    )
    assert transfer_id > 0
    assert _balance(app, actor, supplier_id) == Money("90.00")


# -------------------------------------------------------- returns & due math
def test_return_reduces_due_and_caps_later_payment(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    supplier_id = _supplier(app, actor)
    invoice_id = _purchase(app, actor, supplier_id, qty="10", cost="10.00")
    detail = _invoice(app, actor, invoice_id)
    line_id = detail.lines[0].id

    app.purchasing.create_return(
        actor,
        invoice_id=invoice_id,
        lines=[(line_id, Quantity("4"))],
        reason="تالف",
    )
    detail = _invoice(app, actor, invoice_id)
    assert detail.returned_total == Money("40.00")
    assert detail.due_total == Money("60.00")
    assert detail.return_status == "partial"
    assert _balance(app, actor, supplier_id) == Money("60.00")

    with pytest.raises(ValidationError, match="أكبر من المتبقي"):
        app.purchasing.pay_supplier(
            actor,
            supplier_id=supplier_id,
            amount=Money("70.00"),
            method="transfer",
            manual_allocations=[(invoice_id, Money("70.00"))],
        )

    app.purchasing.pay_supplier(
        actor,
        supplier_id=supplier_id,
        amount=Money("60.00"),
        method="transfer",
        manual_allocations=[(invoice_id, Money("60.00"))],
    )
    detail = _invoice(app, actor, invoice_id)
    assert detail.due_total == Money.zero()
    assert detail.paid_total == Money("60.00")
    assert detail.payment_status == "paid"
    assert _balance(app, actor, supplier_id) == Money.zero()


def test_full_return_marks_return_status_without_phantom_due(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    supplier_id = _supplier(app, actor)
    invoice_id = _purchase(app, actor, supplier_id, qty="5", cost="10.00")
    line_id = _invoice(app, actor, invoice_id).lines[0].id
    app.purchasing.create_return(
        actor,
        invoice_id=invoice_id,
        lines=[(line_id, Quantity("5"))],
        reason="إرجاع كامل",
    )
    detail = _invoice(app, actor, invoice_id)
    assert detail.return_status == "full"
    assert detail.due_total == Money.zero()
    assert _balance(app, actor, supplier_id) == Money.zero()
    assert app.purchasing.list_open_invoices(supplier_id, actor=actor) == []


# ------------------------------------------------------- permissions & audit
def test_payment_permissions_are_enforced_in_the_service(container: object, admin: object) -> None:
    app = _app(container)
    owner = _actor(admin)
    supplier_id = _supplier(app, owner)
    _purchase(app, owner, supplier_id)

    cashier = user_with_role(app, owner, username="cashier-pay", role_code="CASHIER")
    storekeeper = user_with_role(app, owner, username="store-pay", role_code="STOREKEEPER")
    pharmacist = user_with_role(app, owner, username="pharm-pay", role_code="PHARMACIST")
    accountant = user_with_role(app, owner, username="account-pay", role_code="ACCOUNTANT")

    for actor in (cashier, storekeeper):
        with pytest.raises(PermissionDeniedError):
            app.purchasing.pay_supplier(
                actor,
                supplier_id=supplier_id,
                amount=Money("10.00"),
                method="transfer",
            )

    pharmacist_payment = app.purchasing.pay_supplier(
        pharmacist,
        supplier_id=supplier_id,
        amount=Money("10.00"),
        method="transfer",
    )
    with pytest.raises(PermissionDeniedError):
        app.purchasing.reverse_payment(pharmacist, pharmacist_payment, reason="محاولة غير مصرح")
    with pytest.raises(PermissionDeniedError):
        app.purchasing.statement_for_export(storekeeper, supplier_id)

    accountant_payment = app.purchasing.pay_supplier(
        accountant,
        supplier_id=supplier_id,
        amount=Money("10.00"),
        method="transfer",
    )
    with pytest.raises(PermissionDeniedError):
        app.purchasing.reverse_payment(accountant, accountant_payment, reason="محاولة محاسب")
    # The accountant can create and export but is not a cash handler.
    assert app.purchasing.statement_for_export(accountant, supplier_id).rows
    with pytest.raises(PermissionDeniedError):
        app.purchasing.pay_supplier(
            accountant,
            supplier_id=supplier_id,
            amount=Money("10.00"),
            method="cash",
        )

    app.purchasing.reverse_payment(owner, pharmacist_payment, reason="تصحيح إداري")


def test_payment_and_reversal_are_audited(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    supplier_id = _supplier(app, actor)
    invoice_id = _purchase(app, actor, supplier_id)
    payment_id = app.purchasing.pay_supplier(
        actor,
        supplier_id=supplier_id,
        amount=Money("50.00"),
        method="transfer",
        manual_allocations=[(invoice_id, Money("50.00"))],
    )
    app.purchasing.reverse_payment(actor, payment_id, reason="تدقيق")
    actions = {row.action for row in app.audit.entries(actor=actor)}
    assert "supplier.payment" in actions
    assert "supplier.payment.reverse" in actions
    with app.db.read() as session:
        payment = session.get(SupplierPayment, payment_id)
        assert payment is not None and payment.status == "reversed"
        allocations = session.scalars(
            select(SupplierPaymentAllocation).where(
                SupplierPaymentAllocation.payment_id == payment_id
            )
        ).all()
        assert len(allocations) == 1


# ------------------------------------------------------- statement & aging
def test_statement_has_opening_balance_and_filters(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    supplier_id = _supplier(app, actor)
    today = app.clock.today()
    invoice_day = (today - timedelta(days=30)).isoformat()
    payment_day = (today - timedelta(days=10)).isoformat()
    _purchase(
        app,
        actor,
        supplier_id,
        invoice_date=invoice_day,
        barcode="401001",
    )
    app.purchasing.pay_supplier(
        actor,
        supplier_id=supplier_id,
        amount=Money("30.00"),
        method="transfer",
        business_date=payment_day,
    )

    statement = app.purchasing.statement(
        actor, supplier_id, date_from=payment_day, date_to=today.isoformat()
    )
    assert statement.opening_balance == Money("100.00")
    assert statement.total_debit == Money.zero()
    assert statement.total_credit == Money("30.00")
    assert statement.closing_balance == Money("70.00")
    assert [row.entry_type for row in statement.rows] == ["payment"]

    only_purchases = app.purchasing.statement(
        actor,
        supplier_id,
        date_from=invoice_day,
        date_to=today.isoformat(),
        entry_type="purchase",
    )
    assert len(only_purchases.rows) == 1
    assert only_purchases.rows[0].entry_type == "purchase"
    assert only_purchases.closing_balance == Money("100.00")

    exported = app.purchasing.statement_for_export(
        actor, supplier_id, date_from=payment_day, date_to=today.isoformat()
    )
    assert exported.closing_balance == statement.closing_balance
    assert exported.supplier_name == "مورد اختبار"


def test_aging_buckets_follow_due_date_and_fall_back_to_invoice_date(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    supplier_id = _supplier(app, actor)
    target = app.clock.today()

    def day(offset: int) -> str:
        return (target + timedelta(days=offset)).isoformat()

    _purchase(
        app,
        actor,
        supplier_id,
        invoice_date=day(-5),
        due_date=day(10),
        barcode="402001",
        batch_no="AG-1",
    )
    _purchase(
        app,
        actor,
        supplier_id,
        invoice_date=day(-20),
        due_date=day(-10),
        barcode="402002",
        batch_no="AG-2",
    )
    _purchase(
        app,
        actor,
        supplier_id,
        invoice_date=day(-50),
        due_date=day(-45),
        barcode="402003",
        batch_no="AG-3",
    )
    _purchase(
        app,
        actor,
        supplier_id,
        invoice_date=day(-80),
        due_date=day(-75),
        barcode="402004",
        batch_no="AG-4",
    )
    # No due date: the invoice date is the documented fallback basis.
    _purchase(
        app,
        actor,
        supplier_id,
        invoice_date=day(-120),
        barcode="402005",
        batch_no="AG-5",
    )

    rows = app.purchasing.supplier_aging(actor, as_of=target.isoformat())
    row = next(item for item in rows if item.supplier_id == supplier_id)
    assert row.not_due == Money("100.00")
    assert row.days_1_30 == Money("100.00")
    assert row.days_31_60 == Money("100.00")
    assert row.days_61_90 == Money("100.00")
    assert row.over_90 == Money("100.00")
    assert row.balance == Money("500.00")
    assert row.invoice_count == 5
    assert row.basis == "mixed"

    basis_rows = app.purchasing.supplier_aging(actor, as_of=target.isoformat())
    assert basis_rows[0].over_90 >= Money("100.00")


def test_aging_excludes_settled_invoices(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    supplier_id = _supplier(app, actor)
    invoice_id = _purchase(app, actor, supplier_id)
    app.purchasing.pay_supplier(
        actor,
        supplier_id=supplier_id,
        amount=Money("100.00"),
        method="transfer",
        auto_allocate=True,
    )
    rows = app.purchasing.supplier_aging(actor)
    assert all(item.supplier_id != supplier_id for item in rows)
    assert _invoice(app, actor, invoice_id).due_total == Money.zero()


# ------------------------------------------------------ integrity invariants
def test_balance_always_equals_ledger_after_all_operations(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    supplier_id = _supplier(app, actor)
    first = _purchase(app, actor, supplier_id, barcode="501001", batch_no="L-1")
    second = _purchase(app, actor, supplier_id, qty="5", barcode="501002", batch_no="L-2")
    app.purchasing.pay_supplier(
        actor,
        supplier_id=supplier_id,
        amount=Money("70.00"),
        method="transfer",
        manual_allocations=[(first, Money("50.00"))],
    )
    line_id = _invoice(app, actor, second).lines[0].id
    app.purchasing.create_return(
        actor,
        invoice_id=second,
        lines=[(line_id, Quantity("1"))],
        reason="مرتجع جزئي",
    )
    ok, message = app.purchasing.supplier_balance_equals_ledger(supplier_id, actor=actor)
    assert ok is True, message
    assert (
        _balance(app, actor, supplier_id)
        == app.purchasing.supplier_account(supplier_id, actor=actor).balance
    )
    assert _balance(app, actor, supplier_id) == Money("70.00")


def test_supplier_account_aggregates_and_credit(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    supplier_id = _supplier(app, actor)
    invoice_id = _purchase(app, actor, supplier_id)
    line_id = _invoice(app, actor, invoice_id).lines[0].id
    app.purchasing.create_return(
        actor,
        invoice_id=invoice_id,
        lines=[(line_id, Quantity("2"))],
        reason="تالف",
    )
    app.purchasing.pay_supplier(
        actor,
        supplier_id=supplier_id,
        amount=Money("20.00"),
        method="transfer",
    )
    account = app.purchasing.supplier_account(supplier_id, actor=actor)
    assert account.total_purchases == Money("100.00")
    assert account.total_returns == Money("20.00")
    assert account.total_paid == Money("20.00")
    assert account.balance == Money("60.00")
    assert account.open_invoices == 1
    assert account.last_activity == local_today_iso(app.clock)


def test_all_monetary_results_are_exact_money(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    supplier_id = _supplier(app, actor)
    invoice_id = _purchase(app, actor, supplier_id, qty="3", cost="3.3333")
    detail = _invoice(app, actor, invoice_id)
    for amount in (detail.total, detail.paid_total, detail.due_total):
        assert isinstance(amount, Money)
        assert amount.to_storage() == int(amount.to_storage())
    app.purchasing.pay_supplier(
        actor,
        supplier_id=supplier_id,
        amount=Money("1.1111"),
        method="transfer",
    )
    payments = app.purchasing.list_supplier_payments(supplier_id, actor=actor)
    assert isinstance(payments[0].amount, Money)
    assert payments[0].amount == Money("1.1111")
    ok, message = app.purchasing.supplier_balance_equals_ledger(supplier_id, actor=actor)
    assert ok is True, message
