"""P1 WAC recalculation across purchase returns, adjustments and stocktake."""

from __future__ import annotations

import json

import pytest
from sqlalchemy import select
from tests.support import add_product, add_supplier, stock_in, user_with_role

from pharmadesk.application.dto import BatchRow, PurchaseLineInput
from pharmadesk.application.errors import ValidationError
from pharmadesk.application.permissions import (
    REPORTS_COST,
    Actor,
    PermissionDeniedError,
)
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.domain.stocktake import REASON_COUNT_ERROR
from pharmadesk.infrastructure.persistence.models import (
    AuditLog,
    StockMovement,
    StocktakeLine,
)
from pharmadesk.infrastructure.persistence.session import local_today_iso
from pharmadesk.ui.pages.inventory import AdjustDialog


def _app(container: object) -> AppContainer:
    assert isinstance(container, AppContainer)
    return container


def _actor(admin: object) -> Actor:
    assert isinstance(admin, Actor)
    return admin


def _unit_id(app: AppContainer, actor: Actor, product_id: int) -> int:
    detail = app.catalog.get_product(product_id, actor=actor)
    return next(unit.id for unit in detail.units if unit.is_default_sale)


def _buy(
    app: AppContainer,
    actor: Actor,
    product_id: int,
    supplier_id: int,
    *,
    qty: str,
    cost: str,
    batch_no: str,
) -> tuple[int, int]:
    invoice_id = stock_in(
        app,
        actor,
        product_id,
        qty=qty,
        cost=cost,
        batch_no=batch_no,
        expiry_date="2035-12-31",
        supplier_id=supplier_id,
    )
    detail = app.purchasing.get_invoice(invoice_id, actor=actor)
    return invoice_id, detail.lines[0].id


def _product(app: AppContainer, actor: Actor, product_id: int) -> tuple[Quantity, Money]:
    detail = app.catalog.get_product(product_id, actor=actor)
    return detail.on_hand, detail.cost_wac


def _batch(app: AppContainer, actor: Actor, product_id: int, batch_no: str) -> BatchRow:
    rows = app.inventory.list_batches(product_id=product_id, actor=actor, include_empty=True)
    return next(row for row in rows if row.batch_no == batch_no)


def _latest_movement(app: AppContainer, product_id: int, movement_type: str) -> StockMovement:
    with app.db.read() as session:
        row = session.scalar(
            select(StockMovement)
            .where(
                StockMovement.product_id == product_id,
                StockMovement.movement_type == movement_type,
            )
            .order_by(StockMovement.id.desc())
        )
    assert row is not None
    return row


def _audit_after(app: AppContainer, action: str) -> dict[str, object]:
    with app.db.read() as session:
        row = session.scalar(
            select(AuditLog).where(AuditLog.action == action).order_by(AuditLog.id.desc())
        )
    assert row is not None
    parsed = json.loads(row.after_json or "{}")
    assert isinstance(parsed, dict)
    return parsed


def test_purchase_return_uses_actual_cost_and_recalculates_wac(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="910001", price="50.00", min_stock="1")
    supplier_id = add_supplier(app, actor, name="مورد WAC مرتجع")
    _cheap_invoice, _cheap_line = _buy(
        app, actor, product_id, supplier_id, qty="10", cost="10", batch_no="WAC-A"
    )
    expensive_invoice, expensive_line = _buy(
        app, actor, product_id, supplier_id, qty="10", cost="20", batch_no="WAC-B"
    )
    assert _product(app, actor, product_id) == (Quantity("20"), Money("15"))

    app.purchasing.create_return(
        actor,
        invoice_id=expensive_invoice,
        lines=[(expensive_line, Quantity("10"))],
        reason="مرتجع بتكلفته الفعلية",
    )

    assert _product(app, actor, product_id) == (Quantity("10"), Money("10"))
    movement = _latest_movement(app, product_id, "purchase_return")
    assert movement.unit_cost_base == Money("20")
    assert _batch(app, actor, product_id, "WAC-B").unit_cost == Money("20")
    audit = _audit_after(app, "purchase.return")
    changes = audit["wac_changes"]
    assert isinstance(changes, list) and len(changes) == 1
    entry = changes[0]
    assert entry["wac_before"] == "15.0000"
    assert entry["wac_after"] == "10.0000"
    assert entry["movement_value"] == "200.0000"
    assert entry["value_target"] == "100.0000"
    assert entry["value_after"] == "100.0000"
    assert entry["wac_floor_applied"] is False


