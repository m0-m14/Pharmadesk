"""FIN-04 supplier credit lifecycle: origins, apply, refund, idempotency and reversal."""

from __future__ import annotations

import pytest
from sqlalchemy import func, select
from tests.support import add_product, add_supplier, open_shift, user_with_role

from pharmadesk.application.dto import PurchaseLineInput
from pharmadesk.application.errors import ConflictError, ValidationError
from pharmadesk.application.permissions import Actor, PermissionDeniedError
from pharmadesk.application.purchasing_service import statement_entry_label
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.infrastructure.persistence.models import (
    CashMovement,
    SupplierCreditAllocation,
    SupplierCreditEntry,
    SupplierCreditOperation,
    SupplierLedger,
    SupplierPayment,
    SupplierPaymentAllocation,
)
from pharmadesk.infrastructure.persistence.session import local_today_iso


def _app(container: object) -> AppContainer:
    assert isinstance(container, AppContainer)
    return container


def _actor(admin: object) -> Actor:
    assert isinstance(admin, Actor)
    return admin


def _purchase(
    app: AppContainer,
    actor: Actor,
    supplier_id: int,
    *,
    barcode: str,
    batch_no: str = "C-001",
    qty: str = "10",
    cost: str = "10.00",
) -> int:
    product_id = add_product(app, actor, barcode=barcode, price="30.00", min_stock="1")
    detail = app.catalog.get_product(product_id, actor=actor)
    unit = next(unit for unit in detail.units if unit.is_default_sale)
    return app.purchasing.create_purchase(
        actor,
        supplier_id=supplier_id,
        invoice_date=local_today_iso(app.clock),
        items=[
            PurchaseLineInput(
                product_id=product_id,
                unit_id=unit.id,
                qty_units=Quantity(qty),
                unit_cost=Money(cost),
                batch_no=batch_no,
                expiry_date="2035-12-31",
            )
        ],
        auto_post=True,
    )


def _supplier(app: AppContainer, actor: Actor, name: str) -> int:
    return add_supplier(app, actor, name=name)


def _account(app: AppContainer, actor: Actor, supplier_id: int):
    return app.purchasing.supplier_account(supplier_id, actor=actor)


def _ledger_count(app: AppContainer, supplier_id: int) -> int:
    with app.db.read() as session:
        count = session.scalar(
            select(func.count(SupplierLedger.id)).where(SupplierLedger.supplier_id == supplier_id)
        )
    return int(count or 0)


def _cash_count(app: AppContainer, actor: Actor) -> int:
    return len(app.cash.list_movements(actor=actor))


def _operation_count(app: AppContainer) -> int:
    with app.db.read() as session:
        count = session.scalar(select(func.count(SupplierCreditOperation.id)))
    return int(count or 0)


