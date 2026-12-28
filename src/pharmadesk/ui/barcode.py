"""Qt event filter that feeds the keyboard-wedge scanner assembler.

The filter is installed on the QApplication so a scan is captured no matter
which widget currently has focus.  Digit bursts are swallowed, a slow human
typing burst is replayed into the focused widget, and completed scans are
emitted once for the main window to route into the point-of-sale screen.
"""

from __future__ import annotations

from PySide6.QtCore import QDateTime, QEvent, QObject, Qt, QTimer, Signal
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import QApplication, QWidget

from pharmadesk.application.scanning import ScanAssembler, ScanConfig

PASSTHROUGH_PROPERTY = "scanner_passthrough"


class BarcodeRouter(QObject):
    scanned = Signal(str)

    def __init__(self, config: ScanConfig, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._assembler = ScanAssembler(config)
        self._replaying = False
        self._timer = QTimer(self)
        self._timer.setInterval(35)
        self._timer.timeout.connect(self._poll)
        self._timer.start()

    @property
    def assembler(self) -> ScanAssembler:
        return self._assembler

    def set_config(self, config: ScanConfig) -> None:
        self._assembler = ScanAssembler(config)

    def simulate_scan(self, code: str) -> None:
        """Feed a synthetic burst exactly like a hardware wedge would."""
        now = 0
        for character in code:
            self._assembler.feed(character, now)
            now += 3
        terminator = "\t" if self._assembler.config.terminator == "tab" else "\r"
        result = self._assembler.feed(terminator, now + 3)
        if result.scan:
            self.scanned.emit(result.scan)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if event.type() != QEvent.Type.KeyPress or self._replaying:
            return False
        if not isinstance(event, QKeyEvent):
            return False
        modifiers = event.modifiers()
        if modifiers & (
            Qt.KeyboardModifier.ControlModifier
            | Qt.KeyboardModifier.AltModifier
            | Qt.KeyboardModifier.MetaModifier
        ):
            return False
        focus = QApplication.focusWidget()
        if focus is None:
            return False
        if QApplication.activeModalWidget() is not None and not bool(
            focus.property(PASSTHROUGH_PROPERTY)
        ):
            return False
        if bool(focus.property(PASSTHROUGH_PROPERTY)):
            return False
        text = event.text()
        if not text:
            return False
        result = self._assembler.feed(text, self._now())
        if result.release:
            self._deliver(result.release, focus)
        if result.scan:
            self.scanned.emit(result.scan)
        return result.consume

    def _poll(self) -> None:
        result = self._assembler.poll(self._now())
        if result.release:
            focus = QApplication.focusWidget()
            if focus is not None and not bool(focus.property(PASSTHROUGH_PROPERTY)):
                self._deliver(result.release, focus)

    def _deliver(self, text: str, target: QWidget) -> None:
        self._replaying = True
        try:
            for character in text:
                press = QKeyEvent(
                    QEvent.Type.KeyPress,
                    0,
                    Qt.KeyboardModifier.NoModifier,
                    character,
                )
                release = QKeyEvent(
                    QEvent.Type.KeyRelease,
                    0,
                    Qt.KeyboardModifier.NoModifier,
                    character,
                )
                QApplication.sendEvent(target, press)
                QApplication.sendEvent(target, release)
        finally:
            self._replaying = False

    @staticmethod
    def _now() -> int:
        return int(QDateTime.currentMSecsSinceEpoch())


__all__ = ["PASSTHROUGH_PROPERTY", "BarcodeRouter"]