def test_purchase_return_rounding_residual_is_recorded(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="910002", price="60.00", min_stock="1")
    supplier_id = add_supplier(app, actor, name="مورد تقريب WAC")
    first_invoice, first_line = _buy(
        app, actor, product_id, supplier_id, qty="2", cost="20", batch_no="RND-A"
    )
    _buy(app, actor, product_id, supplier_id, qty="2", cost="30", batch_no="RND-B")
    assert _product(app, actor, product_id) == (Quantity("4"), Money("25"))

    app.purchasing.create_return(
        actor,
        invoice_id=first_invoice,
        lines=[(first_line, Quantity("1"))],
        reason="مرتجع جزئي للتقريب",
    )

    assert _product(app, actor, product_id) == (Quantity("3"), Money("26.6667"))
    assert app.inventory.total_stock_value(actor) == Money("80.0001")
    audit = _audit_after(app, "purchase.return")
    entry = audit["wac_changes"][0]  # type: ignore[index]
    assert entry["value_target"] == "80.0000"
    assert entry["value_after"] == "80.0001"
    assert entry["rounding_residual"] == "-0.0001"


def test_full_return_keeps_last_wac_and_records_zero_qty_residual(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="910003", price="60.00", min_stock="1")
    supplier_id = add_supplier(app, actor, name="مورد تصفير الكمية")
    cheap_invoice, cheap_line = _buy(
        app, actor, product_id, supplier_id, qty="10", cost="10", batch_no="ZERO-A"
    )
    expensive_invoice, expensive_line = _buy(
        app, actor, product_id, supplier_id, qty="10", cost="20", batch_no="ZERO-B"
    )
    cheap_batch = _batch(app, actor, product_id, "ZERO-A")
    app.inventory.adjust(
        actor,
        batch_id=cheap_batch.id,
        qty_delta=Quantity("-5"),
        reason="تخفيض بقيمة WAC قبل المرتجع",
    )
    app.purchasing.create_return(
        actor,
        invoice_id=expensive_invoice,
        lines=[(expensive_line, Quantity("10"))],
        reason="مرتجع التشغيلة المرتفعة",
    )
    assert _product(app, actor, product_id) == (Quantity("5"), Money("5"))

    app.purchasing.create_return(
        actor,
        invoice_id=cheap_invoice,
        lines=[(cheap_line, Quantity("5"))],
        reason="إرجاع آخر كمية للصنف",
    )

    assert _product(app, actor, product_id) == (Quantity.zero(), Money("5"))
    audit = _audit_after(app, "purchase.return")
    entry = audit["wac_changes"][0]  # type: ignore[index]
    assert entry["qty_before"] == "5.000"
    assert entry["qty_after"] == "0.000"
    assert entry["wac_before"] == "5.0000"
    assert entry["wac_after"] == "5.0000"
    assert entry["zero_qty_residual"] == "-25.0000"
    assert entry["shortfall"] == "0.0000"
    assert entry["wac_floor_applied"] is False

    _buy(app, actor, product_id, supplier_id, qty="10", cost="20", batch_no="ZERO-C")
    assert _product(app, actor, product_id) == (Quantity("10"), Money("20"))


def test_negative_remaining_value_floors_wac_and_records_shortfall(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="910004", price="60.00", min_stock="1")
    supplier_id = add_supplier(app, actor, name="مورد أرضية WAC")
    _buy(app, actor, product_id, supplier_id, qty="10", cost="10", batch_no="FLOOR-A")
    expensive_invoice, expensive_line = _buy(
        app, actor, product_id, supplier_id, qty="10", cost="20", batch_no="FLOOR-B"
    )
    cheap_batch = _batch(app, actor, product_id, "FLOOR-A")
    app.inventory.adjust(
        actor,
        batch_id=cheap_batch.id,
        qty_delta=Quantity("-9"),
        reason="تخفيض يخفض القيمة الدفترية دون تكلفة البعثة المتبقية",
    )
    assert _product(app, actor, product_id) == (Quantity("11"), Money("15"))

    app.purchasing.create_return(
        actor,
        invoice_id=expensive_invoice,
        lines=[(expensive_line, Quantity("10"))],
        reason="مرتجع يتجاوز القيمة الدفترية",
    )

    assert _product(app, actor, product_id) == (Quantity("1"), Money.zero())
    audit = _audit_after(app, "purchase.return")
    entry = audit["wac_changes"][0]  # type: ignore[index]
    assert entry["wac_before"] == "15.0000"
    assert entry["wac_after"] == "0.0000"
    assert entry["value_target"] == "-35.0000"
    assert entry["value_after"] == "0.0000"
    assert entry["shortfall"] == "35.0000"
    assert entry["wac_floor_applied"] is True
    assert entry["rounding_residual"] == "0.0000"