# --------------------------------------------------------------- credit origins
def test_overpayment_creates_credit_and_available_credit_is_separate(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    supplier_id = _supplier(app, actor, "مورد الدفعة الزائدة")
    invoice_id = _purchase(app, actor, supplier_id, barcode="601001")
    payment_id = app.purchasing.pay_supplier(
        actor,
        supplier_id=supplier_id,
        amount=Money("150.00"),
        method="transfer",
        notes="دفعة زائدة",
    )

    account = _account(app, actor, supplier_id)
    assert account.balance == Money("-50.00")
    assert account.credit_balance == Money("50.00")
    assert account.available_credit == Money("150.00")
    assert account.total_paid == Money("150.00")

    with app.db.read() as session:
        entry = session.scalar(
            select(SupplierCreditEntry).where(SupplierCreditEntry.supplier_id == supplier_id)
        )
        assert entry is not None
        assert entry.source_type == "payment"
        assert entry.source_id == payment_id
        assert entry.amount == Money("150.00")
        assert entry.remaining_amount == Money("150.00")
        assert entry.status == "active"
    assert app.purchasing.get_invoice(invoice_id, actor=actor).paid_total == Money.zero()


def test_return_excess_creates_credit_only_beyond_due(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)

    partial_supplier = _supplier(app, actor, "مورد مرتجع جزئي")
    partial_invoice = _purchase(app, actor, partial_supplier, barcode="602001")
    partial_line = app.purchasing.get_invoice(partial_invoice, actor=actor).lines[0].id
    app.purchasing.create_return(
        actor,
        invoice_id=partial_invoice,
        lines=[(partial_line, Quantity("4"))],
        reason="مرتجع جزئي",
    )
    partial_account = _account(app, actor, partial_supplier)
    assert partial_account.available_credit == Money.zero()
    assert partial_account.balance == Money("60.00")

    full_supplier = _supplier(app, actor, "مورد مرتجع زائد")
    full_invoice = _purchase(app, actor, full_supplier, barcode="602002", batch_no="C-002")
    line_id = app.purchasing.get_invoice(full_invoice, actor=actor).lines[0].id
    app.purchasing.pay_supplier(
        actor,
        supplier_id=full_supplier,
        amount=Money("100.00"),
        method="transfer",
        manual_allocations=[(full_invoice, Money("100.00"))],
    )
    return_id = app.purchasing.create_return(
        actor,
        invoice_id=full_invoice,
        lines=[(line_id, Quantity("10"))],
        reason="إرجاع كامل بعد السداد",
    )

    account = _account(app, actor, full_supplier)
    assert account.balance == Money("-100.00")
    assert account.available_credit == Money("100.00")
    with app.db.read() as session:
        entry = session.scalar(
            select(SupplierCreditEntry).where(
                SupplierCreditEntry.source_type == "return",
                SupplierCreditEntry.source_id == return_id,
            )
        )
        assert entry is not None
        assert entry.amount == Money("100.00")
        assert entry.remaining_amount == Money("100.00")
        assert entry.status == "active"


# --------------------------------------------------------------------- applying
def test_apply_payment_credit_updates_invoice_and_payment_allocations(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    supplier_id = _supplier(app, actor, "مورد تسوية الدائن")
    first = _purchase(app, actor, supplier_id, barcode="603001", batch_no="C-003")
    second = _purchase(app, actor, supplier_id, barcode="603002", batch_no="C-004")
    payment_id = app.purchasing.pay_supplier(
        actor,
        supplier_id=supplier_id,
        amount=Money("150.00"),
        method="transfer",
        manual_allocations=[(first, Money("100.00"))],
    )
    ledger_before = _ledger_count(app, supplier_id)
    cash_before = _cash_count(app, actor)

    operation_id = app.purchasing.apply_supplier_credit(
        actor,
        supplier_id=supplier_id,
        amount=Money("50.00"),
        manual_allocations=[(second, Money("50.00"))],
        notes="تسوية دفعة سابقة",
    )

    account = _account(app, actor, supplier_id)
    assert account.balance == Money("50.00")
    assert account.available_credit == Money.zero()
    assert app.purchasing.get_invoice(second, actor=actor).paid_total == Money("50.00")
    assert app.purchasing.get_invoice(second, actor=actor).due_total == Money("50.00")

    payments = app.purchasing.list_supplier_payments(supplier_id, actor=actor)
    assert len(payments) == 1
    assert payments[0].allocated_total == Money("150.00")
    assert payments[0].unallocated_total == Money.zero()
    assert _ledger_count(app, supplier_id) == ledger_before
    assert _cash_count(app, actor) == cash_before
    assert app.purchasing.list_supplier_payments(supplier_id, actor=actor)[0].id == payment_id
    assert app.purchasing.supplier_balance_equals_ledger(supplier_id, actor=actor)[0] is True

    with app.db.read() as session:
        operation = session.get(SupplierCreditOperation, operation_id)
        assert operation is not None
        assert operation.operation_type == "apply"
        assert operation.invoice_id == second
        entry = session.scalar(
            select(SupplierCreditEntry).where(SupplierCreditEntry.source_id == payment_id)
        )
        assert entry is not None and entry.status == "used"
        assert entry.remaining_amount == Money.zero()
        allocations = session.scalars(
            select(SupplierPaymentAllocation).where(
                SupplierPaymentAllocation.payment_id == payment_id
            )
        ).all()
        assert {allocation.invoice_id for allocation in allocations} == {first, second}
        assert sum((allocation.amount for allocation in allocations), Money.zero()) == Money(
            "150.00"
        )
        credit_allocation = session.scalar(
            select(SupplierCreditAllocation).where(
                SupplierCreditAllocation.operation_id == operation_id
            )
        )
        assert credit_allocation is not None
        assert credit_allocation.entry_id == entry.id
        assert credit_allocation.amount == Money("50.00")
    actions = {row.action for row in app.audit.entries(actor=actor)}
    assert "supplier.credit.apply" in actions


def test_apply_fifo_uses_oldest_credits_and_invoices(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    supplier_id = _supplier(app, actor, "مورد FIFO")
    first = _purchase(app, actor, supplier_id, barcode="604001", batch_no="F-1")
    second = _purchase(app, actor, supplier_id, barcode="604002", batch_no="F-2")
    third = _purchase(app, actor, supplier_id, barcode="604003", batch_no="F-3", qty="7")
    fourth = _purchase(app, actor, supplier_id, barcode="604004", batch_no="F-4", qty="5")

    payment_id = app.purchasing.pay_supplier(
        actor,
        supplier_id=supplier_id,
        amount=Money("160.00"),
        method="transfer",
        manual_allocations=[(first, Money("100.00"))],
        business_date="2025-01-10",
    )
    app.purchasing.pay_supplier(
        actor,
        supplier_id=supplier_id,
        amount=Money("100.00"),
        method="transfer",
        manual_allocations=[(second, Money("100.00"))],
        business_date="2025-01-11",
    )
    second_line = app.purchasing.get_invoice(second, actor=actor).lines[0].id
    app.purchasing.create_return(
        actor,
        invoice_id=second,
        lines=[(second_line, Quantity("10"))],
        reason="مرتجع يولد رصيدًا دائنًا",
    )
    assert _account(app, actor, supplier_id).available_credit == Money("160.00")

    operation_id = app.purchasing.apply_supplier_credit(
        actor,
        supplier_id=supplier_id,
        amount=Money("100.00"),
        auto_allocate=True,
    )

    assert app.purchasing.get_invoice(third, actor=actor).paid_total == Money("70.00")
    assert app.purchasing.get_invoice(third, actor=actor).due_total == Money.zero()
    assert app.purchasing.get_invoice(fourth, actor=actor).paid_total == Money("30.00")
    assert app.purchasing.get_invoice(fourth, actor=actor).due_total == Money("20.00")
    account = _account(app, actor, supplier_id)
    assert account.available_credit == Money("60.00")
    assert account.balance == Money("-40.00")
    assert app.purchasing.supplier_balance_equals_ledger(supplier_id, actor=actor)[0] is True

    payments = app.purchasing.list_supplier_payments(supplier_id, actor=actor)
    first_payment = next(row for row in payments if row.id == payment_id)
    assert first_payment.allocated_total == Money("160.00")
    assert first_payment.unallocated_total == Money.zero()

    with app.db.read() as session:
        operation = session.get(SupplierCreditOperation, operation_id)
        assert operation is not None and operation.invoice_id is None
        entries = session.scalars(
            select(SupplierCreditEntry)
            .where(SupplierCreditEntry.supplier_id == supplier_id)
            .order_by(SupplierCreditEntry.id)
        ).all()
        assert entries[0].status == "used" and entries[0].remaining_amount == Money.zero()
        assert entries[1].status == "active" and entries[1].remaining_amount == Money("60.00")
        slices = session.execute(
            select(
                SupplierCreditAllocation.entry_id,
                SupplierCreditAllocation.invoice_id,
                SupplierCreditAllocation.amount,
            ).where(SupplierCreditAllocation.operation_id == operation_id)
        ).all()
        assert len(slices) == 3
        assert sum((row[2] for row in slices), Money.zero()) == Money("100.00")
        assert {row[1] for row in slices} == {third, fourth}


def test_apply_rejects_invalid_requests_without_side_effects(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    supplier_id = _supplier(app, actor, "مورد رفض التسوية")
    first = _purchase(app, actor, supplier_id, barcode="605001", batch_no="R-1")
    second = _purchase(app, actor, supplier_id, barcode="605002", batch_no="R-2")
    payment_id = app.purchasing.pay_supplier(
        actor,
        supplier_id=supplier_id,
        amount=Money("150.00"),
        method="transfer",
        manual_allocations=[(first, Money("100.00"))],
    )
    before = _account(app, actor, supplier_id)
    assert before.available_credit == Money("50.00")
    ledger_before = _ledger_count(app, supplier_id)
    cash_before = _cash_count(app, actor)

    with pytest.raises(ValidationError, match="غير كافٍ"):
        app.purchasing.apply_supplier_credit(
            actor,
            supplier_id=supplier_id,
            amount=Money("60.00"),
            manual_allocations=[(second, Money("60.00"))],
        )
    with pytest.raises(ValidationError, match="أكبر من المتبقي"):
        app.purchasing.apply_supplier_credit(
            actor,
            supplier_id=supplier_id,
            amount=Money("20.00"),
            manual_allocations=[(first, Money("20.00"))],
        )
    with pytest.raises(ValidationError, match="حدد فاتورة"):
        app.purchasing.apply_supplier_credit(
            actor,
            supplier_id=supplier_id,
            amount=Money("20.00"),
        )
    with pytest.raises(ValidationError, match="أكثر من مرة"):
        app.purchasing.apply_supplier_credit(
            actor,
            supplier_id=supplier_id,
            amount=Money("20.00"),
            manual_allocations=[(second, Money("10.00")), (second, Money("10.00"))],
        )
    with pytest.raises(ValidationError, match="أكبر من مبلغ التسوية"):
        app.purchasing.apply_supplier_credit(
            actor,
            supplier_id=supplier_id,
            amount=Money("20.00"),
            manual_allocations=[(second, Money("30.00"))],
        )

    after = _account(app, actor, supplier_id)
    assert after.available_credit == Money("50.00")
    assert after.balance == Money("50.00")
    assert app.purchasing.get_invoice(second, actor=actor).paid_total == Money.zero()
    assert _operation_count(app) == 0
    assert _ledger_count(app, supplier_id) == ledger_before
    assert _cash_count(app, actor) == cash_before
    with app.db.read() as session:
        assert session.scalar(select(func.count(SupplierCreditAllocation.id))) == 0
        payment_allocations = session.scalars(
            select(SupplierPaymentAllocation).where(
                SupplierPaymentAllocation.payment_id == payment_id
            )
        ).all()
        assert len(payment_allocations) == 1
        assert payment_allocations[0].invoice_id == first
        assert payment_allocations[0].amount == Money("100.00")


# ---------------------------------------------------------------------- refunds
def test_refund_credit_records_cash_ledger_and_refund_statement(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    shift_id = open_shift(app, actor)
    supplier_id = _supplier(app, actor, "مورد استرداد نقدي")
    _purchase(app, actor, supplier_id, barcode="606001", batch_no="RF-1")
    app.purchasing.pay_supplier(
        actor,
        supplier_id=supplier_id,
        amount=Money("150.00"),
        method="transfer",
        notes="دفعة زائدة للاسترداد",
    )

    operation_id = app.purchasing.refund_supplier_credit(
        actor,
        supplier_id=supplier_id,
        amount=Money("40.00"),
        reference="REF-40",
        notes="استرداد نقدي جزئي",
    )

    account = _account(app, actor, supplier_id)
    assert account.balance == Money("-10.00")
    assert account.available_credit == Money("110.00")
    assert len(app.purchasing.list_supplier_payments(supplier_id, actor=actor)) == 1
    assert app.purchasing.supplier_balance_equals_ledger(supplier_id, actor=actor)[0] is True
    assert app.cash.shift_summary(shift_id, actor=actor).expected_cash == Money("540.00")
    rows = [
        row
        for row in app.cash.list_movements(actor=actor, shift_id=shift_id)
        if row.category == "supplier_credit_refund"
    ]
    assert len(rows) == 1
    assert rows[0].direction == "in"
    assert rows[0].amount == Money("40.00")

    statement = app.purchasing.statement(actor, supplier_id, entry_type="credit_refund")
    assert [row.entry_type for row in statement.rows] == ["credit_refund"]
    assert statement.rows[0].debit == Money("40.00")
    assert statement.rows[0].credit == Money.zero()
    assert statement_entry_label("credit_refund") == "استرداد رصيد دائن"

    with app.db.read() as session:
        operation = session.get(SupplierCreditOperation, operation_id)
        assert operation is not None
        assert operation.operation_type == "refund"
        assert operation.cash_movement_id == rows[0].id
        movement = session.get(CashMovement, rows[0].id)
        assert movement is not None and movement.category == "supplier_credit_refund"
        assert movement.ref_type == "supplier_credit_operation"
        assert movement.ref_id == operation_id
        ledger = session.scalar(
            select(SupplierLedger).where(
                SupplierLedger.ref_type == "supplier_credit_operation",
                SupplierLedger.ref_id == operation_id,
            )
        )
        assert ledger is not None
        assert ledger.entry_type == "credit_refund"
        assert ledger.debit == Money("40.00")
        assert ledger.credit == Money.zero()
        allocation = session.scalar(
            select(SupplierCreditAllocation).where(
                SupplierCreditAllocation.operation_id == operation_id
            )
        )
        assert allocation is not None
        assert allocation.invoice_id is None
        assert allocation.amount == Money("40.00")
    actions = {row.action for row in app.audit.entries(actor=actor)}
    assert "supplier.credit.refund" in actions


def test_refund_requires_open_shift_and_sufficient_credit(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    supplier_id = _supplier(app, actor, "مورد رفض الاسترداد")
    invoice_id = _purchase(app, actor, supplier_id, barcode="607001", batch_no="RF-2")
    line_id = app.purchasing.get_invoice(invoice_id, actor=actor).lines[0].id
    app.purchasing.pay_supplier(
        actor,
        supplier_id=supplier_id,
        amount=Money("150.00"),
        method="transfer",
        manual_allocations=[(invoice_id, Money("100.00"))],
    )
    before = _account(app, actor, supplier_id)
    assert before.available_credit == Money("50.00")
    ledger_before = _ledger_count(app, supplier_id)
    cash_before = _cash_count(app, actor)

    with pytest.raises(ValidationError, match="افتح وردية"):
        app.purchasing.refund_supplier_credit(actor, supplier_id=supplier_id, amount=Money("20.00"))
    open_shift(app, actor)
    with pytest.raises(ValidationError, match="غير كافٍ"):
        app.purchasing.refund_supplier_credit(actor, supplier_id=supplier_id, amount=Money("60.00"))
    with pytest.raises(ValidationError, match="أكبر من صفر"):
        app.purchasing.refund_supplier_credit(actor, supplier_id=supplier_id, amount=Money.zero())

    after = _account(app, actor, supplier_id)
    assert after.available_credit == Money("50.00")
    assert after.balance == Money("-50.00")
    assert _ledger_count(app, supplier_id) == ledger_before
    assert _cash_count(app, actor) == cash_before
    assert _operation_count(app) == 0
    assert line_id > 0


def test_credit_permissions_reuse_payment_and_cash_permissions(
    container: object, admin: object
) -> None:
    app = _app(container)
    owner = _actor(admin)
    open_shift(app, owner)
    supplier_id = _supplier(app, owner, "مورد صلاحيات الدائن")
    first = _purchase(app, owner, supplier_id, barcode="608001", batch_no="P-1")
    second = _purchase(app, owner, supplier_id, barcode="608002", batch_no="P-2")
    app.purchasing.pay_supplier(
        owner,
        supplier_id=supplier_id,
        amount=Money("150.00"),
        method="transfer",
        manual_allocations=[(first, Money("60.00"))],
    )
    cashier = user_with_role(app, owner, username="credit-cashier", role_code="CASHIER")
    storekeeper = user_with_role(app, owner, username="credit-store", role_code="STOREKEEPER")
    pharmacist = user_with_role(app, owner, username="credit-pharm", role_code="PHARMACIST")
    accountant = user_with_role(app, owner, username="credit-accountant", role_code="ACCOUNTANT")

    for actor in (cashier, storekeeper):
        with pytest.raises(PermissionDeniedError):
            app.purchasing.apply_supplier_credit(
                actor,
                supplier_id=supplier_id,
                amount=Money("10.00"),
                manual_allocations=[(first, Money("10.00"))],
            )
        with pytest.raises(PermissionDeniedError):
            app.purchasing.refund_supplier_credit(
                actor, supplier_id=supplier_id, amount=Money("10.00")
            )

    app.purchasing.apply_supplier_credit(
        accountant,
        supplier_id=supplier_id,
        amount=Money("10.00"),
        manual_allocations=[(first, Money("10.00"))],
    )
    assert app.purchasing.get_invoice(first, actor=owner).paid_total == Money("70.00")
    with pytest.raises(PermissionDeniedError):
        app.purchasing.refund_supplier_credit(
            accountant, supplier_id=supplier_id, amount=Money("10.00")
        )
    app.purchasing.refund_supplier_credit(
        pharmacist, supplier_id=supplier_id, amount=Money("10.00")
    )
    account = _account(app, owner, supplier_id)
    assert account.available_credit == Money("70.00")
    assert account.balance == Money("60.00")
    assert second > 0


# ----------------------------------------------------------- idempotency/reversal
def test_credit_idempotency_replays_and_rejects_conflicting_reuse(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    shift_id = open_shift(app, actor)
    supplier_id = _supplier(app, actor, "مورد تكرار الدائن")
    invoice_id = _purchase(app, actor, supplier_id, barcode="609001", batch_no="I-1")
    app.purchasing.pay_supplier(
        actor,
        supplier_id=supplier_id,
        amount=Money("150.00"),
        method="transfer",
    )

    first_apply = app.purchasing.apply_supplier_credit(
        actor,
        supplier_id=supplier_id,
        amount=Money("50.00"),
        manual_allocations=[(invoice_id, Money("50.00"))],
        idempotency_key="credit-apply-key",
    )
    replay_apply = app.purchasing.apply_supplier_credit(
        actor,
        supplier_id=supplier_id,
        amount=Money("50.00"),
        manual_allocations=[(invoice_id, Money("50.00"))],
        idempotency_key="credit-apply-key",
    )
    assert replay_apply == first_apply
    assert _operation_count(app) == 1
    assert app.purchasing.get_invoice(invoice_id, actor=actor).paid_total == Money("50.00")
    assert _account(app, actor, supplier_id).available_credit == Money("100.00")
    assert (
        sum(1 for row in app.audit.entries(actor=actor) if row.action == "supplier.credit.apply")
        == 1
    )
    with pytest.raises(ConflictError, match="بيانات مختلفة"):
        app.purchasing.apply_supplier_credit(
            actor,
            supplier_id=supplier_id,
            amount=Money("40.00"),
            manual_allocations=[(invoice_id, Money("40.00"))],
            idempotency_key="credit-apply-key",
        )
    assert _operation_count(app) == 1
    assert app.purchasing.get_invoice(invoice_id, actor=actor).paid_total == Money("50.00")

    first_refund = app.purchasing.refund_supplier_credit(
        actor,
        supplier_id=supplier_id,
        amount=Money("20.00"),
        reference="REF-I-1",
        idempotency_key="credit-refund-key",
    )
    replay_refund = app.purchasing.refund_supplier_credit(
        actor,
        supplier_id=supplier_id,
        amount=Money("20.00"),
        reference="REF-I-1",
        idempotency_key="credit-refund-key",
    )
    assert replay_refund == first_refund
    assert _operation_count(app) == 2
    assert _account(app, actor, supplier_id).available_credit == Money("80.00")
    assert _account(app, actor, supplier_id).balance == Money("-30.00")
    ledger_count = _ledger_count(app, supplier_id)
    cash_count = _cash_count(app, actor)
    with pytest.raises(ConflictError, match="بيانات مختلفة"):
        app.purchasing.refund_supplier_credit(
            actor,
            supplier_id=supplier_id,
            amount=Money("20.00"),
            reference="REF-OTHER",
            idempotency_key="credit-refund-key",
        )
    assert _operation_count(app) == 2
    assert _account(app, actor, supplier_id).available_credit == Money("80.00")
    assert _ledger_count(app, supplier_id) == ledger_count
    assert _cash_count(app, actor) == cash_count
    assert app.cash.shift_summary(shift_id, actor=actor).expected_cash == Money("520.00")


def test_reverse_payment_blocks_consumed_credit_and_voids_untouched_credit(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    shift_id = open_shift(app, actor)

    untouched_supplier = _supplier(app, actor, "مورد عكس سليم")
    _purchase(app, actor, untouched_supplier, barcode="610001", batch_no="V-1")
    untouched_payment = app.purchasing.pay_supplier(
        actor,
        supplier_id=untouched_supplier,
        amount=Money("150.00"),
        method="transfer",
    )
    app.purchasing.reverse_payment(actor, untouched_payment, reason="عكس دفعة زائدة")
    untouched_account = _account(app, actor, untouched_supplier)
    assert untouched_account.balance == Money("100.00")
    assert untouched_account.available_credit == Money.zero()
    assert app.purchasing.supplier_balance_equals_ledger(untouched_supplier, actor=actor)[0]
    with app.db.read() as session:
        entry = session.scalar(
            select(SupplierCreditEntry).where(SupplierCreditEntry.source_id == untouched_payment)
        )
        assert entry is not None
        assert entry.status == "voided"
        assert entry.remaining_amount == Money.zero()

    applied_supplier = _supplier(app, actor, "مورد عكس مستهلك")
    applied_first = _purchase(app, actor, applied_supplier, barcode="610002", batch_no="V-2")
    applied_second = _purchase(app, actor, applied_supplier, barcode="610003", batch_no="V-3")
    applied_payment = app.purchasing.pay_supplier(
        actor,
        supplier_id=applied_supplier,
        amount=Money("150.00"),
        method="transfer",
        manual_allocations=[(applied_first, Money("100.00"))],
    )
    app.purchasing.apply_supplier_credit(
        actor,
        supplier_id=applied_supplier,
        amount=Money("50.00"),
        manual_allocations=[(applied_second, Money("50.00"))],
    )
    with pytest.raises(ValidationError, match="استُخدم"):
        app.purchasing.reverse_payment(actor, applied_payment, reason="محاولة عكس")
    with app.db.read() as session:
        payment = session.get(SupplierPayment, applied_payment)
        assert payment is not None and payment.status == "posted"
    assert app.purchasing.get_invoice(applied_second, actor=actor).paid_total == Money("50.00")
    assert _account(app, actor, applied_supplier).available_credit == Money.zero()

    refunded_supplier = _supplier(app, actor, "مورد عكس مسترد")
    _purchase(app, actor, refunded_supplier, barcode="610004", batch_no="V-4")
    refunded_payment = app.purchasing.pay_supplier(
        actor,
        supplier_id=refunded_supplier,
        amount=Money("150.00"),
        method="transfer",
    )
    app.purchasing.refund_supplier_credit(
        actor, supplier_id=refunded_supplier, amount=Money("30.00")
    )
    with pytest.raises(ValidationError, match="استُخدم"):
        app.purchasing.reverse_payment(actor, refunded_payment, reason="محاولة عكس مسترد")
    refunded_account = _account(app, actor, refunded_supplier)
    assert refunded_account.available_credit == Money("120.00")
    assert refunded_account.balance == Money("-20.00")
    assert app.cash.shift_summary(shift_id, actor=actor).expected_cash == Money("530.00")
