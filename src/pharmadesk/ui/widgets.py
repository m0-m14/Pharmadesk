"""Reusable widgets, tables and user-facing error handling."""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence

from PySide6.QtCore import QDate, Qt
from PySide6.QtGui import QFont, QShowEvent
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDateEdit,
    QDialog,
    QDialogButtonBox,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from pharmadesk.application.errors import AppError
from pharmadesk.application.permissions import PermissionDeniedError
from pharmadesk.domain.errors import DomainError
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.ui.responsive import (
    apply_responsive_fields,
    apply_responsive_forms,
    apply_responsive_table,
    fit_dialog,
)

LOGGER = logging.getLogger("pharmadesk.ui")


def primary_button(text: str) -> QPushButton:
    button = QPushButton(text)
    button.setObjectName("PrimaryButton")
    return button


def danger_button(text: str) -> QPushButton:
    button = QPushButton(text)
    button.setObjectName("DangerButton")
    return button


def success_button(text: str) -> QPushButton:
    button = QPushButton(text)
    button.setObjectName("SuccessButton")
    return button


def ghost_button(text: str) -> QPushButton:
    button = QPushButton(text)
    button.setObjectName("GhostButton")
    return button


class Card(QFrame):
    """Rounded white panel with a vertical layout."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("Card")
        self.body = QVBoxLayout(self)
        self.body.setContentsMargins(16, 14, 16, 14)
        self.body.setSpacing(10)


class PageHeader(QWidget):
    def __init__(self, title: str, subtitle: str = "", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        text_layout = QVBoxLayout()
        text_layout.setSpacing(2)
        self.title = QLabel(title)
        self.title.setObjectName("PageTitle")
        self.subtitle = QLabel(subtitle)
        self.subtitle.setObjectName("PageSubtitle")
        self.subtitle.setVisible(bool(subtitle))
        text_layout.addWidget(self.title)
        text_layout.addWidget(self.subtitle)
        layout.addLayout(text_layout)
        layout.addStretch(1)
        self.action_bar = QHBoxLayout()
        self.action_bar.setSpacing(8)
        layout.addLayout(self.action_bar)

    def add_action(self, button: QWidget) -> None:
        self.action_bar.addWidget(button)


class StatCard(QFrame):
    def __init__(self, title: str, value: str = "—", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("Card")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(4)
        self.title = QLabel(title)
        self.title.setObjectName("StatTitle")
        self.value = QLabel(value)
        self.value.setObjectName("StatValue")
        layout.addWidget(self.title)
        layout.addWidget(self.value)

    def set_value(self, value: str, color: str = "") -> None:
        self.value.setText(value)
        self.value.setStyleSheet(f"color: {color};" if color else "")


class SectionTitle(QLabel):
    def __init__(self, text: str, parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        self.setObjectName("SectionTitle")


class MoneyEdit(QLineEdit):
    """Text entry that keeps exact decimal money without binary floats."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setPlaceholderText("0.00")

    def set_money(self, value: Money) -> None:
        self.setText(f"{value.amount:.2f}")

    def money(self) -> Money:
        from pharmadesk.ui.formatting import parse_money

        return parse_money(self.text())


class QuantityEdit(QLineEdit):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setPlaceholderText("0")

    def set_quantity(self, value: Quantity) -> None:
        from pharmadesk.ui.formatting import qty_text

        self.setText(qty_text(value))

    def quantity(self) -> Quantity:
        from pharmadesk.ui.formatting import parse_quantity

        return parse_quantity(self.text())