def test_writeoff_uses_current_wac_and_keeps_it_unchanged(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="910005", price="60.00", min_stock="1")
    supplier_id = add_supplier(app, actor, name="مورد إعدام WAC")
    _buy(app, actor, product_id, supplier_id, qty="10", cost="10", batch_no="WO-A")
    _buy(app, actor, product_id, supplier_id, qty="10", cost="20", batch_no="WO-B")
    expensive_batch = _batch(app, actor, product_id, "WO-B")

    app.inventory.write_off(
        actor,
        batch_id=expensive_batch.id,
        reason="تلف اختبار WAC",
        approver="مدير الاختبار",
    )

    assert _product(app, actor, product_id) == (Quantity("10"), Money("15"))
    movement = _latest_movement(app, product_id, "expiry_writeoff")
    assert movement.qty_delta_base == Quantity("-10")
    assert movement.unit_cost_base == Money("15")
    audit = _audit_after(app, "inventory.writeoff")
    entry = audit["wac"]  # type: ignore[index]
    assert entry["wac_before"] == "15.0000"
    assert entry["wac_after"] == "15.0000"
    assert entry["movement_value"] == "150.0000"
    assert audit["movement_unit_cost"] == "15.0000"


def test_negative_adjustment_uses_current_wac_and_keeps_it_unchanged(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="910006", price="60.00", min_stock="1")
    supplier_id = add_supplier(app, actor, name="مورد تسوية سالبة WAC")
    _buy(app, actor, product_id, supplier_id, qty="10", cost="10", batch_no="NEG-A")
    _buy(app, actor, product_id, supplier_id, qty="10", cost="20", batch_no="NEG-B")
    batch = _batch(app, actor, product_id, "NEG-B")

    app.inventory.adjust(
        actor,
        batch_id=batch.id,
        qty_delta=Quantity("-4"),
        reason="تسوية سالبة",
    )

    assert _product(app, actor, product_id) == (Quantity("16"), Money("15"))
    movement = _latest_movement(app, product_id, "adjustment")
    assert movement.unit_cost_base == Money("15")
    audit = _audit_after(app, "inventory.adjust")
    entry = audit["wac"]  # type: ignore[index]
    assert entry["wac_before"] == "15.0000"
    assert entry["wac_after"] == "15.0000"
    assert entry["movement_value"] == "60.0000"
    assert audit["movement_unit_cost"] == "15.0000"


def test_positive_adjustment_without_cost_uses_current_wac(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="910007", price="60.00", min_stock="1")
    supplier_id = add_supplier(app, actor, name="مورد تسوية موجبة WAC")
    _buy(app, actor, product_id, supplier_id, qty="10", cost="10", batch_no="POS-A")
    _buy(app, actor, product_id, supplier_id, qty="10", cost="20", batch_no="POS-B")
    batch = _batch(app, actor, product_id, "POS-B")

    app.inventory.adjust(
        actor,
        batch_id=batch.id,
        qty_delta=Quantity("4"),
        reason="تسوية موجبة بالتكلفة الحالية",
    )

    assert _product(app, actor, product_id) == (Quantity("24"), Money("15"))
    movement = _latest_movement(app, product_id, "adjustment")
    assert movement.unit_cost_base == Money("15")
    audit = _audit_after(app, "inventory.adjust")
    entry = audit["wac"]  # type: ignore[index]
    assert entry["movement_value"] == "60.0000"
    assert entry["wac_after"] == "15.0000"


def test_positive_adjustment_with_specified_cost_recalculates_wac(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="910008", price="60.00", min_stock="1")
    supplier_id = add_supplier(app, actor, name="مورد تسوية بتكلفة")
    _buy(app, actor, product_id, supplier_id, qty="10", cost="10", batch_no="COST-A")
    batch = _batch(app, actor, product_id, "COST-A")

    app.inventory.adjust(
        actor,
        batch_id=batch.id,
        qty_delta=Quantity("10"),
        reason="تسوية موجبة بتكلفة محددة",
        unit_cost=Money("20"),
    )

    assert _product(app, actor, product_id) == (Quantity("20"), Money("15"))
    movement = _latest_movement(app, product_id, "adjustment")
    assert movement.unit_cost_base == Money("20")
    audit = _audit_after(app, "inventory.adjust")
    assert audit["movement_unit_cost"] == "20.0000"
    entry = audit["wac"]  # type: ignore[index]
    assert entry["wac_before"] == "10.0000"
    assert entry["wac_after"] == "15.0000"
    assert entry["movement_value"] == "200.0000"


