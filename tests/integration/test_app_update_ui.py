"""UI tests for the manual signed application-update workflow."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, ClassVar

import pytest
from PySide6.QtWidgets import QDialog, QDialogButtonBox, QLabel
from tests.support import (
    cashier,
    signed_update_package,
    update_keyring,
    user_with_role,
)

from pharmadesk.application.dto import AppUpdatePreview
from pharmadesk.application.permissions import Actor, PermissionDeniedError
from pharmadesk.application.update_service import (
    PRE_UPDATE_BACKUP_PREFIX,
    UpdateLaunchError,
    UpdateService,
)
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.infrastructure.persistence.session import APP_VERSION
from pharmadesk.ui import widgets as widgets_module
from pharmadesk.ui.main_window import MainWindow
from pharmadesk.ui.pages import settings as settings_module
from pharmadesk.ui.pages.settings import SettingsPage, UpdatePreviewDialog


def _app(container: object) -> AppContainer:
    assert isinstance(container, AppContainer)
    return container


def _actor(admin: object) -> Actor:
    assert isinstance(admin, Actor)
    return admin


@dataclass
class _Dialogs:
    errors: list[BaseException] = field(default_factory=list)


class _FakeUpdateDialog:
    instances: ClassVar[list[_FakeUpdateDialog]] = []
    exec_result: ClassVar[int] = 0
    confirm_on_exec: ClassVar[bool] = False

    def __init__(self, preview: AppUpdatePreview, parent: object = None) -> None:
        self.preview = preview
        self.parent = parent
        self.confirm_requested = False
        self.exec_calls = 0
        _FakeUpdateDialog.instances.append(self)

    def exec(self) -> int:
        self.exec_calls += 1
        if self.exec_result == 1 and _FakeUpdateDialog.confirm_on_exec:
            self.confirm_requested = True
        return self.exec_result


@pytest.fixture()
def fake_update_dialog(monkeypatch: pytest.MonkeyPatch) -> type[_FakeUpdateDialog]:
    _FakeUpdateDialog.instances.clear()
    _FakeUpdateDialog.exec_result = 0
    _FakeUpdateDialog.confirm_on_exec = False
    monkeypatch.setattr(settings_module, "UpdatePreviewDialog", _FakeUpdateDialog)
    return _FakeUpdateDialog


def _capture_errors(monkeypatch: pytest.MonkeyPatch) -> _Dialogs:
    dialogs = _Dialogs()
    monkeypatch.setattr(
        widgets_module,
        "show_exception",
        lambda parent, exc: dialogs.errors.append(exc),
    )
    return dialogs


class _FakeLauncher:
    def __init__(self, error: BaseException | None = None) -> None:
        self.error = error
        self.calls: list[tuple[Path, list[str], Path]] = []

    def __call__(self, helper: Path, args: Any, *, working_dir: Path) -> None:
        self.calls.append((Path(helper), list(args), Path(working_dir)))
        if self.error is not None:
            raise self.error


def _install_service(
    app: AppContainer,
    tmp_path: Path,
    *,
    launcher: _FakeLauncher | None = None,
) -> tuple[UpdateService, Path]:
    install = tmp_path.parent / f"{tmp_path.name}-install"
    install.mkdir(parents=True, exist_ok=True)
    (install / "PharmaDesk.exe").write_bytes(b"old app")
    (install / "PharmaDeskUpdater.exe").write_bytes(b"old helper")
    staging = tmp_path.parent / f"{tmp_path.name}-staging"
    service = UpdateService(
        app.db,
        app.paths,
        app.clock,
        keyring=update_keyring(),
        launcher=launcher if launcher is not None else _FakeLauncher(),
        install_dir=install,
        staging_root=staging,
        parent_pid=9876,
    )
    app.updates = service
    return service, install


def _preview(**overrides: object) -> AppUpdatePreview:
    values: dict[str, object] = {
        "current_version": "0.1.0",
        "new_version": "0.2.0",
        "release_date": "2026-12-29",
        "release_notes": "تحسينات وإصلاحات في شاشة البيع",
        "key_id": "update-2026",
        "package_path": "C:/updates/PharmaDesk-Update-0.2.0.zip",
        "package_name": "PharmaDesk-Update-0.2.0.zip",
        "package_size": 2 * 1024 * 1024,
        "package_sha256": "a" * 64,
        "file_count": 3,
        "total_bytes": 5 * 1024,
        "is_same_version": False,
    }
    values.update(overrides)
    return AppUpdatePreview(**values)  # type: ignore[arg-type]


def _labels(widget: object) -> list[QLabel]:
    return list(widget.findChildren(QLabel))  # type: ignore[attr-defined]


# ----------------------------------------------------------------- settings card
def test_settings_about_card_shows_version_and_admin_update_button(
    qtbot: object, container: AppContainer, admin: object
) -> None:
    del admin
    page = SettingsPage(container)
    assert hasattr(qtbot, "addWidget")
    qtbot.addWidget(page)  # type: ignore[attr-defined]

    assert page.current_version_label.text() == (
        f"إصدار البرنامج الحالي: {APP_VERSION}"
    )
    assert page.update_button.text() == "تحديث البرنامج من ملف ZIP"
    assert not page.update_button.isHidden()
    assert page.update_button.isEnabled()
    assert page.update_status_label.text() == (
        "لم يتم بدء أي تحديث للبرنامج في هذه الجلسة."
    )

    texts = [label.text() for label in _labels(page)]
    assert any("حول البرنامج وتحديث النظام" in text for text in texts)
    note = next(text for text in texts if "التحديث اليدوي الآمن" in text)
    assert "Ed25519" in note
    assert "SHA-256" in note
    assert "backups" in note
    assert "ProgramData" in note
    assert "تُستعاد ملفات النسخة السابقة تلقائيًا" in note


@pytest.mark.parametrize("role_code", ["PHARMACIST", "CASHIER"])
def test_settings_update_button_hidden_and_disabled_for_non_admin(
    qtbot: object,
    container: AppContainer,
    admin: object,
    monkeypatch: pytest.MonkeyPatch,
    role_code: str,
) -> None:
    app = _app(container)
    worker = user_with_role(
        app,
        _actor(admin),
        username=f"update-{role_code.lower()}",
        role_code=role_code,
    )
    app.actor = worker
    monkeypatch.setattr(settings_module, "UpdatePreviewDialog", _FakeUpdateDialog)
    _FakeUpdateDialog.instances.clear()
    opened: list[tuple[object, ...]] = []
    monkeypatch.setattr(
        settings_module.QFileDialog,
        "getOpenFileName",
        lambda *args, **kwargs: opened.append((args, kwargs)) or ("", ""),
    )

    page = SettingsPage(app)
    qtbot.addWidget(page)  # type: ignore[attr-defined]
    assert page.update_button.isHidden()
    assert not page.update_button.isEnabled()
    assert page.current_version_label.text() == (
        f"إصدار البرنامج الحالي: {APP_VERSION}"
    )

    # Even calling the handler directly is blocked for non-admin actors.
    page._choose_update_zip()
    assert opened == []
    assert _FakeUpdateDialog.instances == []


def test_settings_choose_update_zip_cancelled_does_nothing(
    qtbot: object,
    container: AppContainer,
    admin: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    del admin
    monkeypatch.setattr(
        settings_module.QFileDialog,
        "getOpenFileName",
        lambda *args, **kwargs: ("", "حزمة تحديث PharmaDesk (*.zip)"),
    )
    selected: list[Path] = []
    monkeypatch.setattr(
        SettingsPage,
        "preview_update_file",
        lambda self, path: selected.append(Path(path)) or None,
    )
    page = SettingsPage(container)
    qtbot.addWidget(page)  # type: ignore[attr-defined]
    page._choose_update_zip()
    assert selected == []

    target = Path("C:/updates/PharmaDesk-Update-0.2.0.zip")
    monkeypatch.setattr(
        settings_module.QFileDialog,
        "getOpenFileName",
        lambda *args, **kwargs: (str(target), "حزمة تحديث PharmaDesk (*.zip)"),
    )
    page._choose_update_zip()
    assert selected == [target]


# ------------------------------------------------------------ preview dialog
def test_update_preview_dialog_shows_versions_notes_and_confirm_button(
    qtbot: object,
) -> None:
    preview = _preview()
    dialog = UpdatePreviewDialog(preview)
    qtbot.addWidget(dialog)  # type: ignore[attr-defined]

    assert dialog.windowTitle() == "تحديث البرنامج — الإصدار 0.2.0"
    assert dialog.current_version_label.text() == "0.1.0"
    assert dialog.new_version_label.text() == "0.2.0"
    assert dialog.release_date_label.text() == "2026-12-29"
    assert dialog.release_notes_label.text() == preview.release_notes
    assert preview.package_name in dialog.package_label.text()
    assert "2.0 ميجابايت" in dialog.package_label.text()
    assert "3 ملف" in dialog.files_label.text()
    assert "5.0 كيلوبايت" in dialog.files_label.text()
    assert dialog.key_label.text() == "update-2026"
    backup_text = dialog.backup_note_label.text()
    assert "pre-update-" in backup_text
    assert "ProgramData" in backup_text
    assert "Ed25519" in backup_text
    assert "SHA-256" in backup_text
    assert "تُستعاد" in backup_text
    assert not any(
        label.objectName() == "WarningText" for label in _labels(dialog)
    )

    ok_button = dialog.buttons.button(QDialogButtonBox.StandardButton.Ok)
    cancel_button = dialog.buttons.button(QDialogButtonBox.StandardButton.Cancel)
    assert ok_button.text() == "تأكيد التحديث الآن"
    assert cancel_button.text() == "إلغاء"
    assert dialog.confirm_requested is False

    cancel_button.click()
    assert dialog.confirm_requested is False
    assert dialog.result() == int(QDialog.DialogCode.Rejected)


def test_update_preview_dialog_accept_marks_confirmation(qtbot: object) -> None:
    dialog = UpdatePreviewDialog(_preview())
    qtbot.addWidget(dialog)  # type: ignore[attr-defined]
    ok_button = dialog.buttons.button(QDialogButtonBox.StandardButton.Ok)
    ok_button.click()
    assert dialog.confirm_requested is True
    assert dialog.result() == int(QDialog.DialogCode.Accepted)


def test_update_preview_dialog_shows_same_version_warning_and_empty_notes(
    qtbot: object,
) -> None:
    dialog = UpdatePreviewDialog(
        _preview(
            new_version="0.1.0",
            release_notes="",
            is_same_version=True,
            package_size=512,
        )
    )
    qtbot.addWidget(dialog)  # type: ignore[attr-defined]

    warnings = [
        label for label in _labels(dialog) if label.objectName() == "WarningText"
    ]
    assert len(warnings) == 1
    warning_text = warnings[0].text()
    assert "نفس إصدار البرنامج الحالي" in warning_text
    assert "سيُعاد تثبيت ملفاته" in warning_text
    assert dialog.release_notes_label.text() == "لا توجد ملاحظات إصدار."
    assert "512 بايت" in dialog.package_label.text()


# ---------------------------------------------------------- settings flow
def test_preview_update_file_cancel_keeps_page_untouched(
    qtbot: object,
    container: AppContainer,
    admin: object,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_update_dialog: type[_FakeUpdateDialog],
) -> None:
    app = _app(container)
    launcher = _FakeLauncher()
    service, _install = _install_service(app, tmp_path, launcher=launcher)
    package = signed_update_package(
        tmp_path / "updates" / "PharmaDesk-Update-0.2.0.zip",
        version="0.2.0",
        release_date="2026-12-29",
        release_notes="ملاحظات الإصدار التجريبي",
    )
    dialogs = _capture_errors(monkeypatch)
    fake_update_dialog.exec_result = 0
    page = SettingsPage(app)
    qtbot.addWidget(page)  # type: ignore[attr-defined]
    launched: list[bool] = []
    page.update_launched.connect(lambda: launched.append(True))

    preview = page.preview_update_file(package)
    assert preview is not None
    assert preview.new_version == "0.2.0"
    assert preview.current_version == APP_VERSION
    assert len(fake_update_dialog.instances) == 1
    shown = fake_update_dialog.instances[0]
    assert shown.preview == preview
    assert shown.parent is page
    assert shown.exec_calls == 1
    assert shown.confirm_requested is False
    assert launched == []
    assert dialogs.errors == []
    assert launcher.calls == []
    assert not list(app.paths.backups.glob(f"{PRE_UPDATE_BACKUP_PREFIX}*"))
    assert page.update_status_label.text() == (
        "لم يتم بدء أي تحديث للبرنامج في هذه الجلسة."
    )
    assert service.app_version == APP_VERSION


def test_preview_update_file_confirm_applies_and_emits_update_launched(
    qtbot: object,
    container: AppContainer,
    admin: object,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_update_dialog: type[_FakeUpdateDialog],
) -> None:
    app = _app(container)
    launcher = _FakeLauncher()
    service, install = _install_service(app, tmp_path, launcher=launcher)
    package = signed_update_package(
        tmp_path / "updates" / "PharmaDesk-Update-0.2.0.zip",
        version="0.2.0",
        release_date="2026-12-29",
        release_notes="إصلاحات مهمة",
    )
    dialogs = _capture_errors(monkeypatch)
    fake_update_dialog.exec_result = 1
    fake_update_dialog.confirm_on_exec = True
    page = SettingsPage(app)
    qtbot.addWidget(page)  # type: ignore[attr-defined]
    launched: list[bool] = []
    page.update_launched.connect(lambda: launched.append(True))

    preview = page.preview_update_file(package)
    assert preview is not None
    assert len(fake_update_dialog.instances) == 1
    shown = fake_update_dialog.instances[0]
    assert shown.preview == preview
    assert shown.parent is page
    assert shown.exec_calls == 1
    assert shown.confirm_requested is True

    assert dialogs.errors == []
    assert launched == [True]
    assert len(launcher.calls) == 1
    helper, args, working_dir = launcher.calls[0]
    assert helper.name == "PharmaDeskUpdater.exe"
    assert working_dir.name.startswith("update-0.2.0-")
    assert helper.parent == working_dir
    assert Path(args[1]).parent == working_dir
    assert "--sha256" in args and preview.package_sha256 in args
    assert "--version" in args and "0.2.0" in args
    assert "--install-dir" in args and str(install) in args

    backups = list(app.paths.backups.glob(f"{PRE_UPDATE_BACKUP_PREFIX}0.2.0-*.db"))
    assert len(backups) == 1
    status = page.update_status_label.text()
    assert "تم إنشاء النسخة الاحتياطية" in status
    assert backups[0].name in status
    assert "0.2.0" in status
    assert "سيُغلق البرنامج الآن" in status
    assert service.app_version == APP_VERSION


def test_preview_update_file_apply_failure_keeps_window_open_and_shows_error(
    qtbot: object,
    container: AppContainer,
    admin: object,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_update_dialog: type[_FakeUpdateDialog],
) -> None:
    app = _app(container)
    launcher = _FakeLauncher(error=OSError("UAC cancelled"))
    _install_service(app, tmp_path, launcher=launcher)
    package = signed_update_package(tmp_path / "pkg.zip", version="0.2.0")
    dialogs = _capture_errors(monkeypatch)
    fake_update_dialog.exec_result = 1
    fake_update_dialog.confirm_on_exec = True
    page = SettingsPage(app)
    qtbot.addWidget(page)  # type: ignore[attr-defined]
    launched: list[bool] = []
    page.update_launched.connect(lambda: launched.append(True))

    result = page.preview_update_file(package)
    assert result is None
    assert launched == []
    assert len(dialogs.errors) == 1
    error = dialogs.errors[0]
    assert isinstance(error, UpdateLaunchError)
    assert "تعذر بدء أداة التحديث بصلاحيات المسؤول" in str(error)
    assert "UAC cancelled" in str(error)
    assert "لم تُستبدل ملفات البرنامج" in str(error)
    assert page.update_status_label.text() == (
        "لم يتم بدء أي تحديث للبرنامج في هذه الجلسة."
    )
    assert len(launcher.calls) == 1


def test_preview_update_file_invalid_package_shows_error_without_dialog(
    qtbot: object,
    container: AppContainer,
    admin: object,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_update_dialog: type[_FakeUpdateDialog],
) -> None:
    app = _app(container)
    _install_service(app, tmp_path)
    invalid = signed_update_package(
        tmp_path / "tampered.zip",
        seed=bytes(range(1, 33)),
    )
    dialogs = _capture_errors(monkeypatch)
    page = SettingsPage(app)
    qtbot.addWidget(page)  # type: ignore[attr-defined]

    result = page.preview_update_file(invalid)
    assert result is None
    assert fake_update_dialog.instances == []
    assert len(dialogs.errors) == 1
    assert "توقيع" in str(dialogs.errors[0])
    assert page.update_status_label.text() == (
        "لم يتم بدء أي تحديث للبرنامج في هذه الجلسة."
    )


# ------------------------------------------------------------- main window
def test_main_window_closes_cleanly_when_settings_requests_update(
    qtbot: object,
    container: AppContainer,
    admin: object,
) -> None:
    app = _app(container)
    actor = _actor(admin)
    app.settings.update(actor, {"catalog.auto_check_enabled": False})
    window = MainWindow(app)
    qtbot.addWidget(window)  # type: ignore[attr-defined]
    closed: list[bool] = []
    logged_out: list[bool] = []
    window.closed.connect(lambda: closed.append(True))
    window.logout_requested.connect(lambda: logged_out.append(True))

    window.open_page("settings")
    page = window.current_page()
    assert isinstance(page, SettingsPage)
    window.show()
    assert window.isVisible()

    page.update_launched.emit()

    assert window.isVisible() is False
    assert closed == [True]
    assert logged_out == []
    assert window.statusBar().currentMessage() == "جارٍ تحديث البرنامج..."


def test_main_window_update_launch_does_not_emit_logout(
    qtbot: object,
    container: AppContainer,
    admin: object,
) -> None:
    app = _app(container)
    actor = _actor(admin)
    app.settings.update(actor, {"catalog.auto_check_enabled": False})
    window = MainWindow(app)
    qtbot.addWidget(window)  # type: ignore[attr-defined]
    closed: list[bool] = []
    logged_out: list[bool] = []
    window.closed.connect(lambda: closed.append(True))
    window.logout_requested.connect(lambda: logged_out.append(True))

    window._on_update_launched()
    assert closed == [True]
    assert logged_out == []


def test_update_service_not_accessible_to_non_admin_via_page(
    qtbot: object,
    container: AppContainer,
    admin: object,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_update_dialog: type[_FakeUpdateDialog],
) -> None:
    app = _app(container)
    worker = cashier(app, _actor(admin))
    app.actor = worker
    _install_service(app, tmp_path)
    package = signed_update_package(tmp_path / "pkg.zip")
    dialogs = _capture_errors(monkeypatch)
    page = SettingsPage(app)
    qtbot.addWidget(page)  # type: ignore[attr-defined]

    result = page.preview_update_file(package)
    assert result is None
    assert fake_update_dialog.instances == []
    assert len(dialogs.errors) == 1
    assert isinstance(dialogs.errors[0], PermissionDeniedError)
    assert "لا تملك صلاحية" in str(dialogs.errors[0])
