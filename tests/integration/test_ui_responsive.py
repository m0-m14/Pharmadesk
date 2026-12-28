"""Responsive UI regression tests for all dialogs and shared widgets."""

from __future__ import annotations

from typing import cast

import pytest
from PySide6.QtCore import QRect, QSize, Qt
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFormLayout,
    QLineEdit,
    QScrollArea,
    QSizePolicy,
    QTableWidget,
)

from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.ui import responsive
from pharmadesk.ui.login import LoginDialog
from pharmadesk.ui.widgets import FormDialog, configure_table

DESKTOPS = (
    (1366, 768, 100),
    (1920, 1080, 100),
    (1366, 768, 125),
    (1920, 1080, 150),
)


def _logical(width: int, height: int, dpi: int) -> tuple[int, int]:
    # Qt reports logical pixels; DPI scaling reduces usable logical space.
    return int(width * 100 / dpi), int(height * 100 / dpi)


@pytest.mark.parametrize("width,height,dpi", DESKTOPS)
def test_responsive_size_clamps_every_desktop(width: int, height: int, dpi: int) -> None:
    available = QSize(*_logical(width, height, dpi))
    responsive.available_geometry = lambda: QRect(0, 0, available.width(), available.height())
    minimum, target = responsive.responsive_size(QSize(940, 650), QSize(820, 400))
    assert minimum.width() <= available.width()
    assert minimum.height() <= available.height()
    assert target.width() <= available.width()
    assert target.height() <= available.height()
    assert target.width() >= minimum.width()
    assert target.height() >= minimum.height()


def test_form_dialog_uses_scroll_and_wrapped_fields(
    qtbot: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    available = QSize(1092, 614)  # 1366x768 at 125%
    monkeypatch.setattr(
        responsive, "available_geometry", lambda: QRect(0, 0, available.width(), available.height())
    )

    dialog = FormDialog("اختبار النموذج")
    assert hasattr(qtbot, "addWidget")
    qtbot.addWidget(cast(QDialog, dialog))  # type: ignore[arg-type]
    form = QFormLayout()
    for index in range(12):
        form.addRow(f"الحقل {index}", QLineEdit())
    dialog.form_host.addLayout(form)

    scroll = dialog.findChild(QScrollArea)
    assert scroll is not None
    assert scroll.widgetResizable()
    dialog.show()
    assert dialog.width() <= available.width()
    assert dialog.height() <= available.height()

    fields = dialog.findChildren(QLineEdit)
    assert fields
    assert all(
        field.sizePolicy().horizontalPolicy() == QSizePolicy.Policy.Expanding for field in fields
    )


def test_login_dialog_fits_small_logical_desktop(
    qtbot: object, container: AppContainer, monkeypatch: pytest.MonkeyPatch
) -> None:
    available = QSize(910, 512)  # 1366x768 at 150%
    monkeypatch.setattr(
        responsive, "available_geometry", lambda: QRect(0, 0, available.width(), available.height())
    )
    dialog = LoginDialog(container)
    qtbot.addWidget(cast(QDialog, dialog))  # type: ignore[arg-type]
    dialog.show()
    assert dialog.width() <= available.width()
    assert dialog.height() <= available.height()
    assert dialog.layoutDirection() == Qt.LayoutDirection.RightToLeft


def test_configured_table_is_elastic(qtbot: object) -> None:
    table = QTableWidget()
    qtbot.addWidget(table)  # type: ignore[attr-defined]
    configure_table(table, ["أ", "ب"], stretch=(0,))
    policy = table.sizePolicy()
    assert policy.horizontalPolicy() == QSizePolicy.Policy.Expanding
    assert policy.verticalPolicy() == QSizePolicy.Policy.Expanding
    assert table.horizontalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAsNeeded
    assert table.verticalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAsNeeded


def test_dialog_wrapping_does_not_drop_buttons(qtbot: object) -> None:
    dialog = FormDialog("أزرار")
    qtbot.addWidget(cast(QDialog, dialog))  # type: ignore[arg-type]
    assert dialog.buttons is not None
    assert dialog.root.count() >= 2
    assert any(
        isinstance(dialog.root.itemAt(i).widget(), QScrollArea) for i in range(dialog.root.count())
    )
    assert QApplication.instance() is not None
