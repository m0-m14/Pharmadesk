"""Unified responsive sizing helpers for all PharmaDesk windows.

The helpers clamp dialogs to the *available* desktop (logical pixels, so high
DPI settings are handled by Qt) and keep form fields/tables elastic.  They never
change business data or validation logic.
"""

from __future__ import annotations

from PySide6.QtCore import QRect, QSize, Qt
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDateEdit,
    QDialog,
    QDoubleSpinBox,
    QFormLayout,
    QFrame,
    QLineEdit,
    QPlainTextEdit,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QTableWidget,
    QTextEdit,
    QWidget,
)

_FALLBACK_DESKTOP = QSize(1366, 768)
_MIN_DIALOG = QSize(360, 260)


def available_geometry() -> QRect:
    """Return the usable desktop rect (logical pixels, DPI aware)."""
    screen = QGuiApplication.primaryScreen()
    if screen is None:  # offscreen fallback
        return QRect(  # type: ignore[unreachable]
            0, 0, _FALLBACK_DESKTOP.width(), _FALLBACK_DESKTOP.height()
        )
    return screen.availableGeometry()


def responsive_size(preferred: QSize, minimum: QSize, ratio: float = 0.92) -> tuple[QSize, QSize]:
    """Clamp preferred/minimum sizes to the current screen.

    Returns ``(effective_minimum, target_size)``.  The ratio leaves room for
    taskbars and window decorations; the minimum is clamped too so a dialog can
    never be larger than the usable desktop at 100%, 125% or 150% DPI.
    """
    available = available_geometry().size()
    max_width = max(_MIN_DIALOG.width(), int(available.width() * ratio))
    max_height = max(_MIN_DIALOG.height(), int(available.height() * ratio))
    effective_min = QSize(
        max(_MIN_DIALOG.width(), min(minimum.width(), max_width)),
        max(_MIN_DIALOG.height(), min(minimum.height(), max_height)),
    )
    target = QSize(
        max(effective_min.width(), min(preferred.width(), max_width)),
        max(effective_min.height(), min(preferred.height(), max_height)),
    )
    return effective_min, target


def fit_dialog(
    dialog: QDialog,
    *,
    preferred: QSize | None = None,
    minimum: QSize | None = None,
    ratio: float = 0.92,
) -> None:
    """Resize and centre ``dialog`` inside the usable desktop."""
    hint = dialog.sizeHint()
    current = dialog.size()
    pref = preferred or QSize(
        max(current.width(), hint.width(), 320), max(current.height(), hint.height(), 240)
    )
    explicit_min = dialog.minimumSize()
    minimum_hint = minimum or QSize(
        max(explicit_min.width(), dialog.minimumSizeHint().width()),
        max(explicit_min.height(), dialog.minimumSizeHint().height()),
    )
    effective_min, target = responsive_size(pref, minimum_hint, ratio)
    dialog.setMinimumSize(effective_min)
    dialog.resize(target)
    geometry = available_geometry()
    dialog.move(
        geometry.x() + max(0, (geometry.width() - target.width()) // 2),
        geometry.y() + max(0, (geometry.height() - target.height()) // 2),
    )


def set_expanding(widget: QWidget, *, vertical: bool = False) -> None:
    """Let a widget grow horizontally (and optionally vertically)."""
    policy = widget.sizePolicy()
    policy.setHorizontalPolicy(QSizePolicy.Policy.Expanding)
    policy.setVerticalPolicy(QSizePolicy.Policy.Expanding if vertical else QSizePolicy.Policy.Fixed)
    widget.setSizePolicy(policy)


def apply_responsive_fields(widget: QWidget) -> None:
    """Make standard input fields track the width of their parent form."""
    field_types = (
        QLineEdit,
        QComboBox,
        QDateEdit,
        QSpinBox,
        QDoubleSpinBox,
        QTextEdit,
        QPlainTextEdit,
    )
    for field_type in field_types:
        for field in widget.findChildren(field_type):
            set_expanding(field)


def apply_responsive_forms(widget: QWidget) -> None:
    """Let Qt form layouts grow their fields instead of clipping them."""
    for form in widget.findChildren(QFormLayout):
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)


def apply_responsive_table(
    table: QTableWidget,
    *,
    min_height: int | None = 120,
    max_height: int | None = None,
) -> None:
    """Enable elastic sizing and pixel-wise scrolling for a table widget."""
    policy = table.sizePolicy()
    policy.setHorizontalPolicy(QSizePolicy.Policy.Expanding)
    policy.setVerticalPolicy(QSizePolicy.Policy.Expanding)
    table.setSizePolicy(policy)
    table.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
    table.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
    table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
    table.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
    if min_height is not None:
        table.setMinimumHeight(min_height)
    if max_height is not None:
        table.setMaximumHeight(max_height)


def scrollable(widget: QWidget) -> QScrollArea:
    """Wrap ``widget`` in a resizable, frameless vertical scroll area."""
    area = QScrollArea()
    area.setWidgetResizable(True)
    area.setFrameShape(QFrame.Shape.NoFrame)
    area.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
    area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
    area.setWidget(widget)
    area.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
    return area


__all__ = [
    "apply_responsive_fields",
    "apply_responsive_forms",
    "apply_responsive_table",
    "available_geometry",
    "fit_dialog",
    "responsive_size",
    "scrollable",
    "set_expanding",
]
