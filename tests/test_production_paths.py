"""Phase 1C: production path isolation, first-run and persistence tests.

Every test uses a temporary production root.  Neither ``.devdata`` nor
``demo/.devdata`` is opened for reading or writing here.
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from pharmadesk.bootstrap.paths import (
    TEST_ROOT_MARKER_NAME,
    PathIsolationError,
    WorkspacePaths,
    default_production_root,
    is_frozen,
    project_root,
)
from pharmadesk.bootstrap.runtime import resolve_startup_paths
from pharmadesk.bootstrap.startup import initialize_application
from pharmadesk.bootstrap.windows_acl import acl_marker, apply_data_acl
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity

TEST_AREA = project_root() / ".tmp" / "pharmadesk-acl-tests"


@pytest.fixture(autouse=True)
def _stub_acl_when_installer_group_is_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    """Exercise production path logic without requiring the elevated installer.

    When the local ``PharmaDeskUsers`` group exists the real ACL is applied.
    The two ACL-only tests below still use the real helpers directly.
    """
    if sys.platform != "win32":
        return
    from pharmadesk.bootstrap import windows_acl

    try:
        windows_acl.resolve_local_group_sid()
    except windows_acl.AclError:
        monkeypatch.setattr(windows_acl, "apply_data_acl", lambda root, **_kwargs: None)


def _test_root() -> Path:
    root = TEST_AREA / f"acl-{uuid.uuid4().hex}" / "programdata" / "PharmaDesk"
    root.mkdir(parents=True, exist_ok=True)
    (root / TEST_ROOT_MARKER_NAME).write_text("test\n", encoding="utf-8")
    return root


def _production(tmp_path: Path) -> WorkspacePaths:
    paths = WorkspacePaths.production_test(_test_root())
    paths.ensure_directories()
    return paths


def _seed_product(container: object) -> str:
    from pharmadesk.application.dto import ProductInput, PurchaseLineInput, UnitInput
    from pharmadesk.domain.barcode import ean13_check_digit
    from pharmadesk.domain.money import Money
    from pharmadesk.domain.quantity import Quantity
    from pharmadesk.infrastructure.persistence.session import local_today_iso

    body = "622100000001"
    barcode = body + ean13_check_digit(body)
    unit = UnitInput(
        name_ar="علبة",
        factor_to_base=Quantity("1"),
        retail_price=Money("25"),
        barcode=barcode,
        is_default_sale=True,
        is_default_purchase=True,
    )
    category_id = container.catalog.create_category(container.actor, "مسكنات")
    product_id = container.catalog.create_product(
        container.actor,
        ProductInput(
            name_ar="باراسيتامول 500 مجم",
            scientific_name="Paracetamol",
            form="أقراص",
            strength="500 مجم",
            base_unit_name="علبة",
            min_stock=Quantity("5"),
            retail_price=Money("25"),
            units=(unit,),
            category_id=category_id,
        ),
    )
    supplier_id = container.purchasing.create_supplier(
        container.actor, name="مورد تجريبي", phone="", address="", notes=""
    )
    detail = container.catalog.get_product(product_id, actor=container.actor)
    purchase_unit = next(item for item in detail.units if item.is_default_purchase)
    container.purchasing.create_purchase(
        container.actor,
        supplier_id=supplier_id,
        invoice_date=local_today_iso(container.clock),
        items=[
            PurchaseLineInput(
                product_id=product_id,
                unit_id=purchase_unit.id,
                qty_units=Quantity("20"),
                unit_cost=Money("15"),
                batch_no="B-PROD-1",
                expiry_date="2035-01-01",
            )
        ],
        supplier_invoice_no="PROD-PO-1",
        notes="",
    )
    return barcode


# ---------------------------------------------------------------- path rules


def test_production_roots_are_inside_the_selected_root(tmp_path: Path) -> None:
    paths = _production(tmp_path)
    for candidate in (
        paths.data,
        paths.logs,
        paths.backups,
        paths.exports,
        paths.tmp,
        paths.cache,
    ):
        assert candidate.is_relative_to(paths.root)
    assert paths.environment == "production"
    assert paths.data.name == "data"


def test_production_resolves_from_programdata_variable() -> None:
    assert default_production_root() == Path(os.environ["PROGRAMDATA"]) / "PharmaDesk"
    paths = WorkspacePaths.production()
    assert paths.root.parent == Path(os.environ["PROGRAMDATA"]).resolve()
    assert paths.root.name == "PharmaDesk"


def test_production_rejects_development_and_demo_folders(tmp_path: Path) -> None:
    for root in (
        project_root() / ".devdata",
        project_root() / ".devdata" / "data",
        project_root() / "demo" / ".devdata" / "data" / "pharmadesk.db",
        tmp_path / ".devdata" / "nested",
    ):
        with pytest.raises(PathIsolationError):
            WorkspacePaths.production(root)


def test_production_rejects_network_paths(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import pharmadesk.bootstrap.paths as paths_module

    root = _test_root()
    monkeypatch.setattr(paths_module, "is_network_path", lambda path: True)
    with pytest.raises(PathIsolationError, match="network"):
        WorkspacePaths.production_test(root)


def test_frozen_build_never_resolves_development_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    assert is_frozen()
    with pytest.raises(PathIsolationError, match="النسخة المثبتة"):
        WorkspacePaths.development()
    assert resolve_startup_paths().environment == "production"


def test_frozen_build_refuses_data_inside_application_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    root = _test_root()
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setenv("PROGRAMDATA", str(root.parent))
    with pytest.raises(PathIsolationError, match="application folder"):
        WorkspacePaths.production()


def test_source_launcher_uses_development_paths() -> None:
    assert not is_frozen()
    assert resolve_startup_paths().environment == "development"


def test_production_ensure_directories_applies_acl_once(tmp_path: Path) -> None:
    paths = _production(tmp_path)
    marker = acl_marker(paths.root)
    assert marker.is_file()
    assert marker.read_text(encoding="utf-8") == "acl-v2\n"
    before = marker.stat().st_mtime_ns
    paths.ensure_directories()
    assert marker.stat().st_mtime_ns == before


# ------------------------------------------------------------ first run / db


def test_first_run_creates_database_only_in_production(tmp_path: Path) -> None:
    paths = _production(tmp_path)
    container = initialize_application(paths)
    try:
        assert container.db.path == paths.data / "pharmadesk.db"
        assert container.db.path.is_file()
        assert container.is_first_run()
    finally:
        container.close()


def test_first_run_admin_login_logout_and_reopen(tmp_path: Path) -> None:
    paths = _production(tmp_path)
    first = initialize_application(paths)
    try:
        assert first.is_first_run()
        first.create_initial_admin(
            full_name="مدير الصيدلية", username="prod_admin", password="StrongPass1"
        )
        actor = first.login("prod_admin", "StrongPass1")
        assert actor.username == "prod_admin"
        first.logout()
        assert first.actor is None
    finally:
        first.close()

    second = initialize_application(paths)
    try:
        assert not second.is_first_run()
        assert second.login("prod_admin", "StrongPass1").username == "prod_admin"
        second.logout()
    finally:
        second.close()


def test_missing_production_database_creates_a_new_one_at_the_same_path(
    tmp_path: Path,
) -> None:
    paths = _production(tmp_path)
    first = initialize_application(paths)
    first.close()
    expected = paths.data / "pharmadesk.db"
    expected.unlink()

    second = initialize_application(paths)
    try:
        assert second.db.path == expected
        assert expected.is_file()
    finally:
        second.close()


def test_cash_sale_persists_across_reopen(tmp_path: Path) -> None:
    paths = _production(tmp_path)
    first = initialize_application(paths)
    try:
        first.create_initial_admin(
            full_name="مدير الصيدلية", username="prod_admin", password="StrongPass1"
        )
        first.login("prod_admin", "StrongPass1")
        barcode = _seed_product(first)
        first.cash.open_shift(first.actor, opening_float=Money("100"))
        cart = first.pos.new_cart()
        first.pos.scan(first.actor, cart, barcode, Quantity("1"))
        sale = first.sales.post_sale(first.actor, cart, payment_type="cash", tendered=Money("50"))
        sale_id = sale.sale_id
    finally:
        first.close()

    second = initialize_application(paths)
    try:
        assert second.login("prod_admin", "StrongPass1")
        with second.db.read() as session:
            from sqlalchemy import func, select

            from pharmadesk.infrastructure.persistence.models import Sale

            assert session.scalar(select(func.count()).select_from(Sale)) == 1
        assert second.db.path == paths.data / "pharmadesk.db"
    finally:
        second.close()
    assert sale_id >= 1


def test_wal_is_created_and_writable_by_a_second_connection(tmp_path: Path) -> None:
    from pharmadesk.infrastructure.persistence.session import Database, set_setting

    paths = _production(tmp_path)
    container = initialize_application(paths)
    try:
        container.create_initial_admin(
            full_name="مدير الصيدلية", username="prod_admin", password="StrongPass1"
        )
        container.cash.open_shift(container.actor, opening_float=Money("100"))
        wal = paths.data / "pharmadesk.db-wal"
        assert wal.exists() and wal.stat().st_size > 0

        other = Database(container.db.path)
        try:
            with other.write_transaction() as session:
                set_setting(session, "prod.wal_probe", 1)
        finally:
            other.close()
        with container.db.read() as session:
            from pharmadesk.infrastructure.persistence.session import get_setting

            assert get_setting(session, "prod.wal_probe") == 1
        ok, detail = container.db.integrity_check()
        assert ok, detail
    finally:
        container.close()


def test_logging_writes_only_to_production_logs(tmp_path: Path) -> None:
    from pharmadesk.bootstrap.logging_setup import configure_logging

    paths = _production(tmp_path)
    name = f"p1c-{uuid.uuid4().hex}"
    logger = configure_logging(paths.logs, name=name)
    try:
        logger.info("production path probe")
        for handler in logger.handlers:
            handler.flush()
        target = paths.logs / "pharmadesk.log"
        assert target.is_file()
        assert "production path probe" in target.read_text(encoding="utf-8")
    finally:
        for handler in list(logger.handlers):
            handler.close()
            logger.removeHandler(handler)


# ------------------------------------------------------------------- Windows


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ACL test")
def test_windows_acl_grants_users_and_denies_everyone(tmp_path: Path) -> None:
    from pharmadesk.bootstrap.windows_acl import AclError, resolve_local_group_sid

    try:
        group_sid = resolve_local_group_sid()
    except AclError:
        pytest.skip("PharmaDeskUsers local group is created by the elevated installer (OD-05)")
    paths = _production(tmp_path)
    script = (
        "$a = Get-Acl -LiteralPath '"
        + str(paths.root).replace("'", "''")
        + "'; $a.Access | ForEach-Object { "
        "'{0}|{1}|{2}|{3}' -f "
        "$_.IdentityReference.Translate([System.Security.Principal.SecurityIdentifier]).Value, "
        "$_.FileSystemRights, $_.AccessControlType, $_.IsInherited }"
    )
    result = subprocess.run(
        ["powershell", "-NoProfile", "-Command", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    assert result.returncode == 0, result.stderr
    entries = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    assert any(group_sid in entry and "Modify" in entry for entry in entries), entries
    assert any("S-1-5-32-545" in entry and "Modify" in entry for entry in entries), entries
    assert any("S-1-5-18" in entry and "FullControl" in entry for entry in entries), entries
    assert any("S-1-5-32-544" in entry and "FullControl" in entry for entry in entries), entries
    assert not any("S-1-1-0" in entry for entry in entries), entries
    assert not any(entry.endswith("|True") for entry in entries), entries

    # A normal write (including a WAL-capable SQLite file) must succeed.
    probe = paths.data / "acl-probe.txt"
    probe.write_text("ok", encoding="utf-8")
    assert probe.read_text(encoding="utf-8") == "ok"
    connection = sqlite3.connect(paths.data / "acl-probe.db")
    try:
        connection.execute("create table t (x integer)")
        connection.commit()
    finally:
        connection.close()
    assert (paths.data / "acl-probe.db").is_file()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ACL test")
def test_apply_data_acl_reports_failure(tmp_path: Path) -> None:
    from pharmadesk.bootstrap.windows_acl import AclError

    missing = tmp_path / "does-not-exist"
    with pytest.raises(AclError):
        apply_data_acl(missing)
