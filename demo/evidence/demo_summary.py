"""Read-only summary of the isolated Demo database (evidence helper)."""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

DEMO_DB = Path(__file__).resolve().parents[1] / ".devdata" / "data" / "pharmadesk.db"

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def main() -> int:
    if not DEMO_DB.exists():
        print(f"missing demo database: {DEMO_DB}", file=sys.stderr)
        return 2
    connection = sqlite3.connect(f"file:{DEMO_DB.as_posix()}?mode=ro", uri=True)
    try:

        def count(table: str, where: str = "") -> int:
            suffix = f" where {where}" if where else ""
            row = connection.execute(f"select count(*) from {table}{suffix}").fetchone()
            return int(row[0])

        summary = {
            "demo_database": str(DEMO_DB),
            "products": count("products"),
            "suppliers": count("suppliers"),
            "customers": count("customers"),
            "batches": count("batches"),
            "purchase_invoices": count("purchase_invoices"),
            "sales": count("sales"),
            "users": count("users"),
            "open_shifts": count("shifts", "status='open'"),
            "schema_version": connection.execute(
                "select value from app_meta where key='schema_version'"
            ).fetchone()[0],
        }
    finally:
        connection.close()
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
