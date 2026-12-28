"""Container wiring: first run, login, settings-driven scanner config."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from pharmadesk.application.errors import AuthenticationError
from pharmadesk.application.scanning import ScanConfig
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.bootstrap.paths import WorkspacePaths
from pharmadesk.infrastructure.persistence.migrations import MigrationError
from pharmadesk.infrastructure.persistence.models import Base
from pharmadesk.infrastructure.persistence.session import (
    CURRENT_SCHEMA_VERSION,
    Database,
)


def test_first_run_creates_admin_and_authenticates(container: AppContainer) -> None:
    assert container.is_first_run() is True
    actor = container.create_initial_admin(
        full_name="د. صيدلي", username="admin", password="StrongPass1"
    )
    assert actor.role_code == "ADMIN"
    assert container.is_first_run() is False
    assert container.require_actor() == actor

    container.logout()
    assert container.actor is None
    logged_in = container.login("admin", "StrongPass1")
    assert logged_in.username == "admin"
    assert logged_in.can("sales.create")


def test_wrong_password_is_rejected(container: AppContainer) -> None:
    container.create_initial_admin(full_name="د. صيدلي", username="admin", password="StrongPass1")
    try:
        container.login("admin", "wrong-password")
    except AuthenticationError as exc:
        assert "غير صحيحة" in str(exc)
    else:
        raise AssertionError("expected AuthenticationError")


def test_database_is_persistent_across_reopen(workspace: WorkspacePaths) -> None:
    first = AppContainer.create(workspace)
    try:
        first.create_initial_admin(full_name="د. صيدلي", username="admin", password="StrongPass1")
    finally:
        first.close()
    second = AppContainer.create(workspace)
    try:
        assert second.is_first_run() is False
        assert second.login("admin", "StrongPass1").username == "admin"
    finally:
        second.close()


def test_scanner_config_comes_from_settings(container: AppContainer, admin: object) -> None:
    from pharmadesk.application.permissions import Actor

    assert isinstance(admin, Actor)
    container.settings.update(
        admin,
        {
            "barcode.terminator": "tab",
            "barcode.prefix": "<",
            "barcode.suffix": ">",
            "barcode.min_length": 8,
            "barcode.duplicate_window_ms": 400,
        },
    )
    config = container.scanner_config()
    assert isinstance(config, ScanConfig)
    assert config.terminator == "tab"
    assert config.prefix == "<"
    assert config.suffix == ">"
    assert config.min_length == 8
    assert config.duplicate_window_ms == 400


def test_services_share_one_database(container: AppContainer) -> None:
    assert container.catalog._db is container.db
    assert container.sales._db is container.db
    assert container.backup._db is container.db
    assert container.importer._db is container.db


def _database_path(workspace: WorkspacePaths) -> Path:
    return workspace.data / "pharmadesk.db"


def test_interrupted_first_initialisation_is_completed(workspace: WorkspacePaths) -> None:
    """A crash between create_all and the seed transaction must not brick the app."""
    path = _database_path(workspace)
    interrupted = Database(path)
    try:
        Base.metadata.create_all(interrupted.engine)
        assert interrupted.schema_version() is None
        assert interrupted.is_interrupted_initialization() is True
    finally:
        interrupted.close()
    assert path.stat().st_size > 0

    repaired = AppContainer.create(workspace)
    try:
        assert repaired.db.schema_version() == CURRENT_SCHEMA_VERSION
        assert repaired.is_first_run() is True
        repaired.create_initial_admin(
            full_name="مدير النظام", username="admin", password="StrongPass1"
        )
    finally:
        repaired.close()

    reopened = AppContainer.create(workspace)
    try:
        assert reopened.db.schema_version() == CURRENT_SCHEMA_VERSION
        assert reopened.is_first_run() is False
        assert reopened.login("admin", "StrongPass1").username == "admin"
    finally:
        reopened.close()


def test_versionless_database_with_data_is_refused(workspace: WorkspacePaths) -> None:
    """Data without a schema version is ambiguous, so it is never re-seeded."""
    started = AppContainer.create(workspace)
    try:
        started.create_initial_admin(
            full_name="مدير النظام", username="admin", password="StrongPass1"
        )
    finally:
        started.close()

    path = _database_path(workspace)
    connection = sqlite3.connect(str(path))
    try:
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        connection.execute("DELETE FROM app_meta WHERE key = 'schema_version'")
        connection.commit()
    finally:
        connection.close()

    with pytest.raises(MigrationError, match="إصدار المخطط"):
        AppContainer.create(workspace)

    verify = sqlite3.connect(str(path))
    try:
        assert verify.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 1
        remaining = verify.execute(
            "SELECT COUNT(*) FROM app_meta WHERE key = 'schema_version'"
        ).fetchone()
        assert remaining is not None and remaining[0] == 0
    finally:
        verify.close()
