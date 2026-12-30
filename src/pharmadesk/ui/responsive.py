"""Unified responsive sizing helpers for all PharmaDesk windows.

The helpers clamp dialogs to the *available* desktop (logical pixels, so high
DPI settings are handled by Qt) and keep form fields/tables elastic.  They never
change business data or validation logic.
"""

from __future__ import annotations

from PySide6.QtCore import QEvent, QMargins, QObject, QRect, QSize, Qt
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDateEdit,
    QDialog,
    QDoubleSpinBox,
    QFormLayout,
    QFrame,
    QLabel,
    QLayout,
    QLayoutItem,
    QLineEdit,
    QPlainTextEdit,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QSplitter,
    QTableWidget,
    QTextEdit,
    QWidget,
)

_FALLBACK_DESKTOP = QSize(1366, 768)
_MIN_DIALOG = QSize(360, 260)


def configure_high_dpi() -> bool:
    """Enable fractional High-DPI scaling before any QApplication exists.

    ``PassThrough`` keeps 125%/150%/175% Windows scaling instead of rounding the
    scale factor to 1x or 2x, so Qt reports logical pixels that match the real
    usable desktop.  The call must happen before ``QApplication`` creation; it
    is idempotent and silently returns ``False`` if the application already
    exists or the running Qt build does not expose the hook.
    """
    if QGuiApplication.instance() is not None:
        return False
    setter = getattr(QGuiApplication, "setHighDpiScaleFactorRoundingPolicy", None)
    if setter is None:
        return False
    try:
        setter(Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
    except (RuntimeError, TypeError, ValueError):  # pragma: no cover - Qt build variant
        return False
    return True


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


class FlowLayout(QLayout):
    """Layout that places widgets in a row and wraps them onto new rows.

    It behaves like ``QHBoxLayout`` for toolbars while remaining bounded by the
    available width: buttons and filters keep their natural width and flow to a
    second line instead of being squeezed off-screen.  Expanding widgets (such
    as a search field) absorb the remaining space on their row.  Right-to-left
    layouts are respected by filling each row from the right edge.
    """

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        spacing: int = 8,
        margins: QMargins | None = None,
    ) -> None:
        super().__init__(parent)
        self._items: list[QLayoutItem] = []
        self._spacing = spacing
        self._flex_items: set[int] = set()
        self.setContentsMargins(margins if margins is not None else QMargins(0, 0, 0, 0))

    # QLayout API ---------------------------------------------------------
    def addItem(self, item: QLayoutItem) -> None:
        self._items.append(item)

    def count(self) -> int:
        return len(self._items)

    def itemAt(self, index: int) -> QLayoutItem | None:
        if 0 <= index < len(self._items):
            return self._items[index]
        return None

    def takeAt(self, index: int) -> QLayoutItem | None:
        if 0 <= index < len(self._items):
            self._flex_items = {
                value - 1 if value > index else value
                for value in self._flex_items
                if value != index
            }
            return self._items.pop(index)
        return None

    def expandingDirections(self) -> Qt.Orientation:
        return Qt.Orientation(0)

    def hasHeightForWidth(self) -> bool:
        return True

    def heightForWidth(self, width: int) -> int:
        return self._layout(QRect(0, 0, width, 0), apply=False)

    def sizeHint(self) -> QSize:
        width = 0
        height = 0
        margins = self.contentsMargins()
        visible = 0
        for index, item in enumerate(self._items):
            if item.isEmpty() or index in self._flex_items:
                continue
            hint = item.sizeHint()
            width += max(0, hint.width())
            height = max(height, hint.height())
            visible += 1
        if visible > 1:
            width += self._spacing * (visible - 1)
        return QSize(
            width + margins.left() + margins.right(),
            height + margins.top() + margins.bottom(),
        )

    def minimumSize(self) -> QSize:
        width = 0
        height = 0
        margins = self.contentsMargins()
        for index, item in enumerate(self._items):
            if index in self._flex_items:
                continue
            minimum = item.minimumSize()
            width = max(width, minimum.width())
            height = max(height, minimum.height())
        return QSize(
            width + margins.left() + margins.right(),
            height + margins.top() + margins.bottom(),
        )

    def setGeometry(self, rect: QRect) -> None:
        super().setGeometry(rect)
        self._layout(rect, apply=True)

    # Convenience helpers matching QBoxLayout -----------------------------
    def addWidget(self, widget: QWidget, stretch: int = 0) -> None:
        del stretch
        self.addChildWidget(widget)
        self.addItem(_FlowWidgetItem(widget))

    def addStretch(self, stretch: int = 0) -> None:
        del stretch
        self._items.append(_FlowFlexItem())
        self._flex_items.add(len(self._items) - 1)

    def addSpacing(self, size: int) -> None:
        self.addItem(_FlowSpacerItem(size))

    def addLayout(self, layout: QLayout, stretch: int = 0) -> None:
        del stretch
        if isinstance(layout, FlowLayout):
            for item in list(layout._items):
                if isinstance(item, _FlowWidgetItem):
                    parent_layout = item.widget()
                    if parent_layout is not None:
                        self.addWidget(parent_layout)
            return
        for index in range(layout.count()):
            layout_item = layout.itemAt(index)
            widget = layout_item.widget() if layout_item is not None else None
            if widget is not None:
                self.addWidget(widget)

    def setSpacing(self, spacing: int) -> None:
        self._spacing = max(0, int(spacing))
        self.invalidate()

    def spacing(self) -> int:
        return self._spacing

    def clear(self) -> None:
        while self._items:
            item = self._items.pop()
            widget = item.widget()
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()
        self._flex_items.clear()

    # Internal layout algorithm ------------------------------------------
    def _is_rtl(self) -> bool:
        parent = self.parentWidget()
        direction = (
            parent.layoutDirection() if parent is not None else Qt.LayoutDirection.LeftToRight
        )
        return direction == Qt.LayoutDirection.RightToLeft

    def _layout(self, rect: QRect, *, apply: bool) -> int:
        margins = self.contentsMargins()
        left = rect.left() + margins.left()
        top = rect.top() + margins.top()
        available = max(0, rect.width() - margins.left() - margins.right())
        spacing = self._spacing

        # Build logical rows (item index, assigned width, natural width).
        rows: list[list[tuple[int, int, int]]] = []
        current: list[tuple[int, int, int]] = []
        current_width = 0
        for index, item in enumerate(self._items):
            if index in self._flex_items:
                # A single flex spacer per row is enough; consecutive spacers
                # would only create empty gaps.
                if current and current[-1][0] not in self._flex_items:
                    current.append((index, 0, 0))
                continue
            if item.isEmpty():
                continue
            hint = item.sizeHint()
            minimum = item.minimumSize()
            natural = max(hint.width(), minimum.width())
            if available > 0:
                natural = min(natural, available)
            needed = natural + (spacing if current else 0)
            if current and current_width + needed > available:
                # Drop trailing flex spacers from a completed row.
                while current and current[-1][0] in self._flex_items:
                    current.pop()
                rows.append(current)
                current = []
                current_width = 0
                needed = natural
            current.append((index, natural, natural))
            current_width += needed
        while current and current[-1][0] in self._flex_items:
            current.pop()
        if current:
            rows.append(current)

        y = top
        total_height = 0
        rtl = self._is_rtl()
        for row in rows:
            real = [
                (item_index, width)
                for item_index, width, _nat in row
                if item_index not in self._flex_items
            ]
            fixed_width = sum(width for _i, width in real)
            gaps_without_flex = spacing * max(0, len(real) - 1)
            gaps_with_flex = spacing * max(0, len(row) - 1)
            extra = max(0, available - fixed_width - gaps_without_flex)
            expanding = [
                item_index
                for item_index, _width in real
                if (widget := self._items[item_index].widget()) is not None
                and widget.sizePolicy().horizontalPolicy()
                in (
                    QSizePolicy.Policy.Expanding,
                    QSizePolicy.Policy.MinimumExpanding,
                )
            ]
            has_flex = any(item_index in self._flex_items for item_index, _w, _n in row)
            added: dict[int, int] = {}
            flex_space = 0
            if expanding:
                if extra > 0:
                    share = extra // len(expanding)
                    remainder = extra - share * len(expanding)
                    for position, item_index in enumerate(expanding):
                        added[item_index] = share + (1 if position < remainder else 0)
            elif has_flex:
                # A visible flex spacer also occupies its own gap on both sides.
                remaining = available - fixed_width - gaps_with_flex
                flex_space = remaining if remaining > 0 else 0
            row_height = 0
            placements: list[tuple[int, int, int]] = []  # item_index, width, height
            for item_index, width, _nat in row:
                if item_index in self._flex_items:
                    if flex_space > 0:
                        placements.append((-1, flex_space, 0))
                        flex_space = 0
                    continue
                assigned = (
                    min(available, width + added.get(item_index, 0)) if available > 0 else width
                )
                item = self._items[item_index]
                widget = item.widget()
                item_height = item.sizeHint().height()
                if widget is not None and widget.hasHeightForWidth():
                    item_height = max(item_height, widget.heightForWidth(max(1, assigned)))
                placements.append((item_index, assigned, max(item_height, row_height)))
            if placements:
                row_height = max([row_height] + [h for _i, _w, h in placements])
            if apply:
                cursor = left + available if rtl else left
                for item_index, width, height in placements:
                    if item_index == -1:
                        if rtl:
                            cursor -= width + spacing
                        else:
                            cursor += width + spacing
                        continue
                    item = self._items[item_index]
                    widget = item.widget()
                    x = cursor - width if rtl else cursor
                    geometry = QRect(x, y, max(0, width), max(0, height))
                    if widget is not None:
                        widget.setGeometry(geometry)
                    else:
                        item.setGeometry(geometry)
                    cursor = x - spacing if rtl else x + width + spacing
            y += row_height + spacing
            total_height += row_height + spacing
        if rows:
            total_height -= spacing
        return max(0, total_height + margins.top() + margins.bottom())


