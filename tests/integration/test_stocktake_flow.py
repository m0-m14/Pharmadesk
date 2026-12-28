"""Stocktake happy path: snapshot, blind counting, re-counts, reasons and posting."""

from __future__ import annotations

import pytest
from sqlalchemy import func, select
from tests.support import add_product, add_supplier, stock_in, user_with_role

from pharmadesk.application.errors import ConflictError, NotFoundError, ValidationError
from pharmadesk.application.permissions import Actor, PermissionDeniedError
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.domain.stocktake import REASON_COUNT_ERROR
from pharmadesk.infrastructure.persistence.models import (
    Batch,
    Product,
    StockMovement,
    StocktakeCount,
    StocktakeLine,
)


def _app(container: object) -> AppContainer:
    assert isinstance(container, AppContainer)
    return container


def _seed(
    app: AppContainer,
    admin: Actor,
    *,
    name: str = "باراسيتامول 500 مجم",
    barcode: str = "123456",
    batch_no: str = "B-001",
    qty: str = "100",
    expiry_date: str = "2030-12-31",
) -> tuple[int, int]:
    product_id = add_product(app, admin, name=name, barcode=barcode)
    supplier_id = add_supplier(app, admin, name=f"مورد {batch_no}")
    stock_in(
        app,
        admin,
        product_id,
        qty=qty,
        batch_no=batch_no,
        expiry_date=expiry_date,
        supplier_id=supplier_id,
    )
    with app.db.read() as session:
        batch = session.scalar(
            select(Batch).where(Batch.product_id == product_id, Batch.batch_no == batch_no)
        )
        assert batch is not None
        return product_id, batch.id


def _batch_state(app: AppContainer, batch_id: int) -> tuple[str, Quantity]:
    with app.db.read() as session:
        batch = session.get(Batch, batch_id)
        assert batch is not None
        return batch.status, batch.qty_on_hand_base


def _product_exists(app: AppContainer, product_id: int) -> tuple[Quantity, Money]:
    with app.db.read() as session:
        product = session.get(Product, product_id)
        assert product is not None
        return product.on_hand_base, product.cost_wac


def _count_rows(app: AppContainer, session_id: int) -> list[StocktakeCount]:
    with app.db.read() as session:
        return list(
            session.scalars(
                select(StocktakeCount)
                .where(StocktakeCount.session_id == session_id)
                .order_by(StocktakeCount.attempt_no)
            ).all()
        )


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


