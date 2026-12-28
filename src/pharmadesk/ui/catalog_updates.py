"""Background worker for the silent online catalogue update check."""

from __future__ import annotations

import threading
from contextlib import suppress

from PySide6.QtCore import QObject, Signal

from pharmadesk.application.catalog_sync_service import CATALOG_UPDATE_ERROR
from pharmadesk.application.dto import CatalogUpdateCheckResult
from pharmadesk.application.permissions import Actor
from pharmadesk.bootstrap.container import AppContainer


class CatalogUpdateWorker(QObject):
    """Run :meth:`CatalogSyncService.check_for_updates` off the UI thread.

    The worker lives on the UI thread; only the daemon Python thread performs
    the network/database work and emits ``finished`` when done.  Qt queues the
    signal back onto the UI thread so the main window can safely update widgets.
    """

    finished = Signal(object)

    def __init__(
        self,
        container: AppContainer,
        actor: Actor,
        *,
        force: bool = False,
        auto_apply: bool | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._container = container
        self._actor = actor
        self._force = force
        self._auto_apply = auto_apply
        self._cancelled = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        if self.running:
            return
        self._cancelled.clear()
        self._thread = threading.Thread(
            target=self._run,
            name="pharmadesk-catalog-update-check",
            daemon=True,
        )
        self._thread.start()

    def cancel(self) -> None:
        self._cancelled.set()

    def _run(self) -> None:
        try:
            result = self._container.catalog_sync.check_for_updates(
                self._actor,
                force=self._force,
                auto_apply=self._auto_apply,
            )
        except Exception as exc:  # never crash the background thread
            result = CatalogUpdateCheckResult(
                status=CATALOG_UPDATE_ERROR,
                last_sequence=0,
                latest_sequence=0,
                message=str(exc),
            )
        if self._cancelled.is_set():
            return
        with suppress(RuntimeError):
            self.finished.emit(result)


__all__ = ["CatalogUpdateWorker"]