class IsoDateEdit(QDateEdit):
    """QDateEdit that reads and writes ISO-8601 text."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setCalendarPopup(True)
        self.setDisplayFormat("yyyy-MM-dd")
        self.setDate(QDate.currentDate())

    def iso(self) -> str:
        return self.date().toString("yyyy-MM-dd")

    def set_iso(self, value: str | None) -> None:
        if value:
            parsed = QDate.fromString(value[:10], "yyyy-MM-dd")
            if parsed.isValid():
                self.setDate(parsed)


class FormDialog(QDialog):
    """Base modal dialog with an Arabic title and accept/cancel buttons."""

    def __init__(self, title: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setModal(True)
        self.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
        self.root = QVBoxLayout(self)
        self.root.setContentsMargins(18, 16, 18, 16)
        self.root.setSpacing(12)
        self.heading = QLabel(title)
        self.heading.setObjectName("SectionTitle")
        self.heading.setWordWrap(True)
        self.root.addWidget(self.heading)

        # Long forms scroll; short ones keep their natural size.  The form_host
        # API is unchanged so existing dialogs keep adding fields to it.
        self.form_content = QWidget()
        self.form_host = QVBoxLayout(self.form_content)
        self.form_host.setContentsMargins(0, 0, 0, 0)
        self.form_scroll = QScrollArea()
        self.form_scroll.setWidgetResizable(True)
        self.form_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.form_scroll.setWidget(self.form_content)
        self.root.addWidget(self.form_scroll, 1)

        self.buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setText("حفظ")
        self.buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("إلغاء")
        policy = self.buttons.sizePolicy()
        policy.setHorizontalPolicy(QSizePolicy.Policy.Expanding)
        policy.setVerticalPolicy(QSizePolicy.Policy.Fixed)
        self.buttons.setSizePolicy(policy)
        self.buttons.accepted.connect(self.on_accept)
        self.buttons.rejected.connect(self.reject)
        self.root.addWidget(self.buttons)
        self._responsive_fitted = False

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        if self._responsive_fitted:
            return
        apply_responsive_fields(self)
        apply_responsive_forms(self)
        fit_dialog(self)
        self._responsive_fitted = True

    def on_accept(self) -> None:
        self.accept()


def configure_table(
    table: QTableWidget,
    headers: Sequence[str],
    *,
    stretch: Sequence[int] | None = None,
) -> None:
    table.setColumnCount(len(headers))
    table.setHorizontalHeaderLabels(list(headers))
    table.verticalHeader().setVisible(False)
    table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
    table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    table.setAlternatingRowColors(True)
    table.setShowGrid(False)
    table.setWordWrap(False)
    apply_responsive_table(table, min_height=None)
    table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
    if stretch is not None:
        for index in range(len(headers)):
            mode = (
                QHeaderView.ResizeMode.Stretch
                if index in stretch
                else QHeaderView.ResizeMode.ResizeToContents
            )
            table.horizontalHeader().setSectionResizeMode(index, mode)


class SortableItem(QTableWidgetItem):
    """Table item whose sort key can differ from its displayed text."""

    def __init__(self, text: str, sort_key: object = None) -> None:
        super().__init__(text)
        self._sort_key = sort_key

    def __lt__(self, other: QTableWidgetItem) -> bool:
        if (
            isinstance(other, SortableItem)
            and self._sort_key is not None
            and other._sort_key is not None
        ):
            try:
                return bool(self._sort_key < other._sort_key)  # type: ignore[operator]
            except TypeError:
                pass
        return super().__lt__(other)


def fill_table(
    table: QTableWidget,
    rows: Sequence[Sequence[object]],
    *,
    row_ids: Sequence[int] | None = None,
    sort_keys: Sequence[Sequence[object]] | None = None,
) -> None:
    table.setRowCount(0)
    for row_index, row in enumerate(rows):
        table.insertRow(row_index)
        for column, value in enumerate(row):
            key = None
            if sort_keys is not None and row_index < len(sort_keys):
                key = sort_keys[row_index][column]
            item = SortableItem("" if value is None else str(value), key)
            item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            if row_ids is not None:
                item.setData(Qt.ItemDataRole.UserRole, row_ids[row_index])
            table.setItem(row_index, column, item)


def select_table_row(table: QTableWidget, row: int) -> None:
    """Select a whole row programmatically.

    ``QTableWidget.selectRow`` is a silent no-op under a right-to-left layout
    direction (Qt 6.12), and this application is always RTL.  Setting the
    current cell moves the current index and, because every table is built with
    row selection behaviour, selects the full row.
    """
    if 0 <= row < table.rowCount():
        table.setCurrentCell(row, 0)


def _active_row(table: QTableWidget) -> int | None:
    row = table.currentRow()
    if row >= 0:
        return row
    model = table.selectionModel()
    if model is not None:
        rows = model.selectedRows()
        if rows:
            return rows[0].row()
    return None


def selected_id(table: QTableWidget) -> int | None:
    row = _active_row(table)
    if row is None:
        return None
    item = table.item(row, 0)
    if item is None:
        return None
    value = item.data(Qt.ItemDataRole.UserRole)
    return int(value) if value is not None else None


def selected_row(table: QTableWidget) -> int | None:
    return _active_row(table)


def show_exception(parent: QWidget | None, exc: BaseException) -> None:
    if isinstance(exc, (AppError, PermissionDeniedError, DomainError, ValueError)):
        message = str(exc)
    else:
        LOGGER.exception("unexpected UI error", exc_info=exc)
        message = "حدث خطأ غير متوقع. تفاصيل الخطأ مسجلة في ملف السجل."
    QMessageBox.critical(parent, "تعذر تنفيذ العملية", message)


def attempt(parent: QWidget | None, action: Callable[[], object]) -> bool:
    try:
        action()
    except Exception as exc:
        show_exception(parent, exc)
        return False
    return True


def attempt_value[T](parent: QWidget | None, action: Callable[[], T]) -> tuple[bool, T | None]:
    try:
        return True, action()
    except Exception as exc:
        show_exception(parent, exc)
        return False, None


def confirm(parent: QWidget | None, title: str, text: str) -> bool:
    answer = QMessageBox.question(
        parent,
        title,
        text,
        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        QMessageBox.StandardButton.No,
    )
    return answer == QMessageBox.StandardButton.Yes


def info(parent: QWidget | None, title: str, text: str) -> None:
    QMessageBox.information(parent, title, text)


def warning(parent: QWidget | None, title: str, text: str) -> None:
    QMessageBox.warning(parent, title, text)


def bold_font(size: int = 12) -> QFont:
    font = QFont("Segoe UI")
    font.setPointSize(size)
    font.setBold(True)
    return font


__all__ = [
    "Card",
    "FormDialog",
    "IsoDateEdit",
    "MoneyEdit",
    "PageHeader",
    "QuantityEdit",
    "SectionTitle",
    "SortableItem",
    "StatCard",
    "attempt",
    "attempt_value",
    "bold_font",
    "configure_table",
    "confirm",
    "danger_button",
    "fill_table",
    "ghost_button",
    "info",
    "primary_button",
    "select_table_row",
    "selected_id",
    "selected_row",
    "show_exception",
    "success_button",
    "warning",
]