def test_specified_cost_requires_cost_permission_and_negative_cost_is_rejected(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="910009", price="60.00", min_stock="1")
    supplier_id = add_supplier(app, actor, name="مورد صلاحية التكلفة")
    _buy(app, actor, product_id, supplier_id, qty="10", cost="10", batch_no="PERM-A")
    batch = _batch(app, actor, product_id, "PERM-A")
    keeper = user_with_role(
        app,
        actor,
        username="wac_keeper",
        role_code="STOREKEEPER",
        full_name="أمين مخزن WAC",
    )

    with pytest.raises(PermissionDeniedError) as caught:
        app.inventory.adjust(
            keeper,
            batch_id=batch.id,
            qty_delta=Quantity("2"),
            reason="محاولة تحديد تكلفة دون صلاحية",
            unit_cost=Money("20"),
        )
    assert caught.value.permission == REPORTS_COST
    assert _product(app, actor, product_id) == (Quantity("10"), Money("10"))

    with pytest.raises(ValidationError):
        app.inventory.adjust(
            actor,
            batch_id=batch.id,
            qty_delta=Quantity("1"),
            reason="تكلفة سالبة",
            unit_cost=Money("-1"),
        )

    app.inventory.adjust(
        keeper,
        batch_id=batch.id,
        qty_delta=Quantity("2"),
        reason="تسوية دون تحديد تكلفة",
    )
    assert _product(app, actor, product_id) == (Quantity("12"), Money("10"))
    assert _latest_movement(app, product_id, "adjustment").unit_cost_base == Money("10")


def test_stocktake_gain_and_loss_are_valued_at_posting_wac(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="910010", price="60.00", min_stock="1")
    supplier_id = add_supplier(app, actor, name="مورد جرد WAC")
    _buy(app, actor, product_id, supplier_id, qty="10", cost="10", batch_no="STK-A")
    _buy(app, actor, product_id, supplier_id, qty="10", cost="20", batch_no="STK-B")
    batch_a = _batch(app, actor, product_id, "STK-A")
    batch_b = _batch(app, actor, product_id, "STK-B")

    session_id = app.stocktake.create_session(actor)
    app.stocktake.count(actor, session_id, batch_id=batch_a.id, quantity=Quantity("13"))
    app.stocktake.count(actor, session_id, batch_id=batch_b.id, quantity=Quantity("8"))
    app.stocktake.start_review(actor, session_id)
    for batch_id in (batch_a.id, batch_b.id):
        app.stocktake.set_line_reason(
            actor, session_id, batch_id=batch_id, reason_code=REASON_COUNT_ERROR
        )

    result = app.stocktake.post(actor, session_id)

    assert result.gain_lines == 1
    assert result.loss_lines == 1
    assert result.gain_value == Money("45")
    assert result.loss_value == Money("-30")
    assert _product(app, actor, product_id) == (Quantity("21"), Money("15"))
    gain = _latest_movement(app, product_id, "stocktake_gain")
    loss = _latest_movement(app, product_id, "stocktake_loss")
    assert gain.unit_cost_base == Money("15")
    assert loss.unit_cost_base == Money("15")
    with app.db.read() as session:
        lines = list(
            session.scalars(
                select(StocktakeLine).where(StocktakeLine.session_id == session_id)
            ).all()
        )
    by_batch = {line.batch_id: line for line in lines}
    assert by_batch[batch_a.id].unit_cost_base == Money("15")
    assert by_batch[batch_a.id].variance_value == Money("45")
    assert by_batch[batch_b.id].unit_cost_base == Money("15")
    assert by_batch[batch_b.id].variance_value == Money("-30")
    audit = _audit_after(app, "stocktake.post")
    entries = audit["wac_changes"]
    assert isinstance(entries, list) and len(entries) == 2
    assert all(entry["wac_before"] == "15.0000" for entry in entries)
    assert all(entry["wac_after"] == "15.0000" for entry in entries)


