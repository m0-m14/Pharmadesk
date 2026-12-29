"""P1-C ACL hardening regression tests.

All roots are new, isolated folders under ``.tmp/pharmadesk-acl-tests``.
The damaged P1-C test database, ``.devdata``, Demo and Evidence are never used.
Most tests intercept ``icacls``; one Windows-only test applies the real ACL to
a brand-new empty root to verify inherited ACEs on created files.
"""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
from tests.support import add_product, open_shift, stock_in

from pharmadesk.application.permissions import Actor
from pharmadesk.bootstrap import windows_acl
from pharmadesk.bootstrap.paths import (
    ACL_MARKER_NAME,
    LEGACY_ACL_MARKER_NAME,
    TEST_ROOT_MARKER_NAME,
    PathIsolationError,
    WorkspacePaths,
    project_root,
)
from pharmadesk.bootstrap.startup import initialize_application
from pharmadesk.bootstrap.windows_acl import AclError, acl_command
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity

TEST_AREA = project_root() / ".tmp" / "pharmadesk-acl-tests"


def _new_root(*, marker: bool = True) -> Path:
    root = TEST_AREA / f"acl-{uuid.uuid4().hex}" / "programdata" / "PharmaDesk"
    root.mkdir(parents=True, exist_ok=True)
    if marker:
        (root / TEST_ROOT_MARKER_NAME).write_text("test\n", encoding="utf-8")
    return root


def _paths(root: Path) -> WorkspacePaths:
    return WorkspacePaths.production_test(root)


def _spy(monkeypatch: pytest.MonkeyPatch, calls: list[Path]) -> None:
    def fake_apply(root: Path, *, runner: object = None) -> None:
        calls.append(root)

    monkeypatch.setattr(windows_acl, "apply_data_acl", fake_apply)


def _seed_sale(app: object, actor: Actor) -> None:
    product_id = add_product(app, actor, barcode="700001", price="25.00")
    stock_in(app, actor, product_id, qty="10", batch_no="ACL-1")
    open_shift(app, actor, opening_float="200")
    cart = app.pos.new_cart()
    app.pos.scan(actor, cart, "700001", Quantity("1"))
    app.sales.post_sale(actor, cart, payment_type="cash", tendered=Money("50"))


# ------------------------------------------------------------ root protection


def test_programdata_parent_is_rejected_before_acl(monkeypatch: pytest.MonkeyPatch) -> None:
    parent = _new_root().parent
    monkeypatch.setenv("PROGRAMDATA", str(parent))
    calls: list[Path] = []
    _spy(monkeypatch, calls)

    with pytest.raises(PathIsolationError, match="PROGRAMDATA"):
        WorkspacePaths.production(parent)
    assert calls == []


