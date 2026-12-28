"""Stocktake permissions are enforced in the service layer and cost is gated."""

from __future__ import annotations

import pytest
from sqlalchemy import select
from tests.support import add_product, stock_in, user_with_role

from pharmadesk.application.permissions import Actor, PermissionDeniedError
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.domain.stocktake import REASON_COUNT_ERROR
from pharmadesk.infrastructure.persistence.models import Batch


def _app(container: object) -> AppContainer:
    assert isinstance(container, AppContainer)
    return container


def _seed(app: AppContainer, admin: Actor) -> tuple[int, int]:
    product_id = add_product(app, admin)
    stock_in(app, admin, product_id, qty="100", batch_no="B-001")
    with app.db.read() as session:
        batch = session.scalar(select(Batch).where(Batch.product_id == product_id))
        assert batch is not None
        return product_id, batch.id


def test_cashier_cannot_create_or_count(container: object, admin: object) -> None:
    app = _app(container)
    owner = admin
    assert isinstance(owner, Actor)
    _product_id, batch_id = _seed(app, owner)
    operator = user_with_role(app, owner, username="cash1", role_code="CASHIER", full_name="كاشير")

    with pytest.raises(PermissionDeniedError):
        app.stocktake.create_session(operator)

    session_id = app.stocktake.create_session(owner)
    with pytest.raises(PermissionDeniedError):
        app.stocktake.count(operator, session_id, batch_id=batch_id, quantity=Quantity("99"))


def test_storekeeper_can_count_but_not_post_or_cancel(container: object, admin: object) -> None:
    app = _app(container)
    owner = admin
    assert isinstance(owner, Actor)
    _product_id, batch_id = _seed(app, owner)
    keeper = user_with_role(
        app, owner, username="keeper1", role_code="STOREKEEPER", full_name="أمين مخزن"
    )

    session_id = app.stocktake.create_session(keeper)
    app.stocktake.count(keeper, session_id, batch_id=batch_id, quantity=Quantity("98"))

    with pytest.raises(PermissionDeniedError):
        app.stocktake.start_review(keeper, session_id)
    with pytest.raises(PermissionDeniedError):
        app.stocktake.post(keeper, session_id)
    with pytest.raises(PermissionDeniedError):
        app.stocktake.cancel(keeper, session_id, reason="لا أملك الصلاحية")

    app.stocktake.start_review(owner, session_id)
    with pytest.raises(PermissionDeniedError):
        app.stocktake.set_line_reason(
            keeper, session_id, batch_id=batch_id, reason_code=REASON_COUNT_ERROR
        )


def test_pharmacist_can_post_and_cancel(container: object, admin: object) -> None:
    app = _app(container)
    owner = admin
    assert isinstance(owner, Actor)
    _product_id, batch_id = _seed(app, owner)
    pharmacist = user_with_role(
        app, owner, username="pharm1", role_code="PHARMACIST", full_name="صيدلي"
    )

    session_id = app.stocktake.create_session(pharmacist)
    app.stocktake.count(pharmacist, session_id, batch_id=batch_id, quantity=Quantity("97"))
    app.stocktake.start_review(pharmacist, session_id)
    app.stocktake.set_line_reason(
        pharmacist, session_id, batch_id=batch_id, reason_code=REASON_COUNT_ERROR
    )
    result = app.stocktake.post(pharmacist, session_id)
    assert result.movements == 1

    second = app.stocktake.create_session(pharmacist)
    app.stocktake.cancel(pharmacist, second, reason="جرد تجريبي")


def test_actor_without_read_permissions_is_refused(container: object, admin: object) -> None:
    app = _app(container)
    owner = admin
    assert isinstance(owner, Actor)
    _seed(app, owner)
    session_id = app.stocktake.create_session(owner)
    outsider = Actor(
        user_id=owner.user_id,
        username="outsider",
        full_name="بلا صلاحيات",
        role_code="NONE",
        permissions=frozenset(),
    )

    with pytest.raises(PermissionDeniedError):
        app.stocktake.list_sessions(outsider)
    with pytest.raises(PermissionDeniedError):
        app.stocktake.get_session(outsider, session_id)
    with pytest.raises(PermissionDeniedError):
        app.stocktake.conflicts(outsider, session_id)


def test_cost_fields_require_reports_cost(container: object, admin: object) -> None:
    app = _app(container)
    owner = admin
    assert isinstance(owner, Actor)
    _product_id, batch_id = _seed(app, owner)
    keeper = user_with_role(
        app, owner, username="keeper2", role_code="STOREKEEPER", full_name="أمين مخزن"
    )
    accountant = user_with_role(
        app, owner, username="acc1", role_code="ACCOUNTANT", full_name="محاسب"
    )

    session_id = app.stocktake.create_session(owner)
    app.stocktake.count(owner, session_id, batch_id=batch_id, quantity=Quantity("90"))
    app.stocktake.start_review(owner, session_id)
    app.stocktake.set_line_reason(
        owner, session_id, batch_id=batch_id, reason_code=REASON_COUNT_ERROR
    )
    app.stocktake.post(owner, session_id)

    # Storekeeper can read the session after posting but never sees cost/value.
    keeper_detail = app.stocktake.get_session(keeper, session_id)
    assert keeper_detail.cost_visible is False
    assert keeper_detail.lines[0].expected_qty == Quantity("100")
    assert keeper_detail.lines[0].unit_cost is None
    assert keeper_detail.lines[0].variance_value is None
    assert keeper_detail.session.gain_value is None
    assert keeper_detail.session.loss_value is None

    keeper_list = app.stocktake.list_sessions(keeper)
    assert keeper_list[0].gain_value is None
    assert keeper_list[0].loss_value is None

    # The accountant holds REPORTS_COST and may read the value without posting rights.
    account_detail = app.stocktake.get_session(accountant, session_id)
    assert account_detail.cost_visible is True
    assert account_detail.lines[0].unit_cost == Money("10.00")
    assert account_detail.lines[0].variance_value == Money("-100")
    assert account_detail.session.loss_value == Money("-100")

    with pytest.raises(PermissionDeniedError):
        app.stocktake.post(accountant, session_id)