def test_snapshot_freezes_expected_and_posting_applies_variance(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = admin
    assert isinstance(actor, Actor)
    product_id, batch_id = _seed(app, actor)

    session_id = app.stocktake.create_session(actor, notes="جرد أسبوعي")

    detail = app.stocktake.get_session(actor, session_id)
    assert detail.session.status == "counting"
    assert detail.session.is_blind is True
    assert detail.session.line_count == 1
    assert detail.expected_visible is False
    line = detail.lines[0]
    assert line.batch_id == batch_id
    assert line.expected_qty is None
    assert line.variance_qty is None
    assert line.variance_value is None

    first = app.stocktake.count(actor, session_id, batch_id=batch_id, quantity=Quantity("95"))
    assert first.attempt_no == 1
    assert first.previous_qty is None
    assert first.counted_qty == Quantity("95")

    second = app.stocktake.count(actor, session_id, batch_id=batch_id, quantity=Quantity("92"))
    assert second.attempt_no == 2
    assert second.previous_qty == Quantity("95")

    rows = _count_rows(app, session_id)
    assert [row.attempt_no for row in rows] == [1, 2]
    assert [row.counted_qty_base for row in rows] == [Quantity("95"), Quantity("92")]
    assert [row.previous_qty_base for row in rows] == [None, Quantity("95")]

    # Counting never writes stock movements.
    assert _batch_state(app, batch_id)[1] == Quantity("100")
    assert _stocktake_movements(app, session_id) == []

    app.stocktake.start_review(actor, session_id)
    reviewed = app.stocktake.get_session(actor, session_id)
    assert reviewed.session.status == "review"
    assert reviewed.expected_visible is True
    assert reviewed.lines[0].expected_qty == Quantity("100")
    assert reviewed.lines[0].variance_qty == Quantity("-8")
    assert reviewed.lines[0].attempt_count == 2

    app.stocktake.set_line_reason(
        actor,
        session_id,
        batch_id=batch_id,
        reason_code=REASON_COUNT_ERROR,
    )

    result = app.stocktake.post(actor, session_id)
    assert result.movements == 1
    assert result.loss_lines == 1
    assert result.gain_lines == 0
    assert result.gain_value == Money.zero()
    assert result.loss_value == Money("-80")

    assert _batch_state(app, batch_id) == ("active", Quantity("92"))
    on_hand, wac = _product_exists(app, product_id)
    assert on_hand == Quantity("92")
    moved = _stocktake_movements(app, session_id)
    assert len(moved) == 1
    assert moved[0].movement_type == "stocktake_loss"
    assert moved[0].qty_delta_base == Quantity("-8")
    assert "خطأ عد" in moved[0].reason
    # Cost of the batch and the product WAC are untouched by a stocktake.
    with app.db.read() as session:
        batch = session.get(Batch, batch_id)
        assert batch is not None
        assert batch.unit_cost_base == Money("10.00")
    assert wac == Money("10.00")

    with pytest.raises(ConflictError) as caught:
        app.stocktake.post(actor, session_id)
    assert caught.value.code == "already_posted"
    assert len(_stocktake_movements(app, session_id)) == 1


def test_uncounted_lines_are_not_touched(container: object, admin: object) -> None:
    app = _app(container)
    actor = admin
    assert isinstance(actor, Actor)
    first_product, first_batch = _seed(
        app, actor, name="دواء أول", barcode="111222", batch_no="A-1", qty="50"
    )
    second_product, second_batch = _seed(
        app, actor, name="دواء ثانٍ", barcode="333444", batch_no="B-2", qty="40"
    )

    session_id = app.stocktake.create_session(actor)
    detail = app.stocktake.get_session(actor, session_id)
    assert detail.session.line_count == 2

    app.stocktake.count(actor, session_id, batch_id=first_batch, quantity=Quantity("48"))
    app.stocktake.start_review(actor, session_id)
    app.stocktake.set_line_reason(
        actor, session_id, batch_id=first_batch, reason_code=REASON_COUNT_ERROR
    )
    result = app.stocktake.post(actor, session_id)

    assert result.movements == 1
    assert _batch_state(app, first_batch)[1] == Quantity("48")
    assert _batch_state(app, second_batch)[1] == Quantity("40")
    assert _product_exists(app, second_product)[0] == Quantity("40")
    assert _product_exists(app, first_product)[0] == Quantity("48")
    moved_batches = {movement.batch_id for movement in _stocktake_movements(app, session_id)}
    assert moved_batches == {first_batch}


def test_equal_count_posts_without_movement(container: object, admin: object) -> None:
    app = _app(container)
    actor = admin
    assert isinstance(actor, Actor)
    _product_id, batch_id = _seed(app, actor, qty="30")

    session_id = app.stocktake.create_session(actor)
    app.stocktake.count(actor, session_id, batch_id=batch_id, quantity=Quantity("30"))
    app.stocktake.start_review(actor, session_id)

    result = app.stocktake.post(actor, session_id)
    assert result.movements == 0
    assert result.gain_lines == 0
    assert result.loss_lines == 0
    assert _batch_state(app, batch_id)[1] == Quantity("30")


def test_blind_count_hides_expected_from_storekeeper(container: object, admin: object) -> None:
    app = _app(container)
    owner = admin
    assert isinstance(owner, Actor)
    _product_id, batch_id = _seed(app, owner)
    keeper = user_with_role(
        app, owner, username="keeper1", role_code="STOREKEEPER", full_name="أمين مخزن"
    )

    session_id = app.stocktake.create_session(keeper)
    app.stocktake.count(keeper, session_id, batch_id=batch_id, quantity=Quantity("96"))

    blind = app.stocktake.get_session(keeper, session_id)
    assert blind.expected_visible is False
    assert blind.lines[0].expected_qty is None
    assert blind.lines[0].variance_qty is None
    assert blind.lines[0].counted_qty == Quantity("96")

    with pytest.raises(PermissionDeniedError):
        app.stocktake.start_review(keeper, session_id)

    app.stocktake.start_review(owner, session_id)
    still_blind = app.stocktake.get_session(keeper, session_id)
    assert still_blind.session.status == "review"
    assert still_blind.expected_visible is False
    assert still_blind.lines[0].expected_qty is None

    reviewer = app.stocktake.get_session(owner, session_id)
    assert reviewer.expected_visible is True
    assert reviewer.lines[0].expected_qty == Quantity("100")

    with pytest.raises(PermissionDeniedError):
        app.stocktake.post(keeper, session_id)


def test_count_by_scan_links_the_snapshot_batch(container: object, admin: object) -> None:
    app = _app(container)
    actor = admin
    assert isinstance(actor, Actor)
    _product_id, batch_id = _seed(app, actor, barcode="555666", batch_no="S-1")

    session_id = app.stocktake.create_session(actor)
    result = app.stocktake.count_by_scan(actor, session_id, raw="555666", quantity=Quantity("94"))
    assert result.batch_id == batch_id
    assert result.counted_qty == Quantity("94")
    assert result.attempt_no == 1


def test_scan_of_unknown_barcode_is_rejected(container: object, admin: object) -> None:
    app = _app(container)
    actor = admin
    assert isinstance(actor, Actor)
    _seed(app, actor)
    session_id = app.stocktake.create_session(actor)
    with pytest.raises(NotFoundError):
        app.stocktake.count_by_scan(actor, session_id, raw="999000", quantity=Quantity("1"))


def test_scan_with_two_batches_requires_batch_choice(container: object, admin: object) -> None:
    app = _app(container)
    actor = admin
    assert isinstance(actor, Actor)
    product_id = add_product(app, actor, barcode="777888")
    supplier_id = add_supplier(app, actor, name="مورد التشغيلتين")
    stock_in(
        app,
        actor,
        product_id,
        qty="10",
        batch_no="X-1",
        expiry_date="2030-01-31",
        supplier_id=supplier_id,
    )
    stock_in(
        app,
        actor,
        product_id,
        qty="10",
        batch_no="X-2",
        expiry_date="2031-01-31",
        supplier_id=supplier_id,
    )

    session_id = app.stocktake.create_session(actor)
    with pytest.raises(ValidationError):
        app.stocktake.count_by_scan(actor, session_id, raw="777888", quantity=Quantity("1"))


def test_negative_counted_quantity_is_rejected(container: object, admin: object) -> None:
    app = _app(container)
    actor = admin
    assert isinstance(actor, Actor)
    _product_id, batch_id = _seed(app, actor)
    session_id = app.stocktake.create_session(actor)
    with pytest.raises(ValidationError):
        app.stocktake.count(actor, session_id, batch_id=batch_id, quantity=Quantity("-0.001"))


def test_gain_on_expired_batch_is_refused(container: object, admin: object) -> None:
    app = _app(container)
    actor = admin
    assert isinstance(actor, Actor)
    _product_id, batch_id = _seed(app, actor, batch_no="EXP-1", qty="5", expiry_date="2000-01-01")

    session_id = app.stocktake.create_session(actor)
    app.stocktake.count(actor, session_id, batch_id=batch_id, quantity=Quantity("7"))
    app.stocktake.start_review(actor, session_id)
    app.stocktake.set_line_reason(
        actor, session_id, batch_id=batch_id, reason_code=REASON_COUNT_ERROR
    )

    with pytest.raises(ValidationError):
        app.stocktake.post(actor, session_id)
    assert _batch_state(app, batch_id)[1] == Quantity("5")
    assert _stocktake_movements(app, session_id) == []


def test_line_is_scoped_to_its_session(container: object, admin: object) -> None:
    app = _app(container)
    actor = admin
    assert isinstance(actor, Actor)
    _product_id, batch_id = _seed(app, actor)
    first = app.stocktake.create_session(actor)
    second = app.stocktake.create_session(actor)

    # Both sessions cover the same batch; counting in one must not leak to the other.
    app.stocktake.count(actor, first, batch_id=batch_id, quantity=Quantity("90"))
    with app.db.read() as session:
        lines = list(
            session.scalars(select(StocktakeLine).where(StocktakeLine.session_id == second)).all()
        )
        assert lines and all(line.counted_qty_base is None for line in lines)
    with app.db.read() as session:
        assert session.scalar(select(func.count(StocktakeCount.id))) == 1