def test_arbitrary_outside_root_is_rejected(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    outside = tmp_path / "outside" / "PharmaDesk"
    outside.mkdir(parents=True)
    (outside / TEST_ROOT_MARKER_NAME).write_text("test\n", encoding="utf-8")
    calls: list[Path] = []
    _spy(monkeypatch, calls)

    with pytest.raises(PathIsolationError):
        WorkspacePaths.production(outside)
    with pytest.raises(PathIsolationError):
        WorkspacePaths.production_test(outside)
    assert calls == []


def test_explicit_test_root_requires_marker(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Path] = []
    _spy(monkeypatch, calls)
    without_marker = _new_root(marker=False)
    with pytest.raises(PathIsolationError, match="marker"):
        WorkspacePaths.production_test(without_marker)

    with_marker = _new_root()
    paths = WorkspacePaths.production_test(with_marker)
    paths.ensure_directories()
    assert paths.root == with_marker.resolve()
    assert calls == [with_marker.resolve()]


def test_junction_root_is_rejected_before_acl(monkeypatch: pytest.MonkeyPatch) -> None:
    import pharmadesk.bootstrap.paths as paths_module

    calls: list[Path] = []
    _spy(monkeypatch, calls)
    monkeypatch.setattr(paths_module, "is_reparse_point", lambda path: True)
    with pytest.raises(PathIsolationError, match="Junction"):
        WorkspacePaths.production()
    with pytest.raises(PathIsolationError, match="Junction"):
        WorkspacePaths.production_test(_new_root())
    assert calls == []


def test_frozen_build_still_uses_default_production_root(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    paths = WorkspacePaths.production()
    assert paths.root == (Path(os.environ["PROGRAMDATA"]).resolve() / "PharmaDesk")
    assert paths.acl_authorized is True


# --------------------------------------------------------- non-recursive ACL


def test_acl_command_is_not_recursive_and_grants_users_and_group() -> None:
    root = _new_root()
    command = acl_command(root, group_sid="S-1-5-21-1000-2000-3000-4000")
    assert "/T" not in command
    assert "/inheritance:r" in command
    assert "/grant:r" in command
    assert any("(OI)(CI)" in part for part in command)
    assert any("S-1-5-21-1000-2000-3000-4000:(OI)(CI)M" in part for part in command)
    assert "*S-1-5-32-545:(OI)(CI)M" in command
    assert not any("S-1-1-0" in part for part in command)


def test_reinitialisation_does_not_reapply_acl(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Path] = []
    _spy(monkeypatch, calls)
    paths = _paths(_new_root())
    paths.ensure_directories()
    paths.ensure_directories()
    assert calls == [paths.root]


def test_existing_nonempty_root_without_marker_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[Path] = []
    _spy(monkeypatch, calls)
    root = _new_root()
    paths = WorkspacePaths.production_test(root)
    (root / "preexisting.txt").write_text("keep", encoding="utf-8")
    (root / TEST_ROOT_MARKER_NAME).unlink()

    with pytest.raises(PathIsolationError, match="بدون marker"):
        paths.ensure_directories()
    assert calls == []
    assert (root / "preexisting.txt").read_text(encoding="utf-8") == "keep"


def test_marker_does_not_trigger_acl_repair(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Path] = []
    _spy(monkeypatch, calls)
    root = _new_root()
    paths = _paths(root)
    paths.ensure_directories()
    db = paths.data / "pharmadesk.db"
    db.write_bytes(b"not a real database")
    before = db.read_bytes()

    paths.ensure_directories()
    assert calls == [paths.root]
    assert db.read_bytes() == before


def test_legacy_marker_is_upgraded_without_touching_existing_data(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[Path] = []
    _spy(monkeypatch, calls)
    root = _new_root()
    (root / LEGACY_ACL_MARKER_NAME).write_text("acl-v1\n", encoding="utf-8")
    data = root / "data"
    data.mkdir()
    db = data / "pharmadesk.db"
    db.write_bytes(b"existing pharmacy data")
    paths = _paths(root)

    paths.ensure_directories()

    assert calls == [paths.root]
    marker = root / ACL_MARKER_NAME
    assert marker.is_file()
    assert marker.read_text(encoding="utf-8") == "acl-v2\n"
    assert not (root / LEGACY_ACL_MARKER_NAME).exists()
    assert not (root / f"{ACL_MARKER_NAME}.tmp").exists()
    assert db.read_bytes() == b"existing pharmacy data"

    paths.ensure_directories()
    assert calls == [paths.root]


def test_legacy_upgrade_failure_keeps_legacy_marker_and_allows_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = _new_root()
    legacy = root / LEGACY_ACL_MARKER_NAME
    legacy.write_text("acl-v1\n", encoding="utf-8")
    data = root / "data"
    data.mkdir()
    db = data / "pharmadesk.db"
    db.write_bytes(b"existing pharmacy data")
    paths = _paths(root)
    attempted: list[Path] = []

    def fail(target: Path, *, runner: object = None) -> None:
        attempted.append(target)
        raise AclError("simulated icacls failure")

    monkeypatch.setattr(windows_acl, "apply_data_acl", fail)
    with pytest.raises(AclError, match="simulated"):
        paths.ensure_directories()

    assert attempted == [paths.root]
    assert not (root / ACL_MARKER_NAME).exists()
    assert not (root / f"{ACL_MARKER_NAME}.tmp").exists()
    assert legacy.read_text(encoding="utf-8") == "acl-v1\n"
    assert db.read_bytes() == b"existing pharmacy data"

    retried: list[Path] = []
    _spy(monkeypatch, retried)
    paths.ensure_directories()

    assert retried == [paths.root]
    assert (root / ACL_MARKER_NAME).is_file()
    assert not legacy.exists()
    assert db.read_bytes() == b"existing pharmacy data"


def test_current_marker_with_existing_data_never_reapplies_acl(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[Path] = []
    _spy(monkeypatch, calls)
    root = _new_root()
    (root / ACL_MARKER_NAME).write_text("acl-v2\n", encoding="utf-8")
    data = root / "data"
    data.mkdir()
    db = data / "pharmadesk.db"
    db.write_bytes(b"existing pharmacy data")
    paths = _paths(root)

    paths.ensure_directories()

    assert calls == []
    assert db.read_bytes() == b"existing pharmacy data"


# ------------------------------------------------- first run / second run


def test_first_run_creates_database_and_log(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Path] = []
    _spy(monkeypatch, calls)
    paths = _paths(_new_root())
    app = initialize_application(paths)
    try:
        actor = app.create_initial_admin(
            full_name="مدير الاختبار", username="acl_admin", password="StrongPass1"
        )
        assert isinstance(actor, Actor)
        assert app.db.path.is_file()
        assert (paths.logs / "pharmadesk.log").is_file()
    finally:
        app.close()
    assert calls == [paths.root]


def test_second_run_opens_existing_database_and_log(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Path] = []
    _spy(monkeypatch, calls)
    root = _new_root()
    paths = _paths(root)

    first = initialize_application(paths)
    try:
        actor = first.create_initial_admin(
            full_name="مدير الاختبار", username="acl_admin", password="StrongPass1"
        )
        _seed_sale(first, actor)
    finally:
        first.close()

    second = initialize_application(paths)
    try:
        assert second.login("acl_admin", "StrongPass1")
        with (paths.logs / "pharmadesk.log").open("a", encoding="utf-8"):
            pass
    finally:
        second.close()
    assert calls == [paths.root]


def test_integrity_and_sales_survive_second_run(monkeypatch: pytest.MonkeyPatch) -> None:
    from sqlalchemy import func, select

    from pharmadesk.infrastructure.persistence.models import Sale

    _spy(monkeypatch, [])
    paths = _paths(_new_root())
    first = initialize_application(paths)
    try:
        actor = first.create_initial_admin(
            full_name="مدير الاختبار", username="acl_admin", password="StrongPass1"
        )
        _seed_sale(first, actor)
    finally:
        first.close()

    second = initialize_application(paths)
    try:
        assert second.login("acl_admin", "StrongPass1")
        ok, detail = second.db.integrity_check()
        assert ok, detail
        with second.db.read() as session:
            assert session.scalar(select(func.count()).select_from(Sale)) == 1
    finally:
        second.close()


def test_acl_failure_aborts_startup(monkeypatch: pytest.MonkeyPatch) -> None:
    root = _new_root()

    def fail(root: Path, *, runner: object = None) -> None:
        raise AclError("simulated icacls failure")

    monkeypatch.setattr(windows_acl, "apply_data_acl", fail)
    paths = WorkspacePaths.production_test(root)
    with pytest.raises(AclError, match="simulated"):
        initialize_application(paths)
    assert not (paths.data / "pharmadesk.db").exists()


# ------------------------------------------------------------ Windows ACEs


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ACL test")
def test_new_files_carry_required_aces() -> None:
    try:
        group_sid = windows_acl.resolve_local_group_sid()
    except AclError:
        pytest.skip("PharmaDeskUsers local group is created by the elevated installer (OD-05)")
    paths = _paths(_new_root())
    app = initialize_application(paths)
    app.close()

    script = (
        "$a = Get-Acl -LiteralPath '"
        + str(paths.data / "pharmadesk.db").replace("'", "''")
        + "'; $a.Access | ForEach-Object { "
        "$_.IdentityReference.Translate([System.Security.Principal.SecurityIdentifier]).Value"
        " }"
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
    sids = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    assert "S-1-5-18" in sids
    assert "S-1-5-32-544" in sids
    assert "S-1-5-32-545" in sids
    assert group_sid in sids
    assert "S-1-1-0" not in sids
