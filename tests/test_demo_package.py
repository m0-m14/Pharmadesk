"""Demo package safety, reproducibility and evidence tests.

Every test works on temporary workspaces under ``tmp_path``.  The permanent
``demo/.devdata`` and the project ``.devdata`` are never opened for reading or
writing, except to copy the demo scripts themselves.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
DEMO = ROOT / "demo"
PROJECT_DEV_DB = ROOT / ".devdata" / "data" / "pharmadesk.db"
SCRIPTS = (
    "prepare_demo.py",
    "run_scenarios.py",
    "build_evidence.py",
    "reset_demo.py",
    "run_demo.py",
)


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"demo_{name}", DEMO / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


reset_demo = _load("reset_demo")
run_demo_module = _load("run_demo")


def _env() -> dict[str, str]:
    env = os.environ.copy()
    parts = [str(ROOT / "src"), str(ROOT)]
    if env.get("PYTHONPATH"):
        parts.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.pathsep.join(parts)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["QT_QPA_PLATFORM"] = "offscreen"
    return env


def _run(script: Path, *args: str, timeout: int = 300) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(script), *args],
        cwd=str(ROOT),
        env=_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


def _copy_demo(project: Path) -> Path:
    """Copy only the demo scripts into an isolated fake project."""
    demo = project / "demo"
    demo.mkdir()
    for name in SCRIPTS:
        shutil.copy2(DEMO / name, demo / name)
    (demo / "evidence").mkdir()
    development = project / ".devdata" / "data"
    development.mkdir(parents=True)
    (development / "pharmadesk.db").write_bytes(b"development placeholder - must not change")
    return demo


def _prepare(demo: Path) -> Path:
    result = _run(demo / "prepare_demo.py", "--workspace", str(demo))
    assert result.returncode == 0, result.stdout + result.stderr
    return demo / ".devdata" / "data" / "pharmadesk.db"


def _query(db: Path, sql: str, params: tuple[object, ...] = ()) -> list[tuple]:
    connection = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
    try:
        return connection.execute(sql, params).fetchall()
    finally:
        connection.close()


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    digest.update(path.read_bytes())
    return digest.hexdigest().upper()


# --------------------------------------------------------------------- safety


def test_reset_rejects_target_outside_demo(tmp_path: Path) -> None:
    project = tmp_path / "project"
    demo = project / "demo"
    demo.mkdir(parents=True)
    with pytest.raises(reset_demo.UnsafeResetError):
        reset_demo.validate_reset(demo, project, tmp_path / "outside" / ".devdata")


def test_reset_rejects_project_root_as_demo(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    with pytest.raises(reset_demo.UnsafeResetError):
        reset_demo.validate_reset(project, project, project / ".devdata")


def test_reset_rejects_development_workspace(tmp_path: Path) -> None:
    project = tmp_path / "project"
    demo = project / "demo"
    demo.mkdir(parents=True)
    with pytest.raises(reset_demo.UnsafeResetError):
        reset_demo.validate_reset(demo, project, project / ".devdata")


def test_reset_accepts_only_demo_devdata(tmp_path: Path) -> None:
    project = tmp_path / "project"
    demo = project / "demo"
    demo.mkdir(parents=True)
    canonical_demo, canonical_target = reset_demo.validate_reset(demo, project, demo / ".devdata")
    assert canonical_demo == demo.resolve()
    assert canonical_target == (demo / ".devdata").resolve()


def test_reset_rejects_a_junction(tmp_path: Path) -> None:
    project = tmp_path / "project"
    demo = project / "demo"
    demo.mkdir(parents=True)
    real = tmp_path / "elsewhere"
    real.mkdir()
    link = demo / ".devdata"
    created = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(real)],
        capture_output=True,
        text=True,
    )
    if created.returncode != 0:
        pytest.skip(f"junction creation is not available: {created.stderr or created.stdout}")
    with pytest.raises(reset_demo.UnsafeResetError):
        reset_demo.validate_reset(demo, project, link)


def test_run_demo_rejects_unsafe_database_paths(tmp_path: Path) -> None:
    demo = tmp_path / "demo"
    demo.mkdir()
    development = tmp_path / "dev" / "pharmadesk.db"
    with pytest.raises(run_demo_module.PathSafetyError):
        run_demo_module.check_database_path(demo, tmp_path / "elsewhere.db", development)
    with pytest.raises(run_demo_module.PathSafetyError):
        run_demo_module.check_database_path(demo, development, development)
    assert (
        run_demo_module.check_database_path(demo, demo / "db.sqlite", development)
        == (demo / "db.sqlite").resolve()
    )


# -------------------------------------------------------------------- prepare


def test_prepare_refuses_to_overwrite(tmp_path: Path) -> None:
    demo = _copy_demo(tmp_path)
    database = demo / ".devdata" / "data" / "pharmadesk.db"
    database.parent.mkdir(parents=True)
    database.write_bytes(b"do not overwrite me")

    result = _run(demo / "prepare_demo.py", "--workspace", str(demo))

    assert result.returncode == 2
    assert "refusing to overwrite" in result.stderr
    assert database.read_bytes() == b"do not overwrite me"


def test_prepare_refuses_development_data_workspace(tmp_path: Path) -> None:
    demo = _copy_demo(tmp_path)
    workspace = tmp_path / ".devdata" / "nested"
    workspace.mkdir(parents=True)

    result = _run(demo / "prepare_demo.py", "--workspace", str(workspace))

    assert result.returncode == 2
    assert "development data" in result.stderr
    assert not (workspace / "data" / "pharmadesk.db").exists()


def test_prepare_seeds_today_shift_and_clean_demo(tmp_path: Path) -> None:
    demo = _copy_demo(tmp_path)
    database = _prepare(demo)

    shifts = _query(database, "select business_date from shifts where status='open'")
    assert shifts == [(date.today().isoformat(),)]
    assert _query(database, "select count(*) from sales") == [(0,)]
    assert _query(database, "pragma integrity_check") == [("ok",)]
    assert _query(database, "pragma foreign_key_check") == []
    settings = dict(
        _query(database, "select key, value_json from settings where key like 'pharmacy.%'")
    )
    assert "تجريبي" in settings["pharmacy.name"]
    assert json.loads(settings["pharmacy.license_no"]).startswith("DEMO-")
    assert json.loads(settings["pharmacy.tax_id"]).startswith("DEMO-")
    assert json.loads(settings["pharmacy.phone"]).strip()


def test_prepare_seed_has_no_real_or_development_data(tmp_path: Path) -> None:
    demo = _copy_demo(tmp_path)
    database = _prepare(demo)
    today = date.today().isoformat()

    assert _query(database, "select count(*) from categories")[0][0] >= 7
    assert _query(database, "select count(*) from manufacturers")[0][0] >= 5
    products = _query(database, "select name_ar, scientific_name from products")
    assert 12 <= len(products) <= 24

    suspicious = ("test", "debug", "tmp", "lorem", "dummy", "xxx", "asd")
    for name, scientific in products:
        haystack = f"{name} {scientific}".lower()
        assert not any(word in haystack for word in suspicious), haystack

    from pharmadesk.domain.barcode import ean13_check_digit

    for (barcode,) in _query(database, "select barcode from barcodes"):
        assert len(barcode) == 13 and barcode.isdigit()
        assert ean13_check_digit(barcode[:12]) == barcode[12]

    expiries = [row[0] for row in _query(database, "select expiry_date from batches")]
    assert expiries and all(expiry > today for expiry in expiries)
    assert _query(database, "select count(*) from customers")[0][0] == 4


def test_first_sale_updates_today_report(tmp_path: Path) -> None:
    demo = _copy_demo(tmp_path)
    _prepare(demo)

    from sqlalchemy import select

    from pharmadesk.bootstrap.paths import WorkspacePaths
    from pharmadesk.bootstrap.startup import initialize_application
    from pharmadesk.domain.money import Money
    from pharmadesk.domain.quantity import Quantity
    from pharmadesk.infrastructure.persistence.models import Barcode

    container = initialize_application(WorkspacePaths.development(demo))
    try:
        actor = container.login("demo_admin", "Demo#Admin2026")
        with container.db.read() as session:
            barcode = session.scalar(select(Barcode.barcode).where(Barcode.product_id == 1))
        assert barcode is not None

        today = container.clock.today().isoformat()
        before = container.reports.financial_summary(actor, date_from=today, date_to=today)
        assert before.gross_sales == Money.zero()

        cart = container.pos.new_cart()
        container.pos.scan(actor, cart, str(barcode), Quantity("1"))
        container.sales.post_sale(actor, cart, payment_type="cash", tendered=Money("50"))

        after = container.reports.financial_summary(actor, date_from=today, date_to=today)
        assert after.gross_sales == Money("25")
    finally:
        container.close()


# ------------------------------------------------------- reset end-to-end


def test_reset_requires_force_and_changes_nothing_without_it(tmp_path: Path) -> None:
    demo = _copy_demo(tmp_path)
    database = _prepare(demo)
    before = _sha256(database)

    result = _run(demo / "reset_demo.py")

    assert result.returncode == 2
    assert "already exists" in result.stderr
    assert _sha256(database) == before


def test_reset_restores_previous_workspace_when_prepare_fails(tmp_path: Path) -> None:
    demo = _copy_demo(tmp_path)
    database = _prepare(demo)
    before = _sha256(database)
    (demo / "prepare_demo.py").write_text("raise SystemExit(9)\n", encoding="utf-8")

    result = _run(demo / "reset_demo.py", "--force")

    assert result.returncode != 0
    assert "restored" in result.stdout
    assert _sha256(database) == before
    assert not list(demo.glob(".devdata.reset-*"))


def test_reset_replaces_stale_shift_with_today(tmp_path: Path) -> None:
    demo = _copy_demo(tmp_path)
    database = _prepare(demo)
    old = (date.today() - timedelta(days=12)).isoformat()
    connection = sqlite3.connect(database)
    try:
        connection.execute("update shifts set business_date=? where status='open'", (old,))
        connection.commit()
    finally:
        connection.close()

    result = _run(demo / "reset_demo.py", "--force")

    assert result.returncode == 0, result.stdout + result.stderr
    assert _query(database, "select business_date from shifts where status='open'") == [
        (date.today().isoformat(),)
    ]
    assert _query(database, "select count(*) from sales") == [(0,)]


# --------------------------------------------- scenarios + evidence (slow)


@pytest.mark.slow
def test_scenarios_run_on_an_old_shift_and_evidence_matches(tmp_path: Path) -> None:
    demo = _copy_demo(tmp_path)
    database = _prepare(demo)
    old = (date.today() - timedelta(days=10)).isoformat()
    connection = sqlite3.connect(database)
    try:
        connection.execute("update shifts set business_date=? where status='open'", (old,))
        connection.commit()
    finally:
        connection.close()

    result = _run(demo / "run_scenarios.py", "--workspace", str(demo))
    assert result.returncode == 0, result.stdout + result.stderr

    scenario = json.loads((demo / "evidence" / "scenario_results.json").read_text("utf-8"))
    assert scenario["state"] == "after_scenarios"
    today = date.today().isoformat()
    assert scenario["scenario_business_date"] == today
    assert scenario["today_local"] == today
    assert scenario["usable_for_new_sale"] is True
    assert [row["step"] for row in scenario["scenarios"]] == list(range(1, 13))
    assert all(row["status"] == "PASS" for row in scenario["scenarios"]), scenario["scenarios"]
    assert scenario["isolation"]["development_unchanged"] is True
    # The stale shift from ten days ago is closed and replaced by a fresh shift
    # dated today before any scenario runs, so revenue belongs to today and the
    # shift-day and today totals agree.
    assert scenario["reports"]["shift_day_gross_sales"] != "0.0000"
    assert scenario["reports"]["today_gross_sales"] == scenario["reports"]["shift_day_gross_sales"]

    result = _run(
        demo / "build_evidence.py",
        "--workspace",
        str(demo),
        "--state",
        "after_scenarios",
    )
    assert result.returncode == 0, result.stdout + result.stderr

    final = json.loads((demo / "evidence" / "final_state.json").read_text("utf-8"))
    assert final["state"] == "after_scenarios"
    assert final["demo"]["sha256"] == _sha256(database)
    assert final["demo"]["integrity_ok"] is True
    assert final["demo"]["foreign_key_violations"] == 0
    assert final["scenario_evidence"]["matches_current_database"] is True
    assert final["shifts"]["open_business_dates"] == [date.today().isoformat()]
    assert final["counts"]["sales"] == 2
    assert final["counts"]["open_shifts"] == 1

    development = tmp_path / ".devdata" / "data" / "pharmadesk.db"
    assert development.read_bytes() == b"development placeholder - must not change"


def test_evidence_refuses_after_scenarios_without_scenarios(tmp_path: Path) -> None:
    demo = _copy_demo(tmp_path)
    _prepare(demo)

    result = _run(
        demo / "build_evidence.py",
        "--workspace",
        str(demo),
        "--state",
        "after_scenarios",
    )

    assert result.returncode == 1
    final = json.loads((demo / "evidence" / "final_state.json").read_text("utf-8"))
    assert final["scenario_evidence"]["matches_current_database"] is not True


def test_evidence_rejects_tampered_scenario_hash(tmp_path: Path) -> None:
    demo = _copy_demo(tmp_path)
    _prepare(demo)
    scenario_path = demo / "evidence" / "scenario_results.json"
    scenario_path.write_text(
        json.dumps(
            {
                "state": "after_scenarios",
                "database": {
                    "path": str(demo / ".devdata" / "data" / "pharmadesk.db"),
                    "sha256_end": "0" * 64,
                },
            }
        ),
        encoding="utf-8",
    )

    result = _run(
        demo / "build_evidence.py",
        "--workspace",
        str(demo),
        "--state",
        "after_scenarios",
    )

    assert result.returncode == 1
    assert "does not match" in result.stderr
