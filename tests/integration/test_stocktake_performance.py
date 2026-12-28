"""Development performance targets for the stocktake snapshot and posting.

Targets (owner decision 13) are goals, not a system ceiling:

* snapshot of 5,000 batches within 2 seconds;
* posting 500 variances within 3 seconds.
"""

from __future__ import annotations

import time

import pytest
from sqlalchemy import select, update
from tests.support import add_product

from pharmadesk.application.permissions import Actor
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.domain.stocktake import REASON_COUNT_ERROR
from pharmadesk.infrastructure.persistence.models import Batch, Product, StocktakeLine

SNAPSHOT_BATCHES = 5_000
POST_VARIANCES = 500
SNAPSHOT_TARGET_SECONDS = 2.0
POST_TARGET_SECONDS = 3.0


def _app(container: object) -> AppContainer:
    assert isinstance(container, AppContainer)
    return container


def _bulk_batches(app: AppContainer, product_id: int, *, count: int, qty: str = "10") -> None:
    received = "2026-01-01T00:00:00.000Z"
    with app.db.transaction() as session:
        product = session.get(Product, product_id)
        assert product is not None
        session.add_all(
            [
                Batch(
                    uid=f"{index:026d}",
                    product_id=product_id,
                    batch_no=f"BULK-{index:05d}",
                    expiry_date="2030-12-31",
                    received_at=received,
                    unit_cost_base=Money("10.00"),
                    qty_received_base=Quantity(qty),
                    qty_on_hand_base=Quantity(qty),
                    status="active",
                    created_at=received,
                )
                for index in range(count)
            ]
        )
        product.on_hand_base = Quantity(str(int(qty) * count))


@pytest.mark.slow
def test_snapshot_of_5000_batches_is_under_two_seconds(container: object, admin: object) -> None:
    app = _app(container)
    actor = admin
    assert isinstance(actor, Actor)
    product_id = add_product(app, actor, name="صنف ضخم", barcode="900001")
    _bulk_batches(app, product_id, count=SNAPSHOT_BATCHES)

    started = time.perf_counter()
    session_id = app.stocktake.create_session(actor)
    elapsed = time.perf_counter() - started

    detail = app.stocktake.get_session(actor, session_id)
    assert detail.session.line_count == SNAPSHOT_BATCHES
    print(f"\nsnapshot {SNAPSHOT_BATCHES} batches: {elapsed:.3f}s")
    assert elapsed <= SNAPSHOT_TARGET_SECONDS


@pytest.mark.slow
def test_posting_500_variances_is_under_three_seconds(container: object, admin: object) -> None:
    app = _app(container)
    actor = admin
    assert isinstance(actor, Actor)
    product_id = add_product(app, actor, name="صنف متوسط", barcode="900002")
    _bulk_batches(app, product_id, count=POST_VARIANCES)

    session_id = app.stocktake.create_session(actor)
    with app.db.read() as session:
        batch_ids = list(
            session.scalars(
                select(StocktakeLine.batch_id)
                .where(StocktakeLine.session_id == session_id)
                .order_by(StocktakeLine.batch_id)
            ).all()
        )
    for batch_id in batch_ids:
        app.stocktake.count(actor, session_id, batch_id=batch_id, quantity=Quantity("8"))
    app.stocktake.start_review(actor, session_id)
    # Assign reasons in one transaction: this is setup, not part of the timed post.
    with app.db.transaction() as session:
        session.execute(
            update(StocktakeLine)
            .where(StocktakeLine.session_id == session_id)
            .values(reason_code=REASON_COUNT_ERROR)
        )

    started = time.perf_counter()
    result = app.stocktake.post(actor, session_id)
    elapsed = time.perf_counter() - started

    assert result.movements == POST_VARIANCES
    assert result.loss_lines == POST_VARIANCES
    print(f"\npost {POST_VARIANCES} variances: {elapsed:.3f}s")
    assert elapsed <= POST_TARGET_SECONDS
