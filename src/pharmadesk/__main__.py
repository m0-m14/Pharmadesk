"""Desktop entry point: initialize the application, log in and open the UI."""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox

from pharmadesk.bootstrap import single_instance
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.bootstrap.runtime import configure_webengine_cache
from pharmadesk.bootstrap.startup import initialize_application
from pharmadesk.domain.update_handshake import (
    parse_update_handshake_argument,
    write_update_handshake,
)
from pharmadesk.infrastructure.persistence.session import APP_VERSION
from pharmadesk.ui.login import LoginDialog
from pharmadesk.ui.main_window import MainWindow
from pharmadesk.ui.responsive import configure_high_dpi
from pharmadesk.ui.theme import apply_theme

_DUPLICATE_INSTANCE_MESSAGE = "PharmaDesk يعمل بالفعل.\nأغلق النسخة المفتوحة أولًا، ثم أعد المحاولة."
LOGGER = logging.getLogger("pharmadesk")


class ApplicationRunner:
    """Owns the container plus the login/main-window lifecycle."""

    def __init__(self, app: QApplication, container: AppContainer) -> None:
        self.app = app
        self.container = container
        self.window: MainWindow | None = None

    def start(self) -> int:
        self.app.setQuitOnLastWindowClosed(False)
        if not self.show_login():
            # The dialog had its own event loop.  Starting ``app.exec()`` after
            # the user cancelled it would leave a windowless process running.
            return 0
        return self.app.exec()

    def show_login(self) -> bool:
        dialog = LoginDialog(self.container)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return False
        self.window = MainWindow(self.container)
        self.window.logout_requested.connect(self.logout)
        self.window.closed.connect(self.app.quit)
        show_maximized = getattr(self.window, "showMaximized", None)
        if callable(show_maximized):
            show_maximized()
        else:
            self.window.show()
        self.window.raise_()
        self.window.activateWindow()
        return True

    def logout(self) -> None:
        window = self.window
        self.window = None
        if window is not None:
            window.mark_logging_out()
            window.close()
            window.deleteLater()
        self.container.logout()
        QTimer.singleShot(0, self._show_login_after_logout)

    def _show_login_after_logout(self) -> None:
        if not self.show_login():
            self.app.quit()


def build_application(argv: list[str] | None = None) -> tuple[QApplication, AppContainer]:
    configure_high_dpi()
    app = QApplication(argv if argv is not None else sys.argv)
    app.setApplicationName("MS PharmaDesk")
    app.setOrganizationName("MS PharmaDesk")
    apply_theme(app)
    container = initialize_application()
    configure_webengine_cache(container.paths)
    return app, container


def _report_duplicate_instance() -> None:
    platform = os.environ.get("QT_QPA_PLATFORM", "").strip().lower()
    if platform in {"offscreen", "minimal"}:
        print(_DUPLICATE_INSTANCE_MESSAGE, file=sys.stderr)
        return
    try:
        if QApplication.instance() is None:
            configure_high_dpi()
            QApplication(sys.argv)
        QMessageBox.information(None, "PharmaDesk", _DUPLICATE_INSTANCE_MESSAGE)
    except Exception:
        print(_DUPLICATE_INSTANCE_MESSAGE, file=sys.stderr)


def _write_handshake_safely(
    path: Path | None, *, ok: bool, message: str = ""
) -> None:
    if path is None:
        return
    try:
        write_update_handshake(path, ok=ok, version=APP_VERSION, message=message)
    except Exception as exc:  # pragma: no cover - best effort during startup failure
        LOGGER.error(
            "Could not write update startup handshake at %s: %s", path, exc
        )


def main() -> int:
    if "--version" in sys.argv[1:]:
        print(f"MS PharmaDesk {APP_VERSION}")
        return 0
    try:
        handshake_path = parse_update_handshake_argument(sys.argv[1:])
    except ValueError as exc:
        print(f"تعذر بدء التشغيل: {exc}", file=sys.stderr)
        return 1
    try:
        guard = single_instance.acquire()
    except single_instance.SingleInstanceError as exc:
        if handshake_path is not None:
            _write_handshake_safely(
                handshake_path,
                ok=False,
                message=f"تعذر بدء التشغيل: {exc}",
            )
            return 1
        print(f"تعذر بدء التشغيل: {exc}", file=sys.stderr)
        return 1
    if guard is None:
        if handshake_path is not None:
            _write_handshake_safely(
                handshake_path,
                ok=False,
                message=_DUPLICATE_INSTANCE_MESSAGE,
            )
            return 1
        _report_duplicate_instance()
        return 1
    try:
        container: AppContainer | None = None
        try:
            app, container = build_application()
            if handshake_path is not None:
                # The helper waits for this marker before deleting its rollback
                # copy; a failed write is treated as a startup failure so the
                # previous version is restored instead of running unconfirmed.
                write_update_handshake(handshake_path, ok=True, version=APP_VERSION)
        except Exception as exc:
            detail = str(exc)
            LOGGER.error("PharmaDesk failed to start: %s", detail, exc_info=True)
            if handshake_path is not None:
                LOGGER.error(
                    "Update startup handshake failure (handshake=%s, error=%s)",
                    handshake_path,
                    detail,
                )
            if container is not None:
                try:
                    container.close()
                except Exception:  # pragma: no cover - defensive cleanup
                    LOGGER.exception("Could not close container after startup failure")
            try:
                from pharmadesk.bootstrap.runtime import resolve_startup_paths

                detail += f"\n\nمجلد البيانات المتوقع: {resolve_startup_paths().root}"
            except Exception:  # pragma: no cover - the primary error is already shown
                pass
            if handshake_path is not None:
                _write_handshake_safely(handshake_path, ok=False, message=detail)
                return 1
            if QApplication.instance() is None:
                configure_high_dpi()
            fallback = QApplication.instance() or QApplication(sys.argv)
            QMessageBox.critical(
                None,
                "تعذر بدء التشغيل",
                "تعذر تجهيز مساحة عمل MS PharmaDesk.\n\n"
                f"{detail}\n\n"
                "تأكد من منح مستخدمي النظام صلاحية الكتابة على مجلد البيانات، "
                "ثم أعد المحاولة.",
            )
            del fallback
            return 1
        assert container is not None
        try:
            return ApplicationRunner(app, container).start()
        finally:
            container.close()
    finally:
        guard.release()


if __name__ == "__main__":
    raise SystemExit(main())
