"""P1 return reversal: posted purchase returns are reversed, never deleted."""

from __future__ import annotations

import json

import pytest
from sqlalchemy import func, select
from tests.support import (
    add_product,
    add_supplier,
    stock_in,
    user_with_role,
)

from pharmadesk.application.dto import BatchRow, PurchaseLineInput
from pharmadesk.application.errors import ValidationError
from pharmadesk.application.permissions import Actor, PermissionDeniedError
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.domain.wac import wac_after_addition
from pharmadesk.infrastructure.persistence.models import (
    AuditLog,
    Batch,
    PurchaseReturn,
    StockMovement,
    SupplierCreditAllocation,
    SupplierCreditEntry,
    SupplierLedger,
)
from pharmadesk.infrastructure.persistence.session import local_today_iso


def _app(container: object) -> AppContainer:
    assert isinstance(container, AppContainer)
    return container


def _actor(admin: object) -> Actor:
    assert isinstance(admin, Actor)
    return admin


def _supplier_balance(app: AppContainer, actor: Actor, supplier_id: int) -> Money:
    return next(
        row.balance for row in app.purchasing.list_suppliers(actor=actor) if row.id == supplier_id
    )


def _batch(app: AppContainer, actor: Actor, product_id: int, batch_no: str) -> BatchRow:
    rows = app.inventory.list_batches(product_id=product_id, actor=actor, include_empty=True)
    return next(row for row in rows if row.batch_no == batch_no)


def _count(app: AppContainer, model: type[object], *conditions: object) -> int:
    with app.db.read() as session:
        statement = select(func.count()).select_from(model)
        for condition in conditions:
            statement = statement.where(condition)
        return int(session.scalar(statement) or 0)


def _credit_entry(app: AppContainer, return_id: int) -> SupplierCreditEntry | None:
    with app.db.read() as session:
        return session.scalar(
            select(SupplierCreditEntry).where(
                SupplierCreditEntry.source_type == "return",
                SupplierCreditEntry.source_id == return_id,
            )
        )


def _latest_audit(app: AppContainer, action: str) -> AuditLog:
    with app.db.read() as session:
        entry = session.scalar(
            select(AuditLog).where(AuditLog.action == action).order_by(AuditLog.id.desc()).limit(1)
        )
        assert entry is not None
        return entry


def _latest_movement(app: AppContainer, product_id: int, movement_type: str) -> StockMovement:
    with app.db.read() as session:
        movement = session.scalar(
            select(StockMovement)
            .where(
                StockMovement.product_id == product_id,
                StockMovement.movement_type == movement_type,
            )
            .order_by(StockMovement.id.desc())
            .limit(1)
        )
        assert movement is not None
        return movement


def _latest_ledger(app: AppContainer, supplier_id: int) -> SupplierLedger:
    with app.db.read() as session:
        entry = session.scalar(
            select(SupplierLedger)
            .where(SupplierLedger.supplier_id == supplier_id)
            .order_by(SupplierLedger.id.desc())
            .limit(1)
        )
        assert entry is not None
        return entry


