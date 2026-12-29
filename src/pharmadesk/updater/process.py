"""Small process-handle abstraction shared by the updater helper and tests."""

from __future__ import annotations

import subprocess
from typing import Protocol


class ProcessHandle(Protocol):
    """Minimal process API expected by the updater engine."""

    @property
    def pid(self) -> int: ...

    def poll(self) -> int | None: ...

    def kill(self) -> None: ...

    def wait(self, timeout: float | None = None) -> int: ...


class PopenHandle:
    """Adapt ``subprocess.Popen`` to :class:`ProcessHandle`."""

    def __init__(self, popen: subprocess.Popen[bytes]) -> None:
        self._popen = popen

    @property
    def pid(self) -> int:
        return int(self._popen.pid)

    def poll(self) -> int | None:
        return self._popen.poll()

    def kill(self) -> None:
        self._popen.kill()

    def wait(self, timeout: float | None = None) -> int:
        return int(self._popen.wait(timeout=timeout))


__all__ = ["PopenHandle", "ProcessHandle"]
