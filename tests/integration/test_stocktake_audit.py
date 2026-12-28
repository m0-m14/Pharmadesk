"""Every stocktake step is written to the append-only audit trail."""

from __future__ import annotations

import json

from sqlalchemy import select
from tests.support import add_product, stock_in

from pharmadesk.application.permissions import Actor
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.domain.quantity import Quantity
from pharmadesk.domain.stocktake import REASON_COUNT_ERROR
from pharmadesk.infrastructure.persistence.models import AuditLog, Batch, StocktakeSession


def _app(container: object) -> AppContainer:
    assert isinstance(container, AppContainer)
    return container


def _seed(app: AppContainer, admin: Actor) -> int:
    product_id = add_product(app, admin)
    stock_in(app, admin, product_id, qty="100", batch_no="B-001")
    with app.db.read() as session:
        batch = session.scalar(select(Batch).where(Batch.product_id == product_id))
        assert batch is not None
        return batch.id


def _audit_rows(app: AppContainer) -> list[AuditLog]:
    with app.db.read() as session:
        return list(
            session.scalars(
                select(AuditLog).where(AuditLog.action.like("stocktake.%")).order_by(AuditLog.id)
            ).all()
        )


def _uid(app: AppContainer, session_id: int) -> str:
    with app.db.read() as session:
        row = session.get(StocktakeSession, session_id)
        assert row is not None
        return row.uid


def test_create_count_recount_reason_review_and_post_are_audited(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = admin
    assert isinstance(actor, Actor)
    batch_id = _seed(app, actor)

    session_id = app.stocktake.create_session(actor, notes="جرد افتتاحي")
    app.stocktake.count(actor, session_id, batch_id=batch_id, quantity=Quantity("95"))
    app.stocktake.count(actor, session_id, batch_id=batch_id, quantity=Quantity("93"))
    app.stocktake.start_review(actor, session_id)
    app.stocktake.set_line_reason(
        actor, session_id, batch_id=batch_id, reason_code=REASON_COUNT_ERROR
    )
    app.stocktake.post(actor, session_id)

    rows = _audit_rows(app)
    actions = [row.action for row in rows]
    assert actions == [
        "stocktake.create",
        "stocktake.count",
        "stocktake.recount",
        "stocktake.review",
        "stocktake.reason",
        "stocktake.post",
    ]
    uid = _uid(app, session_id)
    assert all(row.entity_uid == uid for row in rows)
    assert all(row.user_id == actor.user_id for row in rows)
    assert all(row.ts for row in rows)

    create_row = rows[0]
    assert create_row.entity_type == "stocktake"
    assert json.loads(create_row.after_json or "{}")["line_count"] == 1

    count_row = rows[1]
    before = json.loads(count_row.before_json or "{}")
    after = json.loads(count_row.after_json or "{}")
    assert before["counted_qty"] is None
    assert after["counted_qty"] == "95.000"
    assert after["attempt_no"] == 1

    recount_row = rows[2]
    assert json.loads(recount_row.before_json or "{}")["counted_qty"] == "95.000"
    assert json.loads(recount_row.after_json or "{}")["counted_qty"] == "93.000"
    assert recount_row.reason

    reason_row = rows[4]
    assert json.loads(reason_row.after_json or "{}")["reason_code"] == REASON_COUNT_ERROR

    post_row = rows[5]
    post_after = json.loads(post_row.after_json or "{}")
    assert post_after["status"] == "posted"
    assert post_after["movements"] == 1

    verified, message = app.audit.verify(actor)
    assert verified is True, message


def test_cancel_is_audited_with_reason(container: object, admin: object) -> None:
    app = _app(container)
    actor = admin
    assert isinstance(actor, Actor)
    _seed(app, actor)

    session_id = app.stocktake.create_session(actor)
    app.stocktake.cancel(actor, session_id, reason="انقطاع التيار أثناء الجرد")

    rows = _audit_rows(app)
    assert [row.action for row in rows] == ["stocktake.create", "stocktake.cancel"]
    cancel_row = rows[1]
    assert cancel_row.reason == "انقطاع التيار أثناء الجرد"
    before = json.loads(cancel_row.before_json or "{}")
    after = json.loads(cancel_row.after_json or "{}")
    assert before["status"] == "counting"
    assert after["status"] == "cancelled"
