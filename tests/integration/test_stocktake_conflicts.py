"""Stocktake conflicts: a moved balance blocks the whole session atomically."""

from __future__ import annotations

import pytest
from sqlalchemy import select
from tests.support import add_product, add_supplier, stock_in

from pharmadesk.application.errors import ValidationError
from pharmadesk.application.permissions import Actor
from pharmadesk.application.stocktake_service import StocktakeConflictError
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.domain.quantity import Quantity
from pharmadesk.domain.stocktake import REASON_COUNT_ERROR, REASON_OTHER
from pharmadesk.infrastructure.persistence.models import Batch, StockMovement


def _app(container: object) -> AppContainer:
    assert isinstance(container, AppContainer)
    return container


def _seed(
    app: AppContainer,
    admin: Actor,
    *,
    name: str = "دواء",
    barcode: str = "123456",
    batch_no: str = "B-001",
    qty: str = "100",
) -> tuple[int, int]:
    product_id = add_product(app, admin, name=name, barcode=barcode)
    supplier_id = add_supplier(app, admin, name=f"مورد {batch_no}")
    stock_in(app, admin, product_id, qty=qty, batch_no=batch_no, supplier_id=supplier_id)
    with app.db.read() as session:
        batch = session.scalar(
            select(Batch).where(Batch.product_id == product_id, Batch.batch_no == batch_no)
        )
        assert batch is not None
        return product_id, batch.id


def _qty(app: AppContainer, batch_id: int) -> Quantity:
    with app.db.read() as session:
        batch = session.get(Batch, batch_id)
        assert batch is not None
        return batch.qty_on_hand_base


def _stocktake_movements(app: AppContainer, session_id: int) -> list[StockMovement]:
    with app.db.read() as session:
        return list(
            session.scalars(
                select(StockMovement).where(
                    StockMovement.ref_type == "stocktake",
                    StockMovement.ref_id == session_id,
                )
            ).all()
        )


def _status(app: AppContainer, actor: Actor, session_id: int) -> str:
    return app.stocktake.get_session(actor, session_id).session.status


