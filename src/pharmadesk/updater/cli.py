"""Command-line entry point for the external application-update helper.

The helper is launched elevated by the running application after the user
confirms an update.  It waits for the old ``PharmaDesk.exe`` to exit, verifies
the signed ZIP and its file hashes, swaps the application files with an
automatic rollback copy, launches the new version with a startup handshake and
reports any failure in a native Arabic Windows message box.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Sequence
from pathlib import Path

from pharmadesk.application.update_keys import UpdateKeyring
from pharmadesk.updater.engine import (
    DEFAULT_STARTUP_TIMEOUT_SECONDS,
    DEFAULT_WAIT_TIMEOUT_SECONDS,
    UpdateApplyResult,
    UpdaterError,
    apply_update,
)

PROGRAM_TITLE = "تحديث PharmaDesk"

ApplyFunction = Callable[..., UpdateApplyResult]
ErrorShower = Callable[[str, str], None]


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="PharmaDeskUpdater",
        description="Verify and apply a signed PharmaDesk ZIP update package.",
    )
    parser.add_argument("--package", required=True, help="Signed update ZIP path")
    parser.add_argument("--sha256", required=True, help="Expected SHA-256 of the ZIP")
    parser.add_argument("--version", required=True, help="Expected package version")
    parser.add_argument("--install-dir", required=True, help="PharmaDesk install directory")
    parser.add_argument(
        "--parent-pid",
        type=int,
        default=0,
        help="PID of the running application to wait for before replacing files",
    )
    parser.add_argument(
        "--wait-timeout",
        type=float,
        default=DEFAULT_WAIT_TIMEOUT_SECONDS,
        help="Seconds to wait for the parent application to exit",
    )
    parser.add_argument(
        "--startup-timeout",
        type=float,
        default=DEFAULT_STARTUP_TIMEOUT_SECONDS,
        help="Seconds to wait for the new application's startup handshake",
    )
    parser.add_argument(
        "--handshake-dir",
        default=None,
        help=(
            "Existing, non-elevated directory where the new application writes "
            "the startup handshake. When omitted a temporary directory is created."
        ),
    )
    return parser


def _default_show_error(title: str, message: str) -> None:
    from pharmadesk.updater.windows import show_error_message

    show_error_message(title, message)


def main(
    argv: Sequence[str] | None = None,
    *,
    apply_fn: ApplyFunction | None = None,
    shower: ErrorShower | None = None,
    keyring: UpdateKeyring | None = None,
) -> int:
    """Run the helper CLI and return a process exit code."""
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = exc.code
        return int(code) if isinstance(code, int) else 1
    active_apply: ApplyFunction = apply_fn or apply_update
    active_show: ErrorShower = shower or _default_show_error
    try:
        active_keyring = keyring if keyring is not None else UpdateKeyring.from_env()
    except Exception as exc:
        active_show(PROGRAM_TITLE, f"تعذر تحميل مفاتيح التحقق من تحديث البرنامج: {exc}")
        return 3
    try:
        active_apply(
            Path(args.package),
            Path(args.install_dir),
            keyring=active_keyring,
            expected_sha256=args.sha256,
            expected_version=args.version,
            parent_pid=args.parent_pid if args.parent_pid > 0 else None,
            wait_timeout=args.wait_timeout,
            startup_timeout=args.startup_timeout,
            handshake_dir=args.handshake_dir,
        )
    except UpdaterError as exc:
        active_show(PROGRAM_TITLE, str(exc))
        return int(exc.exit_code)
    except Exception as exc:  # pragma: no cover - defensive final safety net
        active_show(PROGRAM_TITLE, f"حدث خطأ غير متوقع أثناء تحديث البرنامج: {exc}")
        return 1
    return 0


__all__ = ["PROGRAM_TITLE", "main"]