class _FlowWidgetItem(QLayoutItem):
    def __init__(self, widget: QWidget) -> None:
        super().__init__()
        self._widget = widget

    def widget(self) -> QWidget | None:
        return self._widget

    def sizeHint(self) -> QSize:
        return self._widget.sizeHint()

    def minimumSize(self) -> QSize:
        return self._widget.minimumSizeHint().expandedTo(self._widget.minimumSize())

    def maximumSize(self) -> QSize:
        return self._widget.maximumSize()

    def hasHeightForWidth(self) -> bool:
        return self._widget.hasHeightForWidth()

    def heightForWidth(self, width: int) -> int:
        return self._widget.heightForWidth(width)

    def isEmpty(self) -> bool:
        return self._widget.isHidden()

    def setGeometry(self, rect: QRect) -> None:
        self._widget.setGeometry(rect)


class _FlowFlexItem(QLayoutItem):
    def sizeHint(self) -> QSize:
        return QSize(0, 0)

    def minimumSize(self) -> QSize:
        return QSize(0, 0)

    def maximumSize(self) -> QSize:
        return QSize(0, 0)

    def isEmpty(self) -> bool:
        return False

    def setGeometry(self, rect: QRect) -> None:
        del rect


class _FlowSpacerItem(QLayoutItem):
    def __init__(self, size: int) -> None:
        super().__init__()
        self._size = size

    def sizeHint(self) -> QSize:
        return QSize(self._size, 0)

    def minimumSize(self) -> QSize:
        return QSize(self._size, 0)

    def maximumSize(self) -> QSize:
        return QSize(self._size, 0)

    def isEmpty(self) -> bool:
        return self._size <= 0

    def setGeometry(self, rect: QRect) -> None:
        del rect