def test_balance_change_after_snapshot_blocks_the_whole_session(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = admin
    assert isinstance(actor, Actor)
    _product_a, batch_a = _seed(
        app, actor, name="دواء أول", barcode="111222", batch_no="A-1", qty="100"
    )
    _product_b, batch_b = _seed(
        app, actor, name="دواء ثانٍ", barcode="333444", batch_no="B-2", qty="50"
    )

    session_id = app.stocktake.create_session(actor)
    app.stocktake.count(actor, session_id, batch_id=batch_a, quantity=Quantity("95"))
    app.stocktake.count(actor, session_id, batch_id=batch_b, quantity=Quantity("48"))
    app.stocktake.start_review(actor, session_id)
    app.stocktake.set_line_reason(
        actor, session_id, batch_id=batch_a, reason_code=REASON_COUNT_ERROR
    )
    app.stocktake.set_line_reason(
        actor, session_id, batch_id=batch_b, reason_code=REASON_COUNT_ERROR
    )

    # A sale-like adjustment lands on one batch after the snapshot.
    app.inventory.adjust(
        actor, batch_id=batch_a, qty_delta=Quantity("-3"), reason="بيع أثناء الجرد"
    )
    assert _qty(app, batch_a) == Quantity("97")

    with pytest.raises(StocktakeConflictError) as caught:
        app.stocktake.post(actor, session_id)

    conflicts = caught.value.conflicts
    assert len(conflicts) == 1
    conflict = conflicts[0]
    assert conflict.batch_no == "A-1"
    assert conflict.expected_qty == Quantity("100")
    assert conflict.current_qty == Quantity("97")
    assert conflict.counted_qty == Quantity("95")
    assert conflict.variance_qty == Quantity("-5")
    assert "adjustment" in conflict.last_movement

    # All-or-nothing: the clean batch was not posted and no stocktake movement exists.
    assert _stocktake_movements(app, session_id) == []
    assert _qty(app, batch_a) == Quantity("97")
    assert _qty(app, batch_b) == Quantity("50")
    assert _status(app, actor, session_id) == "review"

    app.stocktake.cancel(actor, session_id, reason="تعارض أرصدة بعد اللقطة")
    assert _status(app, actor, session_id) == "cancelled"
    with pytest.raises(ValidationError):
        app.stocktake.cancel(actor, session_id, reason="مرة أخرى")
    with pytest.raises(ValidationError):
        app.stocktake.post(actor, session_id)


def test_net_unchanged_balance_still_conflicts(container: object, admin: object) -> None:
    app = _app(container)
    actor = admin
    assert isinstance(actor, Actor)
    _product_id, batch_id = _seed(app, actor)

    session_id = app.stocktake.create_session(actor)
    app.stocktake.count(actor, session_id, batch_id=batch_id, quantity=Quantity("95"))
    app.stocktake.start_review(actor, session_id)
    app.stocktake.set_line_reason(
        actor, session_id, batch_id=batch_id, reason_code=REASON_COUNT_ERROR
    )

    # Two movements cancel out; the physical balance is back to 100.
    app.inventory.adjust(actor, batch_id=batch_id, qty_delta=Quantity("-4"), reason="صرف")
    app.inventory.adjust(actor, batch_id=batch_id, qty_delta=Quantity("4"), reason="مرتجع")
    assert _qty(app, batch_id) == Quantity("100")

    with pytest.raises(StocktakeConflictError) as caught:
        app.stocktake.post(actor, session_id)
    assert caught.value.conflicts[0].current_qty == Quantity("100")


def test_posting_requires_review_and_variance_reasons(container: object, admin: object) -> None:
    app = _app(container)
    actor = admin
    assert isinstance(actor, Actor)
    _product_id, batch_id = _seed(app, actor)

    session_id = app.stocktake.create_session(actor)
    app.stocktake.count(actor, session_id, batch_id=batch_id, quantity=Quantity("90"))

    with pytest.raises(ValidationError):
        app.stocktake.post(actor, session_id)
    with pytest.raises(ValidationError):
        app.stocktake.set_line_reason(
            actor, session_id, batch_id=batch_id, reason_code=REASON_COUNT_ERROR
        )

    app.stocktake.start_review(actor, session_id)
    with pytest.raises(ValidationError):
        app.stocktake.post(actor, session_id)

    app.stocktake.set_line_reason(
        actor, session_id, batch_id=batch_id, reason_code=REASON_COUNT_ERROR
    )
    with pytest.raises(ValidationError):
        app.stocktake.set_line_reason(
            actor, session_id, batch_id=batch_id, reason_code=REASON_OTHER
        )

    app.stocktake.set_line_reason(
        actor,
        session_id,
        batch_id=batch_id,
        reason_code=REASON_OTHER,
        note="فرق غير مفسر بعد مراجعة الرف",
    )
    result = app.stocktake.post(actor, session_id)
    assert result.movements == 1


def test_cancel_keeps_stock_untouched(container: object, admin: object) -> None:
    app = _app(container)
    actor = admin
    assert isinstance(actor, Actor)
    _product_id, batch_id = _seed(app, actor)

    session_id = app.stocktake.create_session(actor)
    app.stocktake.count(actor, session_id, batch_id=batch_id, quantity=Quantity("80"))
    app.stocktake.cancel(actor, session_id, reason="إعادة جدولة الجرد")

    assert _status(app, actor, session_id) == "cancelled"
    assert _qty(app, batch_id) == Quantity("100")
    assert _stocktake_movements(app, session_id) == []
    with pytest.raises(ValidationError):
        app.stocktake.post(actor, session_id)


def test_cancel_requires_a_reason(container: object, admin: object) -> None:
    app = _app(container)
    actor = admin
    assert isinstance(actor, Actor)
    _seed(app, actor)
    session_id = app.stocktake.create_session(actor)
    with pytest.raises(ValidationError):
        app.stocktake.cancel(actor, session_id, reason="   ")
