"""Phase 8: service-layer authorization matrix for the read/diagnostic gaps.

The UI only hides controls; the service layer must reject callers that do not
hold the explicit permission.  These tests build actors with *no* permissions
and prove that every newly guarded read/diagnostic entry point refuses them,
without writing an audit row or changing business data.
"""

from __future__ import annotations

import pytest
from sqlalchemy import func, select
from tests.support import add_product, cashier, open_shift, stock_in

from pharmadesk.application.permissions import (
    Actor,
    PasswordChangeRequiredError,
    PermissionDeniedError,
)
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.infrastructure.persistence.models import AuditLog


def _app(container: object) -> AppContainer:
    assert isinstance(container, AppContainer)
    return container


def _actor(admin: object) -> Actor:
    assert isinstance(admin, Actor)
    return admin


def _audit_count(app: AppContainer) -> int:
    with app.db.read() as session:
        return int(session.scalar(select(func.count()).select_from(AuditLog)) or 0)


def _no_permissions(admin: Actor) -> Actor:
    return Actor(
        user_id=admin.user_id,
        username=admin.username,
        full_name=admin.full_name,
        role_code=admin.role_code,
        permissions=frozenset(),
    )


def test_cash_reads_require_an_actor_with_cash_read(container: object, admin: object) -> None:
    app = _app(container)
    owner = _actor(admin)
    product_id = add_product(app, owner)
    stock_in(app, owner, product_id, qty="10")
    shift_id = open_shift(app, owner)

    anonymous = _no_permissions(owner)
    before = _audit_count(app)
    with pytest.raises(PermissionDeniedError):
        app.cash.current_shift(actor=anonymous)
    with pytest.raises(PermissionDeniedError):
        app.cash.list_shifts(actor=anonymous)
    with pytest.raises(PermissionDeniedError):
        app.cash.shift_summary(shift_id, actor=anonymous)
    with pytest.raises(PermissionDeniedError):
        app.sales.expected_cash_for_shift(shift_id, actor=anonymous)
    assert _audit_count(app) == before

    # The real cashier role holds cash.read, so the till window keeps working.
    till = cashier(app, owner)
    assert app.cash.current_shift(actor=till) is not None
    assert app.cash.list_shifts(actor=till)
    assert app.cash.shift_summary(shift_id, actor=till).shift_id == shift_id
    assert app.sales.expected_cash_for_shift(
        shift_id, actor=till
    ) == app.sales.expected_cash_for_shift(shift_id, actor=owner)


def test_customer_reads_reject_actors_without_customers_read(
    container: object, admin: object
) -> None:
    app = _app(container)
    owner = _actor(admin)
    till = cashier(app, owner)
    anonymous = _no_permissions(owner)

    before = _audit_count(app)
    with pytest.raises(PermissionDeniedError):
        app.customers.aging(actor=anonymous)
    with pytest.raises(PermissionDeniedError):
        app.customers.balance_equals_ledger(1, actor=anonymous)
    with pytest.raises(PermissionDeniedError):
        app.purchasing.supplier_balance_equals_ledger(1, actor=anonymous)
    assert _audit_count(app) == before

    assert isinstance(app.customers.aging(actor=owner), list)
    assert isinstance(app.customers.aging(actor=till), list)


def test_import_and_role_administration_are_denied_by_default(
    container: object, admin: object
) -> None:
    app = _app(container)
    owner = _actor(admin)
    till = cashier(app, owner)
    anonymous = _no_permissions(owner)

    before = _audit_count(app)
    with pytest.raises(PermissionDeniedError):
        app.importer.list_jobs(actor=anonymous)
    with pytest.raises(PermissionDeniedError):
        app.importer.preview(1, actor=anonymous)
    with pytest.raises(PermissionDeniedError):
        app.auth.list_permissions_for_role("ADMIN", actor=anonymous)
    assert _audit_count(app) == before

    # A cashier cannot open the import centre nor the role matrix.
    with pytest.raises(PermissionDeniedError):
        app.importer.list_jobs(actor=till)
    with pytest.raises(PermissionDeniedError):
        app.importer.preview(1, actor=till)
    with pytest.raises(PermissionDeniedError):
        app.auth.list_permissions_for_role("ADMIN", actor=till)

    # The administrator can.
    assert app.importer.list_jobs(actor=owner) == []
    assert "sales.create" in app.auth.list_permissions_for_role("ADMIN", actor=owner)


def test_inventory_and_report_diagnostics_require_permissions(
    container: object, admin: object
) -> None:
    app = _app(container)
    owner = _actor(admin)
    anonymous = _no_permissions(owner)

    before = _audit_count(app)
    with pytest.raises(PermissionDeniedError):
        app.inventory.integrity_check(actor=anonymous)
    with pytest.raises(PermissionDeniedError):
        app.reports.total_quantity(actor=anonymous)
    assert _audit_count(app) == before

    assert app.inventory.integrity_check(actor=owner)[0] is True
    product_id = add_product(app, owner)
    stock_in(app, owner, product_id, qty="10")
    assert (
        app.reports.total_quantity(actor=owner)
        == app.catalog.get_product(product_id, actor=owner).on_hand
    )


def test_temporary_password_actor_is_refused_even_with_permissions(
    container: object, admin: object
) -> None:
    app = _app(container)
    owner = _actor(admin)
    pending = Actor(
        user_id=owner.user_id,
        username=owner.username,
        full_name=owner.full_name,
        role_code=owner.role_code,
        permissions=owner.permissions,
        must_change_password=True,
    )
    with pytest.raises(PasswordChangeRequiredError):
        app.cash.current_shift(actor=pending)
    with pytest.raises(PasswordChangeRequiredError):
        app.importer.list_jobs(actor=pending)