class FlowBar(QWidget):
    """A horizontal toolbar container whose widgets wrap onto extra rows.

    Public methods mirror ``QHBoxLayout`` (``addWidget``, ``addStretch``,
    ``addLayout``) so pages can use it as a drop-in responsive toolbar.  The
    container reports ``heightForWidth`` so vertical page layouts reserve enough
    height for all wrapped rows.
    """

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        spacing: int = 8,
        margins: QMargins | None = None,
    ) -> None:
        super().__init__(parent)
        self._flow = FlowLayout(self, spacing=spacing, margins=margins)
        policy = QSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        policy.setHeightForWidth(True)
        self.setSizePolicy(policy)

    def addWidget(self, widget: QWidget, stretch: int = 0) -> None:
        self._flow.addWidget(widget, stretch)

    def addStretch(self, stretch: int = 0) -> None:
        self._flow.addStretch(stretch)

    def addSpacing(self, size: int) -> None:
        self._flow.addSpacing(size)

    def addLayout(self, layout: QLayout, stretch: int = 0) -> None:
        self._flow.addLayout(layout, stretch)

    def setSpacing(self, spacing: int) -> None:
        self._flow.setSpacing(spacing)

    def flow_layout(self) -> FlowLayout:
        return self._flow

    def hasHeightForWidth(self) -> bool:
        return True

    def heightForWidth(self, width: int) -> int:
        return self._flow.heightForWidth(width)

    def sizeHint(self) -> QSize:
        width = max(240, self.minimumSizeHint().width())
        return QSize(width, self._flow.heightForWidth(width))

    def minimumSizeHint(self) -> QSize:
        width = self._flow.minimumSize().width()
        return QSize(width, self._flow.heightForWidth(max(width, 1)))


