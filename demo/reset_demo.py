"""Safely reset the isolated Demo workspace, then (optionally) prove it.

The only folder this script may ever delete or replace is:

    <demo-root>/.devdata

Before touching anything it canonicalises every path and refuses to continue if:

* the demo root is the project root (or any parent of it);
* the target is not exactly ``<demo-root>/.devdata``;
* the target overlaps the development data folder (either project layout);
* the target is reached through a symlink or junction;
* the target is a file instead of a folder.

The reset is non-destructive until validation passes: the existing workspace is
renamed aside first, the fresh database is built by ``prepare_demo.py``, and the
result is verified (open shift dated today, zero sales, clean integrity).  If
anything fails, the previous workspace is restored.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime
from pathlib import Path

DEMO_ROOT = Path(__file__).resolve().parent
REAL_PROJECT_ROOT = DEMO_ROOT.parent
REAL_DEV_DATA = (REAL_PROJECT_ROOT / ".devdata").resolve()
REAL_DEV_DATABASE = (REAL_DEV_DATA / "data" / "pharmadesk.db").resolve()

WORKSPACE_NAME = ".devdata"

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")


class UnsafeResetError(RuntimeError):
    """Raised when reset would touch something outside the demo workspace."""


def _canonical(path: Path) -> Path:
    """Resolve an absolute path, following junctions/symlinks to the real target."""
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


def validate_reset(
    demo_root: Path,
    project_root: Path,
    workspace: Path,
    *,
    extra_protected: tuple[Path, ...] = (),
) -> tuple[Path, Path]:
    """Validate the reset target and return ``(canonical_demo_root, canonical_target)``."""
    demo = _canonical(demo_root)
    project = _canonical(project_root)
    requested = Path(os.path.abspath(os.fspath(workspace)))
    target = _canonical(requested)

    if not demo.is_dir():
        raise UnsafeResetError(f"demo root is not an existing folder: {demo}")
    if demo == project:
        raise UnsafeResetError("demo root must not be the project root")
    if not _is_within(project, demo):
        raise UnsafeResetError(f"demo root is outside the project: {demo}")
    if requested != target:
        raise UnsafeResetError(
            f"workspace is reached through a link/junction and was refused: {requested} -> {target}"
        )
    if target == demo:
        raise UnsafeResetError("reset target must not be the demo root itself")
    if target.name != WORKSPACE_NAME:
        raise UnsafeResetError(f"reset target must be named {WORKSPACE_NAME}: {target}")
    if target.parent != demo:
        raise UnsafeResetError(f"reset target must sit directly under the demo root: {target}")
    if target.exists() and not target.is_dir():
        raise UnsafeResetError(f"reset target is a file, not a folder: {target}")

    protected = {
        _canonical(project / ".devdata"),
        _canonical(REAL_DEV_DATA),
        _canonical(REAL_DEV_DATABASE),
        *(_canonical(path) for path in extra_protected),
    }
    for path in protected:
        if path == target or _is_within(path, target) or _is_within(target, path):
            raise UnsafeResetError(f"reset target overlaps protected data: {path}")

    database = _canonical(target / "data" / "pharmadesk.db")
    if database == _canonical(REAL_DEV_DATABASE):
        raise UnsafeResetError("demo database path equals the development database")
    if not _is_within(target, database):
        raise UnsafeResetError(f"demo database escapes the reset target: {database}")
    return demo, target


def _env(project_root: Path) -> dict[str, str]:
    env = os.environ.copy()
    parts = [str(project_root / "src"), str(project_root)]
    if env.get("PYTHONPATH"):
        parts.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.pathsep.join(parts)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env.setdefault("QT_QPA_PLATFORM", "offscreen")
    return env


def _run(script: Path, args: list[str], project_root: Path) -> int:
    command = [sys.executable, str(script), *args]
    print(f"[RESET] running: {' '.join(command)}")
    completed = subprocess.run(
        command,
        cwd=str(project_root),
        env=_env(project_root),
        check=False,
    )
    return completed.returncode


def _read_only(db: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)


def verify_fresh(demo_root: Path, workspace: Path) -> list[str]:
    """Return a list of problems; an empty list means the fresh demo is valid."""
    problems: list[str] = []
    try:
        _, target = validate_reset(demo_root, demo_root.parent, workspace)
    except UnsafeResetError as error:
        return [str(error)]
    database = target / "data" / "pharmadesk.db"
    if not database.is_file() or database.stat().st_size == 0:
        return [f"database was not created: {database}"]

    expected_today = datetime.now().astimezone().date().isoformat()
    try:
        connection = _read_only(database)
    except sqlite3.Error as error:
        return [f"cannot open the fresh database: {error}"]
    try:
        integrity = connection.execute("pragma integrity_check").fetchone()
        if not integrity or integrity[0] != "ok":
            problems.append(f"integrity_check failed: {integrity}")
        violations = connection.execute("pragma foreign_key_check").fetchall()
        if violations:
            problems.append(f"foreign_key_check returned {len(violations)} row(s)")
        shifts = connection.execute(
            "select business_date from shifts where status='open'"
        ).fetchall()
        if len(shifts) != 1:
            problems.append(f"expected exactly one open shift, found {len(shifts)}")
        elif shifts[0][0] != expected_today:
            problems.append(f"open shift date is {shifts[0][0]}, expected today {expected_today}")
        sales = connection.execute("select count(*) from sales").fetchone()[0]
        if sales != 0:
            problems.append(f"fresh demo has {sales} sale(s)")
        products = connection.execute("select count(*) from products").fetchone()[0]
        if products <= 0:
            problems.append("fresh demo has no products")
        categories = connection.execute("select count(*) from categories").fetchone()[0]
        if categories <= 0:
            problems.append("fresh demo has no categories")
        manufacturers = connection.execute("select count(*) from manufacturers").fetchone()[0]
        if manufacturers <= 0:
            problems.append("fresh demo has no manufacturers")
        name_row = connection.execute(
            "select value_json from settings where key='pharmacy.name'"
        ).fetchone()
        if not name_row or "تجريبي" not in str(name_row[0]):
            problems.append("pharmacy identity is not marked as a demo")
        schema = connection.execute(
            "select value from app_meta where key='schema_version'"
        ).fetchone()
        if not schema or not str(schema[0]).strip():
            problems.append("schema_version is missing")
    finally:
        connection.close()
    return problems


def _archive_evidence(demo_root: Path, target: Path) -> None:
    """Move previous evidence aside so it can never be mistaken for current."""
    evidence = demo_root / "evidence"
    if evidence == target or not evidence.exists():
        return
    if not _is_within(_canonical(demo_root), _canonical(evidence)):
        raise UnsafeResetError(f"evidence folder escapes the demo root: {evidence}")
    files = sorted(evidence.glob("*.json"))
    if not files:
        return
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    archive = evidence / "archive" / stamp
    archive.mkdir(parents=True, exist_ok=True)
    for path in files:
        destination = archive / path.name
        shutil.move(str(path), str(destination))
        print(f"[RESET] archived previous evidence: {destination.relative_to(demo_root)}")


def _remove_tree(path: Path, demo_root: Path) -> None:
    """Remove a folder only after re-checking that it is inside the demo root."""
    canonical = _canonical(path)
    if canonical == _canonical(demo_root) or not _is_within(_canonical(demo_root), canonical):
        raise UnsafeResetError(f"refusing to delete outside the demo root: {canonical}")
    shutil.rmtree(canonical)


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Safely reset the PharmaDesk demo workspace.")
    parser.add_argument(
        "--demo-root",
        type=Path,
        default=DEMO_ROOT,
        help="Demo folder that contains prepare_demo.py (defaults to this script's folder).",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Required when demo/.devdata already exists.",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Validate paths only; change nothing.",
    )
    parser.add_argument(
        "--run-scenarios",
        action="store_true",
        help="Run run_scenarios.py after a successful reset.",
    )
    parser.add_argument(
        "--evidence",
        action="store_true",
        help="Run build_evidence.py after the scenarios.",
    )
    parser.add_argument(
        "--full",
        action="store_true",
        help="Shorthand for --run-scenarios --evidence.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    demo_root = args.demo_root.resolve()
    project_root = demo_root.parent
    workspace = demo_root / WORKSPACE_NAME
    run_scenarios = args.run_scenarios or args.full
    build_evidence = args.evidence or args.full

    try:
        demo, target = validate_reset(demo_root, project_root, workspace)
    except UnsafeResetError as error:
        print(f"[RESET][ABORT] {error}", file=sys.stderr)
        print("[RESET][ABORT] nothing was deleted", file=sys.stderr)
        return 2

    database = target / "data" / "pharmadesk.db"
    prepare_script = demo / "prepare_demo.py"
    scenarios_script = demo / "run_scenarios.py"
    evidence_script = demo / "build_evidence.py"

    print(f"[RESET] demo root : {demo}")
    print(f"[RESET] target    : {target}")
    print(f"[RESET] database  : {database}")
    print(f"[RESET] protected : {_canonical(REAL_DEV_DATA)} (never touched)")

    if args.check:
        if target.exists():
            if not database.is_file():
                print("[RESET][CHECK] workspace exists but the database is missing")
                return 2
            print(f"[RESET][CHECK] existing database sha256: {_sha256(database)}")
            print(f"[RESET][CHECK] existing database size  : {database.stat().st_size}")
        else:
            print("[RESET][CHECK] workspace does not exist yet")
        print("[RESET][CHECK] path safety verified; nothing was changed")
        return 0

    if not prepare_script.is_file():
        print(f"[RESET][ABORT] missing prepare script: {prepare_script}", file=sys.stderr)
        return 2
    if run_scenarios and not scenarios_script.is_file():
        print(f"[RESET][ABORT] missing scenario script: {scenarios_script}", file=sys.stderr)
        return 2
    if build_evidence and not evidence_script.is_file():
        print(f"[RESET][ABORT] missing evidence script: {evidence_script}", file=sys.stderr)
        return 2

    existed = target.exists()
    if existed and not args.force:
        print(
            "[RESET][ABORT] demo data already exists; re-run with --force "
            "(reset_demo.ps1 asks for confirmation)",
            file=sys.stderr,
        )
        print("[RESET][ABORT] nothing was deleted", file=sys.stderr)
        return 2

    try:
        _archive_evidence(demo, target)
    except (OSError, UnsafeResetError) as error:
        print(f"[RESET][ABORT] could not archive previous evidence: {error}", file=sys.stderr)
        print("[RESET][ABORT] nothing was deleted", file=sys.stderr)
        return 2

    old_workspace: Path | None = None
    if existed:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        old_workspace = demo / f"{WORKSPACE_NAME}.reset-{stamp}"
        try:
            target.rename(old_workspace)
        except OSError as error:
            print(
                "[RESET][ABORT] could not move the old demo data "
                f"(close the demo UI first): {error}",
                file=sys.stderr,
            )
            print("[RESET][ABORT] nothing was deleted", file=sys.stderr)
            return 2
        print(f"[RESET] previous workspace moved aside: {old_workspace.name}")

    try:
        rc = _run(prepare_script, ["--workspace", str(demo)], project_root)
    except OSError as error:
        print(f"[RESET][ABORT] could not start prepare_demo.py: {error}", file=sys.stderr)
        rc = 2

    if rc == 0:
        problems = verify_fresh(demo, target)
        if problems:
            print("[RESET][ABORT] the fresh demo failed verification:", file=sys.stderr)
            for problem in problems:
                print(f"  - {problem}", file=sys.stderr)
            rc = 2

    if rc != 0:
        # Roll back: remove only the new workspace, then restore the old one.
        if target.exists():
            try:
                _remove_tree(target, demo)
            except (OSError, UnsafeResetError) as error:
                print(
                    f"[RESET][WARN] could not remove the failed workspace: {error}", file=sys.stderr
                )
        if old_workspace is not None and old_workspace.exists():
            try:
                old_workspace.rename(target)
                print("[RESET] previous demo workspace restored")
            except OSError as error:
                print(
                    f"[RESET][WARN] previous workspace is kept at {old_workspace}: {error}",
                    file=sys.stderr,
                )
        return rc

    if old_workspace is not None and old_workspace.exists():
        try:
            _remove_tree(old_workspace, demo)
            print("[RESET] previous workspace removed")
        except (OSError, UnsafeResetError) as error:
            print(
                f"[RESET][WARN] previous workspace kept at {old_workspace}: {error}",
                file=sys.stderr,
            )

    print(f"[RESET] fresh database sha256: {_sha256(database)}")
    connection = _read_only(database)
    try:
        shift_date = connection.execute(
            "select business_date from shifts where status='open'"
        ).fetchone()
        products = connection.execute("select count(*) from products").fetchone()[0]
    finally:
        connection.close()
    print(f"[RESET] open shift : {shift_date[0] if shift_date else 'MISSING'}")
    print(f"[RESET] products   : {products}")
    print("[RESET] fresh demo is ready")

    if run_scenarios:
        rc = _run(scenarios_script, ["--workspace", str(demo)], project_root)
        if rc != 0:
            print(
                f"[RESET][ERROR] scenarios failed with exit code {rc}; evidence was not refreshed",
                file=sys.stderr,
            )
            return rc

    if build_evidence:
        rc = _run(
            evidence_script,
            ["--workspace", str(demo), "--state", "after_scenarios"],
            project_root,
        )
        if rc != 0:
            print(
                f"[RESET][ERROR] evidence build failed with exit code {rc}",
                file=sys.stderr,
            )
            return rc

    print("[RESET] done")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
