"""SEC-02…SEC-06: authentication audit, forced password change, restore identity,
tamper-evident audit trail and service-layer read permissions."""

from __future__ import annotations

import json

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DatabaseError
from tests.support import add_product, cashier

from pharmadesk.application.backup_service import RESTORE_PHRASE
from pharmadesk.application.errors import AuthenticationError, ValidationError
from pharmadesk.application.permissions import (
    ADMIN_AUDIT,
    ADMIN_BACKUP,
    ADMIN_RESTORE,
    CASH_READ,
    CATALOGUE_READ,
    CUSTOMERS_READ,
    INVENTORY_READ,
    PURCHASES_POST,
    REPORTS_COST,
    SALES_READ,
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


def _actions(app: AppContainer) -> list[str]:
    with app.db.read() as session:
        return list(session.scalars(select(AuditLog.action)).all())


def _latest_audit(app: AppContainer, action: str) -> AuditLog:
    with app.db.read() as session:
        row = session.scalar(
            select(AuditLog).where(AuditLog.action == action).order_by(AuditLog.id.desc())
        )
    assert row is not None
    return row


def _no_permissions(admin: Actor) -> Actor:
    return Actor(
        user_id=admin.user_id,
        username="nobody",
        full_name="مستخدم بلا صلاحيات",
        role_code="NONE",
        permissions=frozenset(),
    )


# --------------------------------------------------------------------- SEC-02
def test_login_success_and_failure_are_audited(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)

    app.auth.authenticate("admin", "StrongPass1")
    assert "auth.login_success" in _actions(app)
    success = _latest_audit(app, "auth.login_success")
    assert success.user_id == actor.user_id

    with pytest.raises(AuthenticationError):
        app.auth.authenticate("admin", "wrong-password")
    assert "auth.login_failed" in _actions(app)
    failed = _latest_audit(app, "auth.login_failed")
    assert failed.user_id is None
    assert failed.reason


def test_lockout_and_blocked_attempts_are_audited(container: object, admin: object) -> None:
    app = _app(container)
    assert isinstance(admin, Actor)

    for _ in range(4):
        with pytest.raises(AuthenticationError):
            app.auth.authenticate("admin", "wrong-password")
    with pytest.raises(AuthenticationError, match="قفل"):
        app.auth.authenticate("admin", "wrong-password")
    assert "auth.account_locked" in _actions(app)

    with pytest.raises(AuthenticationError, match="مقفل"):
        app.auth.authenticate("admin", "StrongPass1")
    assert "auth.login_blocked" in _actions(app)
    # A blocked attempt does not silently unlock or count as a password failure.
    blocked = _latest_audit(app, "auth.login_blocked")
    assert blocked.reason


# --------------------------------------------------------------------- SEC-03
def test_temporary_password_blocks_every_protected_use_case(
    container: object, admin: object
) -> None:
    app = _app(container)
    owner = _actor(admin)

    app.auth.create_user(
        owner,
        username="newcashier",
        full_name="كاشير جديد",
        password="StrongPass1",
        role_code="CASHIER",
    )
    pending = app.auth.authenticate("newcashier", "StrongPass1")
    assert pending.must_change_password is True

    with pytest.raises(PasswordChangeRequiredError):
        app.catalog.search_products(actor=pending)
    with pytest.raises(PasswordChangeRequiredError):
        app.sales.list_sales(actor=pending)
    with pytest.raises(PasswordChangeRequiredError):
        app.reports.dashboard(pending)
    with pytest.raises(PasswordChangeRequiredError):
        app.backup.list_backups(pending)

    updated = app.auth.change_own_password(pending, "StrongPass1", "StrongPass2")
    assert updated.must_change_password is False
    assert app.catalog.search_products(actor=updated) == []
    assert "user.change_password" in _actions(app)


def test_wrong_current_password_is_rejected(container: object, admin: object) -> None:
    app = _app(container)
    owner = _actor(admin)
    app.auth.create_user(
        owner,
        username="newcashier2",
        full_name="كاشير جديد",
        password="StrongPass1",
        role_code="CASHIER",
    )
    pending = app.auth.authenticate("newcashier2", "StrongPass1")
    with pytest.raises(ValidationError):
        app.auth.change_own_password(pending, "not-the-password", "StrongPass2")
    assert pending.must_change_password is True


# --------------------------------------------------------------------- SEC-04
def test_restore_only_permission_is_enough_and_identity_is_audited(
    container: object, admin: object
) -> None:
    app = _app(container)
    owner = _actor(admin)
    backup = app.backup.create_backup(owner, note="SEC-04")
    restore_only = Actor(
        user_id=owner.user_id,
        username=owner.username,
        full_name=owner.full_name,
        role_code=owner.role_code,
        permissions=frozenset({ADMIN_RESTORE}),
    )

    with pytest.raises(PermissionDeniedError):
        app.backup.create_backup(restore_only)

    assert app.backup.list_backups(restore_only)
    message = app.backup.restore_backup(restore_only, backup.path, confirmation=RESTORE_PHRASE)
    assert "تمت استعادة" in message

    entry = _latest_audit(app, "backup.restore")
    payload = json.loads(entry.after_json or "{}")
    assert payload["performed_by"] == owner.username
    assert payload["performed_by_user_id"] == owner.user_id
    assert payload["performed_by_role"] == owner.role_code
    assert payload["pre_restore_backup"]
    assert entry.user_id == owner.user_id


def test_backup_only_permission_cannot_restore(container: object, admin: object) -> None:
    app = _app(container)
    owner = _actor(admin)
    backup = app.backup.create_backup(owner)
    backup_only = Actor(
        user_id=owner.user_id,
        username=owner.username,
        full_name=owner.full_name,
        role_code=owner.role_code,
        permissions=frozenset({ADMIN_BACKUP}),
    )
    with pytest.raises(PermissionDeniedError):
        app.backup.restore_backup(backup_only, backup.path, confirmation=RESTORE_PHRASE)


# --------------------------------------------------------------------- SEC-05
def test_audit_log_rejects_update_and_delete(container: object, admin: object) -> None:
    app = _app(container)
    owner = _actor(admin)
    add_product(app, owner, barcode="930001")
    entry = _latest_audit(app, "product.create")

    for statement in (
        text("UPDATE audit_log SET reason = 'tampered' WHERE id = :id"),
        text("DELETE FROM audit_log WHERE id = :id"),
    ):
        with (
            pytest.raises(DatabaseError, match="append-only"),
            app.db.transaction() as session,
        ):
            session.execute(statement, {"id": entry.id})

    valid, message = app.audit.verify(owner)
    assert valid is True, message


def test_broken_chain_is_reported_at_startup_and_in_audit_screen(
    container: object, admin: object
) -> None:
    app = _app(container)
    owner = _actor(admin)
    add_product(app, owner, barcode="930002")
    entry = _latest_audit(app, "product.create")

    # Simulate direct file access: the trigger has to be dropped first because the
    # in-application path is blocked. The hash chain is what still detects it.
    with app.db.transaction() as session:
        session.execute(text("DROP TRIGGER audit_log_no_update"))
        session.execute(
            text("UPDATE audit_log SET reason = 'tampered' WHERE id = :id"), {"id": entry.id}
        )

    valid, message = app.audit.verify(owner)
    assert valid is False
    assert str(entry.id) in message
    with pytest.raises(PermissionDeniedError):
        app.audit.entries(cashier(app, owner))

    reopened = AppContainer.create(app.paths)
    try:
        assert reopened.audit_chain_ok is False
        assert reopened.audit_chain_message
        assert any(
            row.id == entry.id and row.reason == "tampered" for row in reopened.audit.entries(owner)
        )
    finally:
        reopened.close()


def test_backup_and_restore_keep_the_audit_chain_valid(container: object, admin: object) -> None:
    app = _app(container)
    owner = _actor(admin)
    add_product(app, owner, barcode="930003")
    backup = app.backup.create_backup(owner)
    message = app.backup.restore_backup(owner, backup.path, confirmation=RESTORE_PHRASE)
    assert "تمت استعادة" in message
    valid, detail = app.audit.verify(owner)
    assert valid is True, detail


# --------------------------------------------------------------------- SEC-06
def test_read_use_cases_deny_an_actor_without_permission(container: object, admin: object) -> None:
    app = _app(container)
    owner = _actor(admin)
    product_id = add_product(app, owner, barcode="940001")
    nobody = _no_permissions(owner)

    calls = (
        lambda: app.catalog.search_products(actor=nobody),
        lambda: app.catalog.get_product(product_id, actor=nobody),
        lambda: app.inventory.list_batches(actor=nobody),
        lambda: app.inventory.movements(actor=nobody),
        lambda: app.sales.list_sales(actor=nobody),
        lambda: app.sales.get_sale(1, actor=nobody),
        lambda: app.customers.list_customers(actor=nobody),
        lambda: app.customers.statement(1, actor=nobody),
        lambda: app.cash.list_movements(actor=nobody),
        lambda: app.cash.list_expenses(actor=nobody),
        lambda: app.reports.dashboard(nobody),
        lambda: app.settings.all(nobody),
        lambda: app.settings.get(nobody, "pharmacy.name"),
        lambda: app.backup.list_backups(nobody),
        lambda: app.backup.verify_backup("missing.pdbk.zip", actor=nobody),
        lambda: app.purchasing.list_invoices(actor=nobody),
        lambda: app.purchasing.get_invoice(1, actor=nobody),
    )
    for call in calls:
        with pytest.raises(PermissionDeniedError):
            call()


def test_read_permissions_are_granted_to_the_expected_roles(
    container: object, admin: object
) -> None:
    app = _app(container)
    owner = _actor(admin)
    product_id = add_product(app, owner, barcode="940002")
    reader = cashier(app, owner)

    assert reader.can(CATALOGUE_READ)
    assert reader.can(SALES_READ)
    assert reader.can(CUSTOMERS_READ)
    assert reader.can(INVENTORY_READ)
    assert reader.can(CASH_READ)
    assert reader.can(REPORTS_COST) is False

    assert app.catalog.search_products(actor=reader)
    assert app.catalog.get_product(product_id, actor=reader).cost_wac.amount == 0
    assert app.inventory.list_batches(actor=reader) == []
    assert app.inventory.movements(actor=reader) == []
    assert app.sales.list_sales(actor=reader) == []
    assert app.customers.list_customers(actor=reader) == []
    assert app.cash.list_movements(actor=reader) == []
    assert app.cash.list_expenses(actor=reader) == []
    assert app.reports.dashboard(reader).business_date
    assert app.settings.get(owner, "pharmacy.name", "x") is not None

    accountant = Actor(
        user_id=999,
        username="accountant",
        full_name="محاسب",
        role_code="ACCOUNTANT",
        permissions=frozenset({ADMIN_AUDIT}),
    )
    assert app.audit.entries(accountant) is not None


def test_purchase_reads_require_a_cost_bearing_permission(container: object, admin: object) -> None:
    app = _app(container)
    owner = _actor(admin)
    reader = cashier(app, owner)
    assert reader.can(PURCHASES_POST) is False
    with pytest.raises(PermissionDeniedError):
        app.purchasing.list_suppliers(actor=reader)
    assert reader.can(REPORTS_COST) is False
