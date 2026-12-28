"""Windows single-instance guard backed by a named kernel mutex.

The mutex name is the same one declared as ``AppMutex`` in
``packaging/pharmadesk.iss`` so the installer and the running application
recognise each other.  The desktop entry point acquires the mutex for the
whole process lifetime; a second launch finds it already held and exits
without touching the database.
"""

from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes
from typing import Any

APP_MUTEX_NAME = r"Local\PharmaDeskLauncher"
_ERROR_ALREADY_EXISTS = 183


class SingleInstanceError(RuntimeError):
    """The Windows named mutex could not be created."""


class SingleInstanceGuard:
    """Owns a Windows named mutex for the lifetime of this process."""

    def __init__(self, handle: int | None, *, name: str) -> None:
        self.name = name
        self._handle = handle
        self._closed = False

    @property
    def held(self) -> bool:
        return self._handle is not None and not self._closed

    def release(self) -> None:
        if self._closed:
            return
        self._closed = True
        handle = self._handle
        self._handle = None
        if handle is not None and sys.platform == "win32":
            _kernel32().CloseHandle(handle)


def _kernel32() -> Any:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create_mutex = kernel32.CreateMutexW
    create_mutex.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    create_mutex.restype = wintypes.HANDLE
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = [wintypes.HANDLE]
    close_handle.restype = wintypes.BOOL
    return kernel32


def acquire(name: str = APP_MUTEX_NAME) -> SingleInstanceGuard | None:
    """Return a held guard, or ``None`` when another instance owns ``name``.

    On non-Windows platforms no OS mutex is created; a guard with no handle is
    returned so callers keep the same lifecycle and release semantics.
    """
    if sys.platform != "win32":
        return SingleInstanceGuard(None, name=name)
    kernel32 = _kernel32()
    ctypes.set_last_error(0)
    raw_handle = kernel32.CreateMutexW(None, False, name)
    last_error = ctypes.get_last_error()
    if not raw_handle:
        raise SingleInstanceError(f"تعذر إنشاء قفل النسخة الواحدة (error={last_error})")
    handle = int(raw_handle)
    if last_error == _ERROR_ALREADY_EXISTS:
        kernel32.CloseHandle(handle)
        return None
    return SingleInstanceGuard(handle, name=name)


__all__ = [
    "APP_MUTEX_NAME",
    "SingleInstanceError",
    "SingleInstanceGuard",
    "acquire",
]
