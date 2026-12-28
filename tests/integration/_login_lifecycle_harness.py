"""Subprocess harness: exercise the real Qt lifecycle without a display.

This module is not a test module.  It is executed by
``test_login_lifecycle_process.py`` with an isolated workspace so that the
actual ``QApplication`` event loop is used, not a mocked one.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication

from pharmadesk.__main__ import ApplicationRunner
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.bootstrap.paths import WorkspacePaths
from pharmadesk.ui.login import LoginDialog

ADMIN_PASSWORD = "StrongPass1"


def _active_login() -> LoginDialog | None:
    widget = QApplication.activeModalWidget()
    if isinstance(widget, LoginDialog):
        return widget
    return None


def _submit_login(attempt: int = 0) -> None:
    dialog = _active_login()
    if dialog is None:
        if attempt < 80:
            QTimer.singleShot(50, lambda: _submit_login(attempt + 1))
        return
    dialog.username.setText("admin")
    dialog.password.setText(ADMIN_PASSWORD)
    dialog._submit()


def _reject_login(attempt: int = 0) -> None:
    dialog = _active_login()
    if dialog is None:
        if attempt < 80:
            QTimer.singleShot(50, lambda: _reject_login(attempt + 1))
        return
    dialog.reject()


def _logout_when_ready(runner: ApplicationRunner, attempt: int = 0) -> None:
    if runner.window is not None:
        runner.logout()
        return
    if attempt < 80:
        QTimer.singleShot(50, lambda: _logout_when_ready(runner, attempt + 1))


def _close_main_when_ready(runner: ApplicationRunner, attempt: int = 0) -> None:
    if runner.window is not None:
        runner.window.close()
        return
    if attempt < 80:
        QTimer.singleShot(50, lambda: _close_main_when_ready(runner, attempt + 1))


def main() -> int:
    if len(sys.argv) != 3:
        print("usage: _login_lifecycle_harness.py SCENARIO WORKSPACE")
        return 2
    scenario = sys.argv[1]
    workspace = Path(sys.argv[2])
    paths = WorkspacePaths.development(workspace)
    paths.ensure_directories()
    container = AppContainer.create(paths)
    started = time.monotonic()
    try:
        if scenario != "cancel":
            container.create_initial_admin(
                full_name="Lifecycle Admin",
                username="admin",
                password=ADMIN_PASSWORD,
            )
        app = QApplication.instance() or QApplication([])
        runner = ApplicationRunner(app, container)
        fallback = QTimer()
        fallback.setSingleShot(True)
        fallback.timeout.connect(lambda: app.exit(7))
        fallback.start(10000)

        if scenario == "cancel":
            QTimer.singleShot(50, _reject_login)
        elif scenario == "logout_cancel":
            QTimer.singleShot(50, _submit_login)
            QTimer.singleShot(100, lambda: _logout_when_ready(runner))
            QTimer.singleShot(150, _reject_login)
        elif scenario == "main_close":
            QTimer.singleShot(50, _submit_login)
            QTimer.singleShot(100, lambda: _close_main_when_ready(runner))
        else:
            print(f"unknown scenario: {scenario}")
            return 2

        code = runner.start()
        elapsed = time.monotonic() - started
        print(f"scenario={scenario} code={code} elapsed={elapsed:.3f}")
        return code
    finally:
        container.close()


if __name__ == "__main__":
    raise SystemExit(main())