def make_flow_bar(
    parent: QWidget | None = None,
    *,
    spacing: int = 8,
    margins: QMargins | None = None,
) -> FlowBar:
    """Create a wrapping toolbar; drop-in replacement for a flat QHBoxLayout."""
    return FlowBar(parent, spacing=spacing, margins=margins)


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
            # Allow long combo labels to shrink to a sensible minimum instead
            # of pushing the enclosing dialog wider than the desktop.
            if field.minimumWidth() > 320:
                field.setMinimumWidth(320)


def apply_responsive_forms(widget: QWidget) -> None:
    """Let Qt form layouts grow their fields instead of clipping them."""
    for form in widget.findChildren(QFormLayout):
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        for row in range(form.rowCount()):
            for role in (QFormLayout.ItemRole.LabelRole, QFormLayout.ItemRole.FieldRole):
                item = form.itemAt(row, role)
                field_widget = item.widget() if item is not None else None
                # Value widgets can be long QLabels (names, totals, summaries);
                # let them wrap instead of forcing the dialog wider.
                if isinstance(field_widget, QLabel):
                    field_widget.setWordWrap(True)
                    field_widget.setSizePolicy(
                        QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred
                    )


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


class _ResponsiveSplitterFilter(QObject):
    """Reapply a splitter's preferred pane ratios whenever its width changes.

    User drags disable the automatic ratios so a deliberate manual adjustment
    is preserved; a later programmatic resize keeps the user's proportions.
    """

    def __init__(self, splitter: QSplitter, ratios: list[float]) -> None:
        super().__init__(splitter)
        self._splitter = splitter
        self._ratios = ratios
        self._auto = True
        self._applying = False
        splitter.splitterMoved.connect(self._on_splitter_moved)

    def set_ratios(self, ratios: list[float]) -> None:
        self._ratios = ratios
        self._auto = True
        self.apply()

    def _on_splitter_moved(self, *_args: object) -> None:
        if not self._applying:
            self._auto = False

    def apply(self) -> None:
        if not self._auto or self._applying:
            return
        count = self._splitter.count()
        width = self._splitter.width()
        if count < 2 or width <= 0 or len(self._ratios) != count:
            return
        handles = max(0, count - 1) * self._splitter.handleWidth()
        usable = width - handles
        if usable <= 0:
            return
        total_ratio = sum(self._ratios) or 1.0
        sizes: list[int] = []
        assigned = 0
        for index, ratio in enumerate(self._ratios):
            if index == count - 1:
                value = max(1, usable - assigned)
            else:
                value = max(1, int(usable * ratio / total_ratio))
                assigned += value
            sizes.append(value)
        self._applying = True
        try:
            self._splitter.setSizes(sizes)
        finally:
            self._applying = False

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if watched is self._splitter and event.type() in (
            QEvent.Type.Resize,
            QEvent.Type.Show,
        ):
            self.apply()
        return super().eventFilter(watched, event)


def configure_splitter(
    splitter: QSplitter,
    *,
    stretch: tuple[int, ...] = (3, 2),
    sizes: tuple[int, ...] | None = None,
    collapsible: bool = True,
) -> None:
    """Make master/detail splitters elastic and never larger than the page.

    The initial pane proportions come from ``sizes`` when supplied (otherwise
    from ``stretch``) and are reapplied automatically as the enclosing window
    changes width, so panes stay balanced from small laptops up to 4K monitors.
    """
    splitter.setChildrenCollapsible(collapsible)
    splitter.setHandleWidth(6)
    for index, factor in enumerate(stretch):
        splitter.setStretchFactor(index, factor)
    if sizes is not None and sum(sizes) > 0:
        total = float(sum(sizes))
        ratios = [max(0.01, value / total) for value in sizes]
    else:
        total = float(sum(stretch) or 1)
        ratios = [max(0.01, value / total) for value in stretch]
    ratios = ratios[: splitter.count()]
    if sum(ratios) <= 0:
        ratios = [1.0 / max(1, splitter.count())] * splitter.count()
    if sizes is not None:
        splitter.setSizes(list(sizes))
    existing = splitter.findChild(_ResponsiveSplitterFilter)
    if existing is None:
        controller = _ResponsiveSplitterFilter(splitter, ratios)
        splitter.installEventFilter(controller)
    else:
        controller = existing
        controller.set_ratios(ratios)
        return
    controller.apply()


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
    "FlowBar",
    "FlowLayout",
    "apply_responsive_fields",
    "apply_responsive_forms",
    "apply_responsive_table",
    "available_geometry",
    "configure_high_dpi",
    "configure_splitter",
    "fit_dialog",
    "make_flow_bar",
    "responsive_size",
    "scrollable",
    "set_expanding",
]
