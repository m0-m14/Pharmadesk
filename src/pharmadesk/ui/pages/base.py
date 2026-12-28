"""Common base for application pages."""

from __future__ import annotations

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QSizePolicy, QVBoxLayout, QWidget

from pharmadesk.application.permissions import Actor
from pharmadesk.bootstrap.container import AppContainer


class BasePage(QWidget):
    status_message = Signal(str)
    navigate_requested = Signal(str, object)

    def __init__(self, container: AppContainer, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.container = container
        policy = self.sizePolicy()
        policy.setHorizontalPolicy(QSizePolicy.Policy.Expanding)
        policy.setVerticalPolicy(QSizePolicy.Policy.Expanding)
        self.setSizePolicy(policy)
        self.root = QVBoxLayout(self)
        self.root.setContentsMargins(18, 16, 18, 16)
        self.root.setSpacing(12)

    @property
    def actor(self) -> Actor:
        return self.container.require_actor()

    def refresh(self) -> None:
        """Reload data from the services; called whenever the page is shown."""

    def focus_on(self, payload: object) -> None:
        """Apply a filter/navigation payload sent by another page."""

    def handle_scan(self, code: str) -> bool:
        """Return True when the page consumed a scanner code."""
        return False

    def notify(self, message: str) -> None:
        self.status_message.emit(message)


__all__ = ["BasePage"]