def test_stocktake_posting_revalues_counted_line_at_posting_wac(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="910011", price="60.00", min_stock="1")
    supplier_id = add_supplier(app, actor, name="مورد إعادة تقييم الجرد")
    _buy(app, actor, product_id, supplier_id, qty="10", cost="10", batch_no="REVAL-A")
    batch_a = _batch(app, actor, product_id, "REVAL-A")

    session_id = app.stocktake.create_session(actor)
    app.stocktake.count(actor, session_id, batch_id=batch_a.id, quantity=Quantity("8"))
    with app.db.read() as session:
        line = session.scalar(
            select(StocktakeLine).where(
                StocktakeLine.session_id == session_id,
                StocktakeLine.batch_id == batch_a.id,
            )
        )
        assert line is not None
        assert line.variance_value == Money("-20")

    # A purchase of another batch changes the product WAC without touching A.
    _buy(app, actor, product_id, supplier_id, qty="10", cost="30", batch_no="REVAL-B")
    assert _product(app, actor, product_id) == (Quantity("20"), Money("20"))
    app.stocktake.start_review(actor, session_id)
    app.stocktake.set_line_reason(
        actor, session_id, batch_id=batch_a.id, reason_code=REASON_COUNT_ERROR
    )

    result = app.stocktake.post(actor, session_id)

    assert result.loss_value == Money("-40")
    assert _product(app, actor, product_id) == (Quantity("18"), Money("20"))
    movement = _latest_movement(app, product_id, "stocktake_loss")
    assert movement.unit_cost_base == Money("20")
    with app.db.read() as session:
        posted = session.scalar(
            select(StocktakeLine).where(
                StocktakeLine.session_id == session_id,
                StocktakeLine.batch_id == batch_a.id,
            )
        )
        assert posted is not None
        assert posted.unit_cost_base == Money("20")
        assert posted.variance_value == Money("-40")


def test_purchase_return_aggregates_multiple_lines_for_same_product(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="910012", price="60.00", min_stock="1")
    supplier_id = add_supplier(app, actor, name="مورد مرتجع متعدد البنود")
    unit_id = _unit_id(app, actor, product_id)
    invoice_id = app.purchasing.create_purchase(
        actor,
        supplier_id=supplier_id,
        invoice_date=local_today_iso(app.clock),
        items=[
            PurchaseLineInput(
                product_id=product_id,
                unit_id=unit_id,
                qty_units=Quantity("5"),
                unit_cost=Money("10"),
                batch_no="MULTI-A",
                expiry_date="2035-12-31",
            ),
            PurchaseLineInput(
                product_id=product_id,
                unit_id=unit_id,
                qty_units=Quantity("5"),
                unit_cost=Money("20"),
                batch_no="MULTI-B",
                expiry_date="2035-12-31",
            ),
        ],
        auto_post=True,
    )
    detail = app.purchasing.get_invoice(invoice_id, actor=actor)
    assert _product(app, actor, product_id) == (Quantity("10"), Money("15"))

    app.purchasing.create_return(
        actor,
        invoice_id=invoice_id,
        lines=[
            (detail.lines[0].id, Quantity("2")),
            (detail.lines[1].id, Quantity("3")),
        ],
        reason="مرتجع بندين لنفس الصنف",
    )

    assert _product(app, actor, product_id) == (Quantity("5"), Money("14"))
    audit = _audit_after(app, "purchase.return")
    entries = audit["wac_changes"]
    assert isinstance(entries, list) and len(entries) == 1
    entry = entries[0]
    assert entry["movement_value"] == "80.0000"
    assert entry["value_target"] == "70.0000"
    assert entry["wac_after"] == "14.0000"


def test_adjust_dialog_cost_field_requires_cost_permission_and_positive_delta(
    qtbot: object, container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="910013", price="60.00", min_stock="1")
    supplier_id = add_supplier(app, actor, name="مورد واجهة WAC")
    _buy(app, actor, product_id, supplier_id, qty="10", cost="10", batch_no="UI-A")
    batch = _batch(app, actor, product_id, "UI-A")

    dialog = AdjustDialog(app, batch)
    assert hasattr(qtbot, "addWidget")
    qtbot.addWidget(dialog)  # type: ignore[attr-defined]
    assert dialog.unit_cost.isEnabled() is False
    dialog.delta.setText("5")
    assert dialog.unit_cost.isEnabled() is True
    dialog.delta.setText("-2")
    assert dialog.unit_cost.isEnabled() is False

    keeper = user_with_role(
        app,
        actor,
        username="wac_ui_keeper",
        role_code="STOREKEEPER",
        full_name="أمين مخزن واجهة WAC",
    )
    app.actor = keeper
    keeper_dialog = AdjustDialog(app, batch)
    qtbot.addWidget(keeper_dialog)  # type: ignore[attr-defined]
    keeper_dialog.delta.setText("5")
    assert keeper_dialog.unit_cost.isEnabled() is False
    app.actor = actor
