"""CLK-01: clock rollback is detected, blocked and recovered only on the record."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import select
from tests.support import add_product, open_shift, stock_in

from pharmadesk.application.clock_guard import (
    STATE_BLOCKED,
    STATE_OK,
    STATE_SUSPECT,
)
from pharmadesk.application.errors import ClockIntegrityError, ValidationError
from pharmadesk.application.permissions import PERMISSION_LABELS, Actor
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.bootstrap.paths import WorkspacePaths
from pharmadesk.domain.clock import FixedClock
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.infrastructure.persistence.models import AuditLog

DAY = date(2026, 5, 20)
NOON = datetime(2026, 5, 20, 12, 0, tzinfo=UTC)
BARCODE = "990001"


def _app(container: object) -> AppContainer:
    assert isinstance(container, AppContainer)
    return container


def _workspace(workspace: object) -> WorkspacePaths:
    assert isinstance(workspace, WorkspacePaths)
    return workspace


def _seed(paths: WorkspacePaths, clock: FixedClock) -> None:
    app = AppContainer.create(paths, clock=clock)
    try:
        admin = app.create_initial_admin(
            full_name="مدير النظام", username="admin", password="StrongPass1"
        )
        product_id = add_product(app, admin, barcode=BARCODE, price="30.00", min_stock="1")
        stock_in(
            app,
            admin,
            product_id,
            qty="10",
            cost="18.00",
            batch_no="CLK-1",
            expiry_date="2035-06-30",
        )
        open_shift(app, admin)
    finally:
        app.close()


def _login(app: AppContainer) -> Actor:
    return app.login("admin", "StrongPass1")


def _attempt_sale(app: AppContainer, actor: Actor) -> None:
    cart = app.pos.new_cart()
    app.pos.scan(actor, cart, BARCODE, Quantity("1"))
    app.sales.post_sale(actor, cart, payment_type="cash", tendered=Money("100"))


def _actions(app: AppContainer) -> list[str]:
    with app.db.read() as session:
        return list(session.scalars(select(AuditLog.action)).all())


def test_restart_after_day_rollback_blocks_sales_and_is_audited(workspace: object) -> None:
    paths = _workspace(workspace)
    _seed(paths, FixedClock(DAY, NOON))

    app = AppContainer.create(paths, clock=FixedClock(DAY - timedelta(days=1), NOON))
    try:
        actor = _login(app)
        verdict = app.clock_status()
        assert verdict.state == STATE_BLOCKED
        assert verdict.label == "clock_blocked"
        with pytest.raises(ClockIntegrityError, match="clock_blocked"):
            _attempt_sale(app, actor)
        # An administrator has no override permission: the same guard rejects.
        assert "clock.override" not in PERMISSION_LABELS
        with pytest.raises(ClockIntegrityError):
            _attempt_sale(app, actor)
        assert "clock.anomaly_detected" in _actions(app)
    finally:
        app.close()


def test_suspect_allows_reads_backup_and_shift_close_but_not_sales(
    workspace: object,
) -> None:
    paths = _workspace(workspace)
    _seed(paths, FixedClock(DAY, NOON))

    app = AppContainer.create(paths, clock=FixedClock(DAY, NOON - timedelta(minutes=30)))
    try:
        actor = _login(app)
        assert app.clock_status().state == STATE_SUSPECT
        # Read-only reporting remains available and is not blocked.
        assert app.reports.stock_report(actor)
        # Backup is explicitly allowed while the clock is disputed.
        backup = app.backup.create_backup(actor, note="نسخة أثناء شك الساعة")
        assert backup
        with pytest.raises(ClockIntegrityError, match="clock_suspect"):
            _attempt_sale(app, actor)
        # Closing the existing shift is allowed so cash is not trapped.
        summary = app.cash.close_shift(actor, counted_cash=Money("500"))
        assert summary.business_date
        assert "clock.anomaly_detected" in _actions(app)
    finally:
        app.close()


def test_documented_correction_quarantines_the_disputed_window(
    workspace: object,
) -> None:
    paths = _workspace(workspace)
    forward_day = date(2026, 6, 10)
    real_day = date(2026, 6, 5)
    forward_noon = datetime(2026, 6, 10, 12, 0, tzinfo=UTC)

    app = AppContainer.create(paths, clock=FixedClock(forward_day, forward_noon))
    try:
        admin = app.create_initial_admin(
            full_name="مدير النظام", username="admin", password="StrongPass1"
        )
        product_id = add_product(app, admin, barcode=BARCODE, price="30.00", min_stock="1")
        stock_in(
            app,
            admin,
            product_id,
            qty="10",
            cost="18.00",
            batch_no="CLK-DISPUTED",
            expiry_date="2026-06-07",
        )
    finally:
        app.close()

    app = AppContainer.create(paths, clock=FixedClock(real_day, forward_noon))
    try:
        actor = _login(app)
        assert app.clock_status().state == STATE_BLOCKED

        verdict = app.correct_clock(
            reason="تصحيح ساعة الجهاز بعد التحقق من هاتف المالك",
            verified_source="ساعة هاتف المالك",
            backup_ref="pre-correction",
        )
        assert verdict.state == STATE_OK
        assert app.clock_status().state == STATE_OK

        batches = app.inventory.list_batches(product_id=product_id, actor=actor, include_empty=True)
        disputed = next(row for row in batches if row.batch_no == "CLK-DISPUTED")
        assert disputed.status == "quarantined"
        assert not disputed.sellable

        actions = _actions(app)
        assert "clock.correction_started" in actions
        assert "clock.disputed_batches_quarantined" in actions
        assert "clock.correction_applied" in actions
    finally:
        app.close()


def test_correction_requires_a_reason_and_verified_source(workspace: object) -> None:
    paths = _workspace(workspace)
    app = AppContainer.create(paths, clock=FixedClock(DAY, NOON))
    try:
        app.create_initial_admin(full_name="مدير النظام", username="admin", password="StrongPass1")
        _login(app)
        with pytest.raises(ValidationError, match="سبب تصحيح الساعة"):
            app.correct_clock(reason="قصير", verified_source="هاتف")
        with pytest.raises(ValidationError, match="مصدر التحقق"):
            app.correct_clock(reason="تصحيح ساعة الجهاز بعد التحقق الكامل", verified_source=" ")
    finally:
        app.close()
