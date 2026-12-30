"""Regression tests for login/logout/main-window application lifecycle."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
from PySide6.QtWidgets import QDialog

import pharmadesk.__main__ as main_module
from pharmadesk.__main__ import ApplicationRunner


class RecordingApp:
    def __init__(self, exit_code: int = 0) -> None:
        self.exit_code = exit_code
        self.exec_calls = 0
        self.quit_calls = 0
        self.quit_on_last_window_closed: bool | None = None

    def setQuitOnLastWindowClosed(self, value: bool) -> None:
        self.quit_on_last_window_closed = value

    def quit(self) -> None:
        self.quit_calls += 1

    def exec(self) -> int:
        self.exec_calls += 1
        return self.exit_code


class FakeSignal:
    def __init__(self) -> None:
        self._slots: list[Callable[[], None]] = []

    def connect(self, slot: Callable[[], None]) -> None:
        self._slots.append(slot)

    def emit(self) -> None:
        for slot in list(self._slots):
            slot()


class FakeWindow:
    def __init__(self) -> None:
        self.logout_requested = FakeSignal()
        self.closed = FakeSignal()
        self.marked_logging_out = False
        self.close_called = False
        self.deleted = False
        self.shown = False
        self.raised = False
        self.activated = False

    def mark_logging_out(self) -> None:
        self.marked_logging_out = True

    def close(self) -> None:
        self.close_called = True

    def deleteLater(self) -> None:
        self.deleted = True

    def show(self) -> None:
        self.shown = True

    def raise_(self) -> None:
        self.raised = True

    def activateWindow(self) -> None:
        self.activated = True


class FakeContainer:
    def __init__(self, *, first_run: bool = False) -> None:
        self.first_run = first_run
        self.logout_calls = 0

    def is_first_run(self) -> bool:
        return self.first_run

    def logout(self) -> None:
        self.logout_calls += 1


class FakeDialog:
    def __init__(self, container: object, result: QDialog.DialogCode) -> None:
        self.container = container
        self.result = result

    def exec(self) -> QDialog.DialogCode:
        return self.result


class FakeTimer:
    @staticmethod
    def singleShot(_milliseconds: int, callback: Callable[[], None]) -> None:
        callback()


def dialog_factory(result: QDialog.DialogCode) -> Callable[[object], FakeDialog]:
    def build(container: object) -> FakeDialog:
        return FakeDialog(container, result)

    return build


@pytest.mark.parametrize("first_run", [True, False])
def test_cancelled_login_does_not_start_event_loop(
    monkeypatch: pytest.MonkeyPatch, first_run: bool
) -> None:
    app = RecordingApp(exit_code=5)
    container = FakeContainer(first_run=first_run)
    monkeypatch.setattr(main_module, "LoginDialog", dialog_factory(QDialog.DialogCode.Rejected))

    runner = ApplicationRunner(app, container)  # type: ignore[arg-type]
    assert runner.start() == 0
    assert app.quit_on_last_window_closed is False
    assert app.exec_calls == 0
    assert app.quit_calls == 0
    assert runner.window is None


def test_accepted_login_opens_main_window_and_enters_event_loop(
    qtbot: object,
    container: Any,
    admin: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    del admin
    app = RecordingApp(exit_code=7)
    monkeypatch.setattr(main_module, "LoginDialog", dialog_factory(QDialog.DialogCode.Accepted))

    runner = ApplicationRunner(app, container)  # type: ignore[arg-type]
    assert runner.start() == 7
    assert app.exec_calls == 1
    assert runner.window is not None
    assert hasattr(qtbot, "addWidget")
    qtbot.addWidget(runner.window)  # type: ignore[attr-defined]

    runner.window.close()
    assert app.quit_calls == 1


def test_logout_returns_to_login_without_quitting_application(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = RecordingApp()
    container = FakeContainer()
    runner = ApplicationRunner(app, container)  # type: ignore[arg-type]
    old_window = FakeWindow()
    runner.window = old_window  # type: ignore[assignment]

    monkeypatch.setattr(main_module, "LoginDialog", dialog_factory(QDialog.DialogCode.Accepted))
    monkeypatch.setattr(main_module, "MainWindow", lambda _container: FakeWindow())
    monkeypatch.setattr(main_module, "QTimer", FakeTimer)

    runner.logout()

    assert old_window.marked_logging_out is True
    assert old_window.close_called is True
    assert old_window.deleted is True
    assert container.logout_calls == 1
    assert app.quit_calls == 0
    assert runner.window is not None
    assert runner.window is not old_window


def test_cancelled_login_after_logout_quits_application(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = RecordingApp()
    container = FakeContainer()
    runner = ApplicationRunner(app, container)  # type: ignore[arg-type]
    runner.window = FakeWindow()  # type: ignore[assignment]

    monkeypatch.setattr(main_module, "LoginDialog", dialog_factory(QDialog.DialogCode.Rejected))
    monkeypatch.setattr(main_module, "QTimer", FakeTimer)

    runner.logout()

    assert container.logout_calls == 1
    assert app.quit_calls == 1
    assert runner.window is None


class MaximizedFakeWindow(FakeWindow):
    def __init__(self) -> None:
        super().__init__()
        self.maximized = False

    def showMaximized(self) -> None:
        self.maximized = True


def test_accepted_login_opens_main_window_maximized(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = RecordingApp()
    container = FakeContainer()
    runner = ApplicationRunner(app, container)  # type: ignore[arg-type]
    created = MaximizedFakeWindow()
    monkeypatch.setattr(main_module, "LoginDialog", dialog_factory(QDialog.DialogCode.Accepted))
    monkeypatch.setattr(main_module, "MainWindow", lambda _container: created)

    assert runner.show_login() is True
    assert runner.window is created
    assert created.maximized is True
    assert created.shown is False
    assert created.raised is True
    assert created.activated is True
