"""Build an evidence file from the *actual* demo database state.

Sequence expected by the demo package:

    reset_demo.py  ->  run_scenarios.py  ->  build_evidence.py

This script is read-mostly: it only opens the demo database inside the demo
workspace (and checkpoints an empty WAL when needed) so the SHA-256 it records
really describes the delivered database.  It never opens the development
database for writing, and records only its hash/mtime as an isolation check.

``final_state.json`` always states whether the numbers describe the fresh seed
or the state after the scenarios, and whether the scenario evidence still
matches the current database hash.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path

DEMO_ROOT = Path(__file__).resolve().parent
PROJECT_ROOT = DEMO_ROOT.parent
DEV_DATA = (PROJECT_ROOT / ".devdata").resolve()
DEV_DATABASE = (DEV_DATA / "data" / "pharmadesk.db").resolve()

WORKSPACE_NAME = ".devdata"

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")


class UnsafeEvidenceError(RuntimeError):
    """Raised when evidence would be built from a non-demo database."""


def _canonical(path: Path) -> Path:
    return Path(os.path.realpath(os.path.abspath(os.fspath(path))))


def _is_within(root: Path, candidate: Path) -> bool:
    try:
        candidate.relative_to(root)
    except ValueError:
        return False
    return True


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest().upper()


def validate_workspace(demo_root: Path) -> tuple[Path, Path]:
    demo = _canonical(demo_root)
    target = _canonical(demo / WORKSPACE_NAME)
    requested = Path(os.path.abspath(os.fspath(demo / WORKSPACE_NAME)))
    if not demo.is_dir():
        raise UnsafeEvidenceError(f"demo root is not a folder: {demo}")
    if requested != target:
        raise UnsafeEvidenceError(
            f"workspace is reached through a link/junction: {requested} -> {target}"
        )
    if target.parent != demo:
        raise UnsafeEvidenceError(f"workspace is not directly under the demo root: {target}")
    database = _canonical(target / "data" / "pharmadesk.db")
    if not _is_within(target, database):
        raise UnsafeEvidenceError(f"database escapes the workspace: {database}")
    if database == _canonical(DEV_DATABASE):
        raise UnsafeEvidenceError("database path equals the development database")
    if target == _canonical(DEV_DATA) or _is_within(_canonical(DEV_DATA), target):
        raise UnsafeEvidenceError(f"workspace overlaps development data: {target}")
    if not database.is_file():
        raise UnsafeEvidenceError(f"demo database is missing: {database}")
    return demo, database


def _checkpoint(database: Path) -> None:
    """Merge a non-empty WAL so the file hash describes all committed pages."""
    wal = database.with_name(database.name + "-wal")
    if not wal.exists() or wal.stat().st_size == 0:
        return
    connection = sqlite3.connect(database)
    try:
        connection.execute("pragma wal_checkpoint(TRUNCATE)")
    finally:
        connection.close()


def _count(connection: sqlite3.Connection, table: str) -> int:
    return int(connection.execute(f'select count(*) from "{table}"').fetchone()[0])


def collect(database: Path, state: str, scenario: dict[str, object] | None) -> dict[str, object]:
    connection = sqlite3.connect(f"file:{database.as_posix()}?mode=ro", uri=True)
    try:
        integrity = connection.execute("pragma integrity_check").fetchone()
        integrity_ok = bool(integrity) and integrity[0] == "ok"
        violations = connection.execute("pragma foreign_key_check").fetchall()
        schema_row = connection.execute(
            "select value from app_meta where key='schema_version'"
        ).fetchone()
        identity_rows = connection.execute(
            "select key, value_json from settings where key like 'pharmacy.%' order by key"
        ).fetchall()
        identity: dict[str, object] = {}
        for key, value_json in identity_rows:
            try:
                identity[key] = json.loads(value_json)
            except (TypeError, json.JSONDecodeError):
                identity[key] = value_json
        open_dates = [
            row[0]
            for row in connection.execute(
                "select business_date from shifts where status='open' order by id"
            )
        ]
        closed_count = int(
            connection.execute("select count(*) from shifts where status='closed'").fetchone()[0]
        )
        sales_by_day = {
            str(day): int(count)
            for day, count in connection.execute(
                "select business_date, count(*) from sales "
                "group by business_date order by business_date"
            )
        }
        counts = {
            "products": _count(connection, "products"),
            "product_units": _count(connection, "product_units"),
            "barcodes": _count(connection, "barcodes"),
            "categories": _count(connection, "categories"),
            "manufacturers": _count(connection, "manufacturers"),
            "suppliers": _count(connection, "suppliers"),
            "customers": _count(connection, "customers"),
            "batches": _count(connection, "batches"),
            "purchase_invoices": _count(connection, "purchase_invoices"),
            "sales": _count(connection, "sales"),
            "sale_returns": _count(connection, "sale_returns"),
            "customer_payments": _count(connection, "customer_payments"),
            "expenses": _count(connection, "expenses"),
            "users": _count(connection, "users"),
            "audit_log": _count(connection, "audit_log"),
            "stock_movements": _count(connection, "stock_movements"),
            "settings": _count(connection, "settings"),
            "open_shifts": len(open_dates),
            "closed_shifts": closed_count,
        }
        journal_row = connection.execute("pragma journal_mode").fetchone()
        journal_mode = "" if journal_row is None else str(journal_row[0])
    finally:
        connection.close()

    wal = database.with_name(database.name + "-wal")
    wal_bytes = wal.stat().st_size if wal.exists() else 0
    scenario_matches: bool | None = None
    if scenario is not None:
        database_block = scenario.get("database", {})
        if isinstance(database_block, dict):
            scenario_matches = database_block.get("sha256_end") == _sha256(database)

    return {
        "state": state,
        "demo": {
            "path": str(database),
            "sha256": _sha256(database),
            "size_bytes": database.stat().st_size,
            "mtime_utc": datetime.fromtimestamp(database.stat().st_mtime, tz=UTC).isoformat(),
            "wal_bytes": wal_bytes,
            "journal_mode": journal_mode,
            "schema_version": "" if schema_row is None else str(schema_row[0]),
            "integrity_ok": integrity_ok,
            "integrity_detail": "" if integrity is None else str(integrity[0]),
            "foreign_key_violations": len(violations),
        },
        "counts": counts,
        "identity": identity,
        "shifts": {"open_business_dates": open_dates, "closed": closed_count},
        "sales_by_business_date": sales_by_day,
        "scenario_evidence": {
            "file": "scenario_results.json" if scenario is not None else None,
            "state": None if scenario is None else scenario.get("state"),
            "sha256_end": (
                None
                if scenario is None
                else scenario.get("database", {}).get("sha256_end")
                if isinstance(scenario.get("database"), dict)
                else None
            ),
            "matches_current_database": scenario_matches,
        },
    }


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Build PharmaDesk demo evidence.")
    parser.add_argument(
        "--workspace",
        type=Path,
        default=DEMO_ROOT,
        help="Demo workspace root (defaults to this script's folder).",
    )
    parser.add_argument(
        "--state",
        choices=("auto", "fresh_seed", "after_scenarios"),
        default="auto",
        help="Declare which state the evidence describes.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    demo_root = args.workspace.resolve()

    try:
        demo, database = validate_workspace(demo_root)
    except UnsafeEvidenceError as error:
        print(f"[EVIDENCE][ABORT] {error}", file=sys.stderr)
        return 2

    evidence_dir = demo / "evidence"
    scenario_path = evidence_dir / "scenario_results.json"
    scenario: dict[str, object] | None = None
    if scenario_path.is_file():
        try:
            scenario = json.loads(scenario_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            print(f"[EVIDENCE][ABORT] cannot read {scenario_path}: {error}", file=sys.stderr)
            return 2

    state = args.state
    if state == "auto":
        state = "after_scenarios" if scenario is not None else "fresh_seed"

    _checkpoint(database)
    payload = collect(database, state, scenario if state == "after_scenarios" else None)
    payload.update(
        {
            "schema": "pharmadesk.demo.final_state/2",
            "generated_for": "PharmaDesk demo workspace",
            "generated_at_utc": datetime.now(UTC).isoformat(),
            "generated_at_local": datetime.now().astimezone().isoformat(),
            "notes": [
                "state=fresh_seed: counts describe a freshly seeded demo before any scenario.",
                "state=after_scenarios: counts describe the demo after run_scenarios.py, "
                "including the reopened shift for the local day.",
                "The development database is only hashed for isolation; its contents are "
                "never read or copied.",
            ],
        }
    )
    if scenario is not None:
        development_present = DEV_DATABASE.is_file()
        payload["isolation"] = {
            "development_database": str(DEV_DATABASE),
            "development_present": development_present,
            "development_sha256": _sha256(DEV_DATABASE) if development_present else "",
            "development_mtime_utc": (
                datetime.fromtimestamp(DEV_DATABASE.stat().st_mtime, tz=UTC).isoformat()
                if development_present
                else ""
            ),
            "development_opened": False,
        }

    evidence_dir.mkdir(parents=True, exist_ok=True)
    target = evidence_dir / "final_state.json"
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"[EVIDENCE] state      : {state}")
    print(f"[EVIDENCE] database   : {database}")
    print(f"[EVIDENCE] sha256     : {payload['demo']['sha256']}")
    print(f"[EVIDENCE] open shift : {payload['shifts']['open_business_dates']}")
    print(f"[EVIDENCE] counts     : {json.dumps(payload['counts'], ensure_ascii=False)}")
    print(f"[EVIDENCE] written    : {target}")

    if state == "after_scenarios":
        matches = payload["scenario_evidence"]["matches_current_database"]
        if matches is not True:
            print(
                "[EVIDENCE][ERROR] scenario_results.json does not match the current database; "
                "re-run the scenarios before publishing this evidence",
                file=sys.stderr,
            )
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
