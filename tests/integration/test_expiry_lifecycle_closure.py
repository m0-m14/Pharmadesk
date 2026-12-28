"""Closure tests for the expiry lifecycle and inventory-safety decisions.

Every date-sensitive decision is driven by an injected ``FixedClock``; the
tests never wait for midnight and never rewrite a stored batch status to make a
batch expire.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select
from tests.support import add_product, add_supplier, open_shift, stock_in

from pharmadesk.application.audit import verify_audit_chain
from pharmadesk.application.dto import ReturnLineInput
from pharmadesk.application.errors import StockFailure, ValidationError
from pharmadesk.application.permissions import SALES_RETURN, Actor
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.bootstrap.paths import WorkspacePaths
from pharmadesk.domain.clock import FixedClock
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.infrastructure.persistence.models import AuditLog, Batch, SaleReturn, StockMovement

BASE_DAY = date(2031, 3, 15)
NEXT_DAY = (BASE_DAY + timedelta(days=1)).isoformat()
LATER = (BASE_DAY + timedelta(days=5)).isoformat()


@pytest.fixture()
def clock() -> FixedClock:
    return FixedClock(BASE_DAY)


@pytest.fixture()
def app(workspace: object, clock: FixedClock) -> Iterator[AppContainer]:
    assert isinstance(workspace, WorkspacePaths)
    container = AppContainer.create(workspace, clock=clock)
    try:
        yield container
    finally:
        container.close()


@pytest.fixture()
def admin(app: AppContainer) -> Actor:
    return app.create_initial_admin(
        full_name="مدير دورة الصلاحية", username="expiry_admin", password="StrongPass1"
    )


def _batch(app: AppContainer, product_id: int, batch_no: str):
    rows = app.inventory.list_batches(
        product_id=product_id, include_empty=True, actor=app.require_actor()
    )
    row = next(row for row in rows if row.batch_no == batch_no)
    return row


def _sell(app: AppContainer, actor: Actor, barcode: str, quantity: str = "1"):
    cart = app.pos.new_cart()
    app.pos.scan(actor, cart, barcode, Quantity(quantity))
    return app.sales.post_sale(actor, cart, payment_type="cash", tendered=Money("500"))


def _audit_actions(app: AppContainer) -> list[str]:
    with app.db.read() as session:
        return list(session.scalars(select(AuditLog.action)).all())


def _roll_stale_shift(app: AppContainer, actor: Actor) -> None:
    """Close the now-stale shift and open a fresh one for the current day."""
    shift = app.cash.current_shift(actor=actor)
    assert shift is not None
    expected = app.sales.expected_cash_for_shift(shift.shift_id, actor=actor)
    app.cash.close_shift(actor, counted_cash=expected)
    open_shift(app, actor)


def test_expiry_is_computed_when_clock_advances_without_restart(
    app: AppContainer, admin: Actor, clock: FixedClock
) -> None:
    product_id = add_product(app, admin, barcode="770001", price="25.00")
    stock_in(app, admin, product_id, qty="5", batch_no="LIFE", expiry_date=NEXT_DAY, cost="10.00")
    open_shift(app, admin)

    assert app.catalog.sellable_base(product_id, actor=admin) == Quantity("5")
    assert _batch(app, product_id, "LIFE").expired is False
    first_sale = _sell(app, admin, "770001")
    assert first_sale.total == Money("25.00")

    clock.advance(2)  # No restart, no stored-status change, no midnight job.
    _roll_stale_shift(app, admin)

    stored = _batch(app, product_id, "LIFE")
    assert stored.status == "active"  # Stored status is intentionally untouched.
    assert stored.expired is True
    assert app.catalog.sellable_base(product_id, actor=admin) == Quantity.zero()

    cart = app.pos.new_cart()
    outcome = app.pos.scan(admin, cart, "770001", Quantity("1"))
    assert "منتهية الصلاحية" in outcome.expiry_warning
    with pytest.raises(StockFailure):
        app.sales.post_sale(admin, cart, payment_type="cash", tendered=Money("500"))


def test_expired_stock_is_excluded_from_sellable_reports_but_value_is_stable(
    app: AppContainer, admin: Actor, clock: FixedClock
) -> None:
    product_id = add_product(app, admin, barcode="770002", price="25.00", min_stock="4")
    stock_in(app, admin, product_id, qty="5", batch_no="VAL", expiry_date=NEXT_DAY, cost="10.00")

    before_value = app.reports.total_stock_value(admin)
    before = app.reports.stock_report(admin)[0]
    assert before.on_hand == Quantity("5")
    assert before.sellable_on_hand == Quantity("5")
    assert before.stock_value == Money("50.00")
    assert app.reports.low_stock_report(admin) == []

    clock.advance(2)

    after_value = app.reports.total_stock_value(admin)
    after = app.reports.stock_report(admin)[0]
    assert after_value == before_value == Money("50.00")  # Physical/historical value.
    assert after.on_hand == Quantity("5")
    assert after.stock_value == Money("50.00")
    assert after.sellable_on_hand == Quantity.zero()
    assert after.sellable_value == Money.zero()

    low = app.reports.low_stock_report(admin)
    assert len(low) == 1
    assert low[0].on_hand == Quantity.zero()
    assert low[0].min_stock == Quantity("4")

    expiry = app.reports.expiry_report(admin, days=30, include_expired=True)
    assert [(row.batch_no, row.expired) for row in expiry] == [("VAL", True)]


def test_all_permissions_and_override_reasons_cannot_sell_expired(
    app: AppContainer, admin: Actor, clock: FixedClock
) -> None:
    product_id = add_product(app, admin, barcode="770003", price="20.00")
    stock_in(app, admin, product_id, qty="5", batch_no="HARD", expiry_date=NEXT_DAY)
    open_shift(app, admin)
    clock.advance(2)
    _roll_stale_shift(app, admin)

    cart = app.pos.new_cart()
    app.pos.scan(admin, cart, "770003", Quantity("1"))
    with pytest.raises(StockFailure) as caught:
        app.sales.post_sale(
            admin,
            cart,
            payment_type="cash",
            tendered=Money("100"),
            override_reason="صلاحية مدير كاملة",
        )
    assert "لا يمكن تجاوز" in str(caught.value)
    assert app.sales.list_sales(actor=admin) == []


def test_default_return_quarantines_and_restock_needs_inspection(
    app: AppContainer, admin: Actor
) -> None:
    product_id = add_product(app, admin, barcode="770004", price="20.00")
    supplier_id = add_supplier(app, admin, name="مورد دورة الصلاحية")
    stock_in(
        app, admin, product_id, qty="5", batch_no="RET", expiry_date=LATER, supplier_id=supplier_id
    )
    open_shift(app, admin)
    sale = _sell(app, admin, "770004", quantity="2")
    line = app.sales.get_sale(sale.sale_id, actor=admin).lines[0]

    app.sales.return_sale(
        admin,
        sale_id=sale.sale_id,
        lines=[ReturnLineInput(sale_item_id=line.id, qty_units=Quantity("1"))],
        refund_mode="cash",
        reason="مرتجع افتراضي",
    )
    returned = _batch(app, product_id, "RET")
    assert returned.status == "quarantined"
    assert returned.qty_on_hand == Quantity("4")
    assert app.catalog.sellable_base(product_id, actor=admin) == Quantity.zero()

    # A separate, still-safe batch proves the inspection gate itself.
    safe_product = add_product(app, admin, barcode="770010", price="20.00")
    stock_in(
        app,
        admin,
        safe_product,
        qty="5",
        batch_no="SAFE",
        expiry_date=LATER,
        supplier_id=supplier_id,
    )
    safe_sale = _sell(app, admin, "770010", quantity="2")
    safe_line = app.sales.get_sale(safe_sale.sale_id, actor=admin).lines[0]

    # A restock request without documented inspection is rejected atomically.
    with pytest.raises(ValidationError) as caught:
        app.sales.return_sale(
            admin,
            sale_id=safe_sale.sale_id,
            lines=[
                ReturnLineInput(
                    sale_item_id=safe_line.id,
                    qty_units=Quantity("1"),
                    disposition="restock",
                )
            ],
            refund_mode="cash",
            reason="إرجاع بلا فحص",
        )
    assert "مرجع فحص موثق" in str(caught.value)
    assert _batch(app, safe_product, "SAFE").qty_on_hand == Quantity("3")
    with app.db.read() as session:
        assert session.query(SaleReturn).count() == 1  # Failed attempt rolled back.

    # A documented inspection by an authorised user restocks normally.
    app.sales.return_sale(
        admin,
        sale_id=safe_sale.sale_id,
        lines=[
            ReturnLineInput(
                sale_item_id=safe_line.id,
                qty_units=Quantity("1"),
                disposition="restock",
                inspection_reference="INSPECTION-2031-0007",
            )
        ],
        refund_mode="cash",
        reason="إرجاع بعد فحص موثق",
    )
    restocked = _batch(app, safe_product, "SAFE")
    assert restocked.status == "active"
    assert restocked.qty_on_hand == Quantity("4")
    assert app.catalog.sellable_base(safe_product, actor=admin) == Quantity("4")


def test_restock_without_restock_permission_is_rejected(app: AppContainer, admin: Actor) -> None:
    product_id = add_product(app, admin, barcode="770005", price="20.00")
    stock_in(app, admin, product_id, qty="5", batch_no="PERM", expiry_date=LATER)
    open_shift(app, admin)
    sale = _sell(app, admin, "770005")
    line = app.sales.get_sale(sale.sale_id, actor=admin).lines[0]
    limited = Actor(
        user_id=admin.user_id,
        username="limited",
        full_name="مستخدم بصلاحية مرتجع فقط",
        role_code="LIMITED",
        permissions=frozenset({SALES_RETURN}),
    )

    with pytest.raises(ValidationError) as caught:
        app.sales.return_sale(
            limited,
            sale_id=sale.sale_id,
            lines=[
                ReturnLineInput(
                    sale_item_id=line.id,
                    qty_units=Quantity("1"),
                    disposition="restock",
                    inspection_reference="INSPECTION-LIMITED",
                )
            ],
            refund_mode="cash",
            reason="محاولة إرجاع بلا تفويض",
        )
    assert "صلاحية" in str(caught.value)
    assert _batch(app, product_id, "PERM").qty_on_hand == Quantity("4")


def test_quarantine_and_writeoff_failures_roll_back_every_balance(
    app: AppContainer, admin: Actor, monkeypatch: pytest.MonkeyPatch
) -> None:
    product_id = add_product(app, admin, barcode="770006", price="20.00")
    stock_in(app, admin, product_id, qty="5", batch_no="ATOMIC", expiry_date=LATER, cost="10.00")
    batch = _batch(app, product_id, "ATOMIC")

    def broken_audit(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("audit storage failure")

    monkeypatch.setattr("pharmadesk.application.inventory_service.write_audit", broken_audit)
    with pytest.raises(RuntimeError):
        app.inventory.quarantine(admin, batch_id=batch.id, reason="اختبار ذرية الحجر")
    unchanged = _batch(app, product_id, "ATOMIC")
    assert unchanged.status == "active"
    assert unchanged.qty_on_hand == Quantity("5")

    with pytest.raises(RuntimeError):
        app.inventory.write_off(
            admin, batch_id=batch.id, reason="اختبار ذرية الإعدام", approver="مدير"
        )
    unchanged = _batch(app, product_id, "ATOMIC")
    assert unchanged.status == "active"
    assert unchanged.qty_on_hand == Quantity("5")
    assert app.catalog.get_product(product_id, actor=admin).on_hand == Quantity("5")
    assert "inventory.quarantine" not in _audit_actions(app)
    assert "inventory.writeoff" not in _audit_actions(app)

    monkeypatch.undo()
    app.inventory.quarantine(admin, batch_id=batch.id, reason="حجر موثق")
    assert _batch(app, product_id, "ATOMIC").status == "quarantined"
    assert "inventory.quarantine" in _audit_actions(app)

    app.inventory.write_off(
        admin, batch_id=batch.id, reason="إعدام بعد الحجر", approver="مدير مسؤول"
    )
    destroyed = _batch(app, product_id, "ATOMIC")
    assert destroyed.status == "writeoff"
    assert destroyed.qty_on_hand == Quantity.zero()
    assert app.catalog.get_product(product_id, actor=admin).on_hand == Quantity.zero()
    assert "inventory.writeoff" in _audit_actions(app)


def test_purchasing_cannot_receive_into_expired_or_quarantined_batch(
    app: AppContainer, admin: Actor, clock: FixedClock
) -> None:
    product_id = add_product(app, admin, barcode="770007", price="20.00")
    supplier_id = add_supplier(app, admin, name="مورد الاستلام الآمن")
    stock_in(
        app,
        admin,
        product_id,
        qty="5",
        batch_no="QUAR",
        expiry_date=LATER,
        supplier_id=supplier_id,
    )
    quarantined = _batch(app, product_id, "QUAR")
    app.inventory.quarantine(admin, batch_id=quarantined.id, reason="حجر قبل استلام دفعة")

    with pytest.raises(ValidationError):
        stock_in(
            app,
            admin,
            product_id,
            qty="1",
            batch_no="QUAR",
            expiry_date=LATER,
            supplier_id=supplier_id,
        )
    assert _batch(app, product_id, "QUAR").qty_on_hand == Quantity("5")

    stock_in(
        app,
        admin,
        product_id,
        qty="5",
        batch_no="OLD",
        expiry_date=NEXT_DAY,
        supplier_id=supplier_id,
    )
    clock.advance(2)
    with pytest.raises(ValidationError):
        stock_in(
            app,
            admin,
            product_id,
            qty="1",
            batch_no="OLD",
            expiry_date=NEXT_DAY,
            supplier_id=supplier_id,
        )
    assert _batch(app, product_id, "OLD").qty_on_hand == Quantity("5")


def test_backup_restore_preserves_movements_and_audit_chain(
    app: AppContainer,
    admin: Actor,
    workspace: WorkspacePaths,
    tmp_path: Path,
) -> None:
    product_id = add_product(app, admin, barcode="770008", price="20.00")
    stock_in(app, admin, product_id, qty="5", batch_no="BK", expiry_date=LATER, cost="10.00")
    open_shift(app, admin)
    _sell(app, admin, "770008")
    quarantined = _batch(app, product_id, "BK")
    app.inventory.quarantine(admin, batch_id=quarantined.id, reason="حجر قبل النسخة")

    with app.db.read() as session:
        movements_before = session.query(StockMovement).count()
        chain_ok, _ = verify_audit_chain(session)
        assert chain_ok
    backup = app.backup.create_backup(admin, note="اختبار الحركات والتدقيق")

    second_paths = WorkspacePaths.development(tmp_path / "restore")
    second_paths.ensure_directories()
    copied = second_paths.backups / "imported.pdbk.zip"
    copied.write_bytes(Path(backup.path).read_bytes())
    second = AppContainer.create(second_paths)
    try:
        second_admin = second.create_initial_admin(
            full_name="مدير الاستعادة", username="restore_admin", password="StrongPass1"
        )
        second.backup.restore_backup(second_admin, copied, confirmation="استعادة")

        with second.db.read() as session:
            assert session.query(StockMovement).count() == movements_before
            actions = set(session.scalars(select(AuditLog.action)).all())
            assert {"purchase.post", "sale.post", "inventory.quarantine"}.issubset(actions)
            chain_ok, message = verify_audit_chain(session)
            assert chain_ok, message
    finally:
        second.close()


def test_adjustment_cannot_resurrect_an_expired_batch(
    app: AppContainer, admin: Actor, clock: FixedClock
) -> None:
    product_id = add_product(app, admin, barcode="770009", price="20.00")
    stock_in(app, admin, product_id, qty="5", batch_no="ADJ", expiry_date=NEXT_DAY)
    batch = _batch(app, product_id, "ADJ")

    clock.advance(2)
    with pytest.raises(ValidationError):
        app.inventory.adjust(
            admin,
            batch_id=batch.id,
            qty_delta=Quantity("1"),
            reason="محاولة إضافة لتشغيلة منتهية",
        )
    assert _batch(app, product_id, "ADJ").qty_on_hand == Quantity("5")

    with app.db.transaction() as session:
        stored = session.get(Batch, batch.id)
        assert stored is not None
        assert stored.status == "active"  # Never silently rewritten by time.


def test_void_quarantines_batch_that_expired_during_an_open_shift(
    app: AppContainer, admin: Actor, clock: FixedClock
) -> None:
    """Regression: void must use the real clock, not the shift's business_date.

    A shift opened on ``BASE_DAY`` can stay open past midnight.  If its stock
    expires while it is still open, deleting the invoice must not put the units
    back into sellable stock.  The movement keeps the accounting business date,
    but the expiry decision is made from ``Clock.today()``.
    """
    product_id = add_product(app, admin, barcode="770010", price="20.00")
    stock_in(app, admin, product_id, qty="5", batch_no="VOID", expiry_date=NEXT_DAY)
    shift_id = open_shift(app, admin)
    sale = _sell(app, admin, "770010")

    clock.advance(2)  # Same open shift; the batch has now expired in real time.

    app.sales.void_sale(admin, sale_id=sale.sale_id, reason="إلغاء بعد منتصف الليل")

    voided = _batch(app, product_id, "VOID")
    assert voided.status == "quarantined"
    assert voided.qty_on_hand == Quantity("5")  # Physical stock is restored.
    assert app.catalog.sellable_base(product_id, actor=admin) == Quantity.zero()

    with app.db.read() as session:
        movement = session.scalar(
            select(StockMovement).where(
                StockMovement.movement_type == "sale_void",
                StockMovement.ref_id == sale.sale_id,
            )
        )
        assert movement is not None
        assert movement.business_date == BASE_DAY.isoformat()
        assert movement.shift_id == shift_id