def test_reverse_full_paid_purchase_return_restores_depleted_batch_and_voids_credit(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    supplier_id = add_supplier(app, actor, name="مورد عكس كامل")
    product_id = add_product(app, actor, barcode="880001", price="30.00")
    invoice_id = stock_in(
        app,
        actor,
        product_id,
        qty="10",
        cost="18.00",
        batch_no="PR-1",
        supplier_id=supplier_id,
    )
    line_id = app.purchasing.get_invoice(invoice_id, actor=actor).lines[0].id
    app.purchasing.pay_supplier(
        actor,
        supplier_id=supplier_id,
        amount=Money("180"),
        method="transfer",
        manual_allocations=[(invoice_id, Money("180"))],
    )
    assert _supplier_balance(app, actor, supplier_id) == Money.zero()
    return_id = app.purchasing.create_return(
        actor,
        invoice_id=invoice_id,
        lines=[(line_id, Quantity("10"))],
        reason="مرتجع كامل بعد سداد",
    )
    assert _batch(app, actor, product_id, "PR-1").qty_on_hand == Quantity.zero()
    assert _batch(app, actor, product_id, "PR-1").status == "depleted"
    assert app.catalog.get_product(product_id, actor=actor).on_hand == Quantity.zero()
    assert _supplier_balance(app, actor, supplier_id) == Money("-180")
    entry = _credit_entry(app, return_id)
    assert entry is not None
    assert entry.amount == Money("180")
    assert entry.remaining_amount == Money("180")
    assert entry.status == "active"
    detail = app.purchasing.get_invoice(invoice_id, actor=actor)
    assert detail.returned_total == Money("180")
    assert detail.due_total == Money.zero()
    assert detail.payment_status == "paid"
    assert detail.return_status == "full"
    row = app.purchasing.list_purchase_returns(actor=actor, invoice_id=invoice_id)[0]
    assert row.id == return_id
    assert row.status == "posted"
    assert row.total == Money("180")
    assert row.reason == "مرتجع كامل بعد سداد"
    assert row.reversal_reason == ""
    assert row.reversed_at is None
    assert row.user_name == actor.full_name

    reversed_id = app.purchasing.reverse_purchase_return(
        actor, return_id, reason="عكس المرتجع بعد مراجعة الفاتورة"
    )
    assert reversed_id == return_id

    batch = _batch(app, actor, product_id, "PR-1")
    assert batch.qty_on_hand == Quantity("10")
    assert batch.status == "active"
    product = app.catalog.get_product(product_id, actor=actor)
    assert product.on_hand == Quantity("10")
    assert product.cost_wac == Money("18")
    movement = _latest_movement(app, product_id, "purchase_return_reversal")
    assert movement.qty_delta_base == Quantity("10")
    assert movement.unit_cost_base == Money("18")
    assert movement.ref_type == "purchase_return"
    assert movement.ref_id == return_id
    assert movement.reason == "عكس المرتجع بعد مراجعة الفاتورة"

    assert _supplier_balance(app, actor, supplier_id) == Money.zero()
    ledger = _latest_ledger(app, supplier_id)
    assert ledger.entry_type == "return_reversal"
    assert ledger.debit == Money("180")
    assert ledger.credit == Money.zero()
    assert ledger.ref_type == "purchase_return"
    assert ledger.ref_id == return_id
    assert app.purchasing.supplier_balance_equals_ledger(supplier_id, actor=actor)[0] is True

    entry = _credit_entry(app, return_id)
    assert entry is not None
    assert entry.status == "voided"
    assert entry.remaining_amount == Money.zero()

    detail = app.purchasing.get_invoice(invoice_id, actor=actor)
    assert detail.returned_total == Money.zero()
    assert detail.due_total == Money.zero()
    assert detail.payment_status == "paid"
    assert detail.return_status == "none"
    row = app.purchasing.list_purchase_returns(actor=actor, invoice_id=invoice_id)[0]
    assert row.status == "reversed"
    assert row.reversed_at is not None
    assert row.reversal_reason == "عكس المرتجع بعد مراجعة الفاتورة"
    assert row.reason == "مرتجع كامل بعد سداد"

    audit = _latest_audit(app, "purchase.return.reverse")
    assert audit.reason == "عكس المرتجع بعد مراجعة الفاتورة"
    assert audit.after_json is not None
    payload = json.loads(audit.after_json)
    assert payload["status"] == "reversed"
    assert Money(payload["credit_voided"]) == Money("180")
    assert payload["stock_lines"][0]["batch_qty_before"] == "0.000"
    assert payload["stock_lines"][0]["batch_qty_after"] == "10.000"
    assert "WAC" in payload["wac_note"]

    snapshot = (
        _count(app, AuditLog),
        _count(app, StockMovement),
        _count(app, SupplierLedger),
        _supplier_balance(app, actor, supplier_id),
        _batch(app, actor, product_id, "PR-1").qty_on_hand,
        _credit_entry(app, return_id).status if _credit_entry(app, return_id) else "",
    )
    assert (
        app.purchasing.reverse_purchase_return(actor, return_id, reason="محاولة تكرار") == return_id
    )
    assert snapshot == (
        _count(app, AuditLog),
        _count(app, StockMovement),
        _count(app, SupplierLedger),
        _supplier_balance(app, actor, supplier_id),
        _batch(app, actor, product_id, "PR-1").qty_on_hand,
        _credit_entry(app, return_id).status if _credit_entry(app, return_id) else "",
    )


def test_reverse_partial_purchase_return_restores_invoice_due_and_status(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    supplier_id = add_supplier(app, actor, name="مورد عكس جزئي")
    product_id = add_product(app, actor, barcode="880002", price="30.00")
    invoice_id = stock_in(
        app,
        actor,
        product_id,
        qty="10",
        cost="18.00",
        batch_no="PR-2",
        supplier_id=supplier_id,
    )
    line_id = app.purchasing.get_invoice(invoice_id, actor=actor).lines[0].id
    return_id = app.purchasing.create_return(
        actor,
        invoice_id=invoice_id,
        lines=[(line_id, Quantity("4"))],
        reason="مرتجع جزئي",
    )
    assert _credit_entry(app, return_id) is None
    assert _batch(app, actor, product_id, "PR-2").qty_on_hand == Quantity("6")
    assert _batch(app, actor, product_id, "PR-2").status == "active"
    assert _supplier_balance(app, actor, supplier_id) == Money("108")
    detail = app.purchasing.get_invoice(invoice_id, actor=actor)
    assert detail.returned_total == Money("72")
    assert detail.due_total == Money("108")
    assert detail.payment_status == "unpaid"
    assert detail.return_status == "partial"

    assert (
        app.purchasing.reverse_purchase_return(actor, return_id, reason="عكس مرتجع جزئي")
        == return_id
    )

    batch = _batch(app, actor, product_id, "PR-2")
    assert batch.qty_on_hand == Quantity("10")
    assert batch.status == "active"
    assert _supplier_balance(app, actor, supplier_id) == Money("180")
    ledger = _latest_ledger(app, supplier_id)
    assert ledger.entry_type == "return_reversal"
    assert ledger.debit == Money("72")
    assert ledger.credit == Money.zero()
    assert ledger.ref_id == return_id
    detail = app.purchasing.get_invoice(invoice_id, actor=actor)
    assert detail.returned_total == Money.zero()
    assert detail.due_total == Money("180")
    assert detail.payment_status == "unpaid"
    assert detail.return_status == "none"
    assert _credit_entry(app, return_id) is None
    assert app.purchasing.supplier_balance_equals_ledger(supplier_id, actor=actor)[0] is True


def test_reverse_multi_item_return_recomputes_wac_sequentially_and_audits_note(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    supplier_id = add_supplier(app, actor, name="مورد عكس WAC")
    product_id = add_product(app, actor, barcode="880003", price="40.00")
    unit_id = next(
        unit.id
        for unit in app.catalog.get_product(product_id, actor=actor).units
        if unit.is_default_purchase
    )
    invoice_id = app.purchasing.create_purchase(
        actor,
        supplier_id=supplier_id,
        invoice_date=local_today_iso(app.clock),
        items=[
            PurchaseLineInput(
                product_id=product_id,
                unit_id=unit_id,
                qty_units=Quantity("10"),
                unit_cost=Money("10"),
                batch_no="PR-WA",
                expiry_date="2035-12-31",
            ),
            PurchaseLineInput(
                product_id=product_id,
                unit_id=unit_id,
                qty_units=Quantity("10"),
                unit_cost=Money("20"),
                batch_no="PR-WB",
                expiry_date="2035-12-31",
            ),
        ],
        auto_post=True,
    )
    detail = app.purchasing.get_invoice(invoice_id, actor=actor)
    assert detail.total == Money("300")
    assert len(detail.lines) == 2
    product = app.catalog.get_product(product_id, actor=actor)
    assert product.on_hand == Quantity("20")
    assert product.cost_wac == Money("15")

    return_id = app.purchasing.create_return(
        actor,
        invoice_id=invoice_id,
        lines=[
            (detail.lines[0].id, Quantity("4")),
            (detail.lines[1].id, Quantity("6")),
        ],
        reason="مرتجع بندين لنفس الصنف",
    )
    before = app.catalog.get_product(product_id, actor=actor)
    assert before.on_hand == Quantity("10")
    assert before.cost_wac == Money("14")
    first = wac_after_addition(
        qty_before=before.on_hand,
        wac_before=before.cost_wac,
        added_qty=Quantity("4"),
        unit_cost=Money("10"),
    )
    second = wac_after_addition(
        qty_before=first.qty_after,
        wac_before=first.wac_after,
        added_qty=Quantity("6"),
        unit_cost=Money("20"),
    )

    assert (
        app.purchasing.reverse_purchase_return(actor, return_id, reason="عكس مرتجع البندين")
        == return_id
    )

    after = app.catalog.get_product(product_id, actor=actor)
    assert after.on_hand == Quantity("20")
    assert after.cost_wac == second.wac_after
    assert _batch(app, actor, product_id, "PR-WA").qty_on_hand == Quantity("10")
    assert _batch(app, actor, product_id, "PR-WB").qty_on_hand == Quantity("10")
    audit = _latest_audit(app, "purchase.return.reverse")
    assert audit.after_json is not None
    payload = json.loads(audit.after_json)
    changes = payload["wac_changes"]
    assert len(changes) == 2
    assert int(changes[0]["return_item_id"]) < int(changes[1]["return_item_id"])
    assert Quantity(changes[0]["qty_before"]) == before.on_hand
    assert Money(changes[0]["wac_before"]) == before.cost_wac
    assert Money(changes[0]["unit_cost"]) == Money("10")
    assert Money(changes[0]["wac_after"]) == first.wac_after
    assert Quantity(changes[1]["qty_before"]) == first.qty_after
    assert Money(changes[1]["wac_before"]) == first.wac_after
    assert Money(changes[1]["unit_cost"]) == Money("20")
    assert Money(changes[1]["wac_after"]) == second.wac_after
    assert "WAC" in payload["wac_note"]
    invoice = app.purchasing.get_invoice(invoice_id, actor=actor)
    assert invoice.returned_total == Money.zero()
    assert invoice.due_total == Money("300")
    assert invoice.return_status == "none"
    assert _supplier_balance(app, actor, supplier_id) == Money("300")


def test_reverse_purchase_return_rejects_used_or_allocated_credit(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    supplier_id = add_supplier(app, actor, name="مورد رصيد مستخدم")
    first_product = add_product(app, actor, barcode="880004", price="30.00")
    second_product = add_product(app, actor, barcode="880005", price="40.00")
    first_invoice = stock_in(
        app,
        actor,
        first_product,
        qty="10",
        cost="18.00",
        batch_no="PR-C1",
        supplier_id=supplier_id,
    )
    first_line = app.purchasing.get_invoice(first_invoice, actor=actor).lines[0].id
    app.purchasing.pay_supplier(
        actor,
        supplier_id=supplier_id,
        amount=Money("180"),
        method="transfer",
        manual_allocations=[(first_invoice, Money("180"))],
    )
    return_id = app.purchasing.create_return(
        actor,
        invoice_id=first_invoice,
        lines=[(first_line, Quantity("10"))],
        reason="مرتجع تكوين رصيد دائن",
    )
    second_invoice = stock_in(
        app,
        actor,
        second_product,
        qty="10",
        cost="10.00",
        batch_no="PR-C2",
        supplier_id=supplier_id,
    )
    app.purchasing.apply_supplier_credit(
        actor,
        supplier_id=supplier_id,
        amount=Money("100"),
        manual_allocations=[(second_invoice, Money("100"))],
    )
    entry = _credit_entry(app, return_id)
    assert entry is not None
    assert entry.remaining_amount == Money("80")
    assert entry.status == "active"
    assert _count(app, SupplierCreditAllocation, SupplierCreditAllocation.entry_id == entry.id) == 1
    assert _supplier_balance(app, actor, supplier_id) == Money("-80")
    detail_before = app.purchasing.get_invoice(first_invoice, actor=actor)
    assert detail_before.returned_total == Money("180")

    ledger_count = _count(app, SupplierLedger)
    movement_count = _count(app, StockMovement)
    with pytest.raises(ValidationError, match="رصيده الدائن"):
        app.purchasing.reverse_purchase_return(actor, return_id, reason="محاولة عكس")

    assert (
        app.purchasing.list_purchase_returns(actor=actor, invoice_id=first_invoice)[0].status
        == "posted"
    )
    assert _batch(app, actor, first_product, "PR-C1").qty_on_hand == Quantity.zero()
    assert _batch(app, actor, first_product, "PR-C1").status == "depleted"
    entry = _credit_entry(app, return_id)
    assert entry is not None
    assert entry.status == "active"
    assert entry.remaining_amount == Money("80")
    assert _supplier_balance(app, actor, supplier_id) == Money("-80")
    assert _count(app, SupplierLedger) == ledger_count
    assert _count(app, StockMovement) == movement_count
    assert _count(app, AuditLog, AuditLog.action == "purchase.return.reverse") == 0
    detail_after = app.purchasing.get_invoice(first_invoice, actor=actor)
    assert detail_after.returned_total == detail_before.returned_total


@pytest.mark.parametrize(
    ("batch_status", "expected_label"),
    [("writeoff", "معدومة"), ("recalled", "مسحوبة")],
)
def test_reverse_purchase_return_rejects_writeoff_or_recalled_batch(
    container: object, admin: object, batch_status: str, expected_label: str
) -> None:
    app = _app(container)
    actor = _actor(admin)
    supplier_id = add_supplier(app, actor, name=f"مورد حالة {batch_status}")
    product_id = add_product(app, actor, barcode="880006", price="30.00")
    invoice_id = stock_in(
        app,
        actor,
        product_id,
        qty="10",
        cost="18.00",
        batch_no="PR-BAD",
        supplier_id=supplier_id,
    )
    line_id = app.purchasing.get_invoice(invoice_id, actor=actor).lines[0].id
    return_id = app.purchasing.create_return(
        actor,
        invoice_id=invoice_id,
        lines=[(line_id, Quantity("4"))],
        reason="مرتجع قبل تغيير حالة التشغيلة",
    )
    batch = _batch(app, actor, product_id, "PR-BAD")
    assert batch.qty_on_hand == Quantity("6")
    with app.db.transaction() as session:
        stored = session.get(Batch, batch.id)
        assert stored is not None
        stored.status = batch_status
    balance_before = _supplier_balance(app, actor, supplier_id)
    ledger_count = _count(app, SupplierLedger)
    movement_count = _count(app, StockMovement)

    with pytest.raises(ValidationError, match=expected_label):
        app.purchasing.reverse_purchase_return(actor, return_id, reason="محاولة عكس")

    assert (
        app.purchasing.list_purchase_returns(actor=actor, invoice_id=invoice_id)[0].status
        == "posted"
    )
    assert _batch(app, actor, product_id, "PR-BAD").qty_on_hand == Quantity("6")
    assert _batch(app, actor, product_id, "PR-BAD").status == batch_status
    assert app.catalog.get_product(product_id, actor=actor).on_hand == Quantity("6")
    assert _supplier_balance(app, actor, supplier_id) == balance_before
    assert _count(app, SupplierLedger) == ledger_count
    assert _count(app, StockMovement) == movement_count
    assert _count(app, AuditLog, AuditLog.action == "purchase.return.reverse") == 0


def test_reverse_purchase_return_preserves_quarantined_batch_status(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    supplier_id = add_supplier(app, actor, name="مورد تشغيلة محجورة")
    product_id = add_product(app, actor, barcode="880007", price="30.00")
    invoice_id = stock_in(
        app,
        actor,
        product_id,
        qty="10",
        cost="18.00",
        batch_no="PR-Q",
        supplier_id=supplier_id,
    )
    batch = _batch(app, actor, product_id, "PR-Q")
    with app.db.transaction() as session:
        stored = session.get(Batch, batch.id)
        assert stored is not None
        stored.status = "quarantined"
    line_id = app.purchasing.get_invoice(invoice_id, actor=actor).lines[0].id
    return_id = app.purchasing.create_return(
        actor,
        invoice_id=invoice_id,
        lines=[(line_id, Quantity("4"))],
        reason="مرتجع من تشغيلة محجورة",
    )
    assert _batch(app, actor, product_id, "PR-Q").qty_on_hand == Quantity("6")
    assert _batch(app, actor, product_id, "PR-Q").status == "quarantined"

    assert (
        app.purchasing.reverse_purchase_return(
            actor, return_id, reason="عكس مرتجع التشغيلة المحجورة"
        )
        == return_id
    )

    restored = _batch(app, actor, product_id, "PR-Q")
    assert restored.qty_on_hand == Quantity("10")
    assert restored.status == "quarantined"
    assert app.catalog.get_product(product_id, actor=actor).on_hand == Quantity("10")


def test_reverse_purchase_return_requires_reverse_permission(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    supplier_id = add_supplier(app, actor, name="مورد صلاحية العكس")
    product_id = add_product(app, actor, barcode="880008", price="30.00")
    invoice_id = stock_in(
        app,
        actor,
        product_id,
        qty="10",
        cost="18.00",
        batch_no="PR-P",
        supplier_id=supplier_id,
    )
    line_id = app.purchasing.get_invoice(invoice_id, actor=actor).lines[0].id
    return_id = app.purchasing.create_return(
        actor,
        invoice_id=invoice_id,
        lines=[(line_id, Quantity("4"))],
        reason="مرتجع لاختبار الصلاحية",
    )
    storekeeper = user_with_role(
        app, actor, username="reverse_storekeeper", role_code="STOREKEEPER"
    )
    rows = app.purchasing.list_purchase_returns(actor=storekeeper, invoice_id=invoice_id)
    assert [(row.id, row.status) for row in rows] == [(return_id, "posted")]
    balance_before = _supplier_balance(app, actor, supplier_id)

    with pytest.raises(PermissionDeniedError):
        app.purchasing.reverse_purchase_return(storekeeper, return_id, reason="غير مصرح")

    assert (
        app.purchasing.list_purchase_returns(actor=actor, invoice_id=invoice_id)[0].status
        == "posted"
    )
    assert _batch(app, actor, product_id, "PR-P").qty_on_hand == Quantity("6")
    assert _supplier_balance(app, actor, supplier_id) == balance_before
    assert _count(app, AuditLog, AuditLog.action == "purchase.return.reverse") == 0

    assert (
        app.purchasing.reverse_purchase_return(actor, return_id, reason="عكس بصلاحية المدير")
        == return_id
    )
    assert (
        app.purchasing.list_purchase_returns(actor=actor, invoice_id=invoice_id)[0].status
        == "reversed"
    )


def test_re_return_after_purchase_return_reversal_restores_full_quantity(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    supplier_id = add_supplier(app, actor, name="مورد إعادة المرتجع")
    product_id = add_product(app, actor, barcode="880009", price="30.00")
    invoice_id = stock_in(
        app,
        actor,
        product_id,
        qty="10",
        cost="18.00",
        batch_no="PR-R",
        supplier_id=supplier_id,
    )
    line_id = app.purchasing.get_invoice(invoice_id, actor=actor).lines[0].id
    first_return = app.purchasing.create_return(
        actor,
        invoice_id=invoice_id,
        lines=[(line_id, Quantity("10"))],
        reason="مرتجع كامل أول",
    )
    assert _batch(app, actor, product_id, "PR-R").status == "depleted"
    assert app.purchasing.get_invoice(invoice_id, actor=actor).returned_total == Money("180")
    assert (
        app.purchasing.reverse_purchase_return(actor, first_return, reason="عكس المرتجع الكامل")
        == first_return
    )
    assert _batch(app, actor, product_id, "PR-R").qty_on_hand == Quantity("10")
    assert _batch(app, actor, product_id, "PR-R").status == "active"
    assert app.purchasing.get_invoice(invoice_id, actor=actor).returned_total == Money.zero()

    second_return = app.purchasing.create_return(
        actor,
        invoice_id=invoice_id,
        lines=[(line_id, Quantity("10"))],
        reason="مرتجع كامل بعد العكس",
    )
    assert second_return != first_return
    assert _batch(app, actor, product_id, "PR-R").qty_on_hand == Quantity.zero()
    assert _batch(app, actor, product_id, "PR-R").status == "depleted"
    detail = app.purchasing.get_invoice(invoice_id, actor=actor)
    assert detail.returned_total == Money("180")
    assert detail.return_status == "full"
    assert _supplier_balance(app, actor, supplier_id) == Money.zero()
    rows = app.purchasing.list_purchase_returns(actor=actor, invoice_id=invoice_id)
    assert [(row.id, row.status) for row in rows] == [
        (second_return, "posted"),
        (first_return, "reversed"),
    ]
    assert _count(app, PurchaseReturn) == 2
