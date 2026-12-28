"""PharmaDesk Demo launcher.

The Demo runs the same source tree as development, but it is wired to an
explicit workspace rooted at this folder.  Every writable path (database,
logs, backups, exports, temp, cache) therefore lives under ``demo/``.

Safety rules enforced before any UI is shown:
* the resolved database path must be inside ``demo/``;
* it must never equal the development database path;
* the database file must already exist (created by ``prepare_demo.py``).
"""

from __future__ import annotations

import sys
from pathlib import Path

DEMO_ROOT = Path(__file__).resolve().parent
PROJECT_ROOT = DEMO_ROOT.parent
DEV_DATABASE = (PROJECT_ROOT / ".devdata" / "data" / "pharmadesk.db").resolve()

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")


def _abort(message: str) -> None:
    print(f"[DEMO][ABORT] {message}", file=sys.stderr)
    raise SystemExit(2)


class PathSafetyError(RuntimeError):
    """Raised when the launcher is pointed at a database outside the demo."""


def _is_within(root: Path, candidate: Path) -> bool:
    try:
        candidate.resolve().relative_to(root.resolve())
    except (OSError, ValueError):
        return False
    return True


def check_database_path(demo_root: Path, db_path: Path, dev_database: Path) -> Path:
    """Return the resolved demo database or raise if the path is unsafe."""
    demo = demo_root.resolve()
    database = db_path.resolve()
    development = dev_database.resolve()
    if database == demo:
        raise PathSafetyError(f"database path is the demo root itself: {database}")
    if not _is_within(demo, database):
        raise PathSafetyError(f"resolved database escapes the demo root: {database}")
    if database == development:
        raise PathSafetyError("resolved database is the development database")
    return database


def main() -> int:
    from sqlalchemy import text

    from pharmadesk.bootstrap.paths import WorkspacePaths
    from pharmadesk.bootstrap.startup import initialize_application

    paths = WorkspacePaths.development(DEMO_ROOT)
    expected_db = (paths.data / "pharmadesk.db").resolve()

    try:
        check_database_path(DEMO_ROOT, expected_db, DEV_DATABASE)
    except PathSafetyError as error:
        _abort(str(error))
    if not expected_db.exists():
        _abort(f"demo database missing; run prepare_demo.py first ({expected_db})")

    container = initialize_application(paths)
    try:
        actual_db = container.db.path.resolve()
        try:
            check_database_path(DEMO_ROOT, actual_db, DEV_DATABASE)
        except PathSafetyError as error:
            _abort(str(error))
        if actual_db != expected_db:
            _abort(f"runtime database path is not the demo database: {actual_db}")

        with container.db.read() as session:
            rows = session.execute(text("PRAGMA database_list")).all()
        main_file = next((Path(row[2]).resolve() for row in rows if row[1] == "main"), None)
        if main_file != expected_db:
            _abort(f"SQLite main file mismatch: {main_file}")

        ok, detail = container.db.integrity_check()
        if not ok:
            _abort(f"demo database integrity check failed: {detail}")

        print(f"[DEMO] root      : {paths.root}")
        print(f"[DEMO] database  : {actual_db}")
        print(f"[DEMO] dev db    : {DEV_DATABASE} (different, not opened)")
        print("[DEMO] integrity : ok")

        if "--check" in sys.argv[1:]:
            print("[DEMO] check-only mode: isolation verified, UI not started")
            return 0

        from PySide6.QtWidgets import QApplication

        from pharmadesk.__main__ import ApplicationRunner
        from pharmadesk.ui.theme import apply_theme

        app = QApplication([sys.argv[0], *sys.argv[1:]])
        app.setApplicationName("PharmaDesk Demo")
        app.setOrganizationName("PharmaDesk Demo")
        apply_theme(app)
        print("[DEMO] starting the demo UI (login window)")
        return ApplicationRunner(app, container).start()
    finally:
        container.close()


if __name__ == "__main__":
    raise SystemExit(main())
