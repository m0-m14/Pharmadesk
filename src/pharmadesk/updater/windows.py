"""Windows helpers for the external update helper and application launcher."""

from __future__ import annotations

import ctypes
import os
import subprocess
import sys
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from ctypes import wintypes
from pathlib import Path
from typing import Any

from pharmadesk.updater.process import PopenHandle, ProcessHandle

_SYNCHRONIZE = 0x00100000
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_WAIT_OBJECT_0 = 0x00000000
_WAIT_TIMEOUT = 0x00000102
_INFINITE = 0xFFFFFFFF
_ERROR_INVALID_PARAMETER = 87
_ERROR_NOT_FOUND = 1168
_TOKEN_QUERY = 0x0008
_TOKEN_DUPLICATE = 0x0002
_TOKEN_ASSIGN_PRIMARY = 0x0001
_MAXIMUM_ALLOWED = 0x02000000
_IMPERSONATION_LEVEL = 2
_TOKEN_PRIMARY = 1
_LOGON_WITH_PROFILE = 0x00000001
_CREATE_NO_WINDOW = 0x08000000
_SW_SHOWNORMAL = 1
_MB_ICONERROR = 0x00000010
_MB_SETFOREGROUND = 0x00010000
_MB_TOPMOST = 0x00040000


class UpdaterLaunchError(RuntimeError):
    """The elevated helper process could not be started (UAC cancelled etc.)."""


class _StartupInfoW(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("lpReserved", wintypes.LPWSTR),
        ("lpDesktop", wintypes.LPWSTR),
        ("lpTitle", wintypes.LPWSTR),
        ("dwX", wintypes.DWORD),
        ("dwY", wintypes.DWORD),
        ("dwXSize", wintypes.DWORD),
        ("dwYSize", wintypes.DWORD),
        ("dwXCountChars", wintypes.DWORD),
        ("dwYCountChars", wintypes.DWORD),
        ("dwFillAttribute", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("wShowWindow", wintypes.WORD),
        ("cbReserved2", wintypes.WORD),
        ("lpReserved2", ctypes.c_void_p),
        ("hStdInput", wintypes.HANDLE),
        ("hStdOutput", wintypes.HANDLE),
        ("hStdError", wintypes.HANDLE),
    ]


class _ProcessInformation(ctypes.Structure):
    _fields_ = [
        ("hProcess", wintypes.HANDLE),
        ("hThread", wintypes.HANDLE),
        ("dwProcessId", wintypes.DWORD),
        ("dwThreadId", wintypes.DWORD),
    ]


def _kernel32() -> Any:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.GetExitCodeProcess.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel32.TerminateProcess.restype = wintypes.BOOL
    return kernel32


def _last_error() -> int:
    return int(ctypes.get_last_error())


def is_admin() -> bool:
    """Return True when the current process is elevated."""
    if sys.platform != "win32":
        return False
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    is_user_admin = shell32.IsUserAnAdmin
    is_user_admin.argtypes = []
    is_user_admin.restype = wintypes.BOOL
    return bool(is_user_admin())


def wait_for_process_exit(pid: int, timeout: float) -> None:
    """Wait for ``pid`` to exit; raises ``TimeoutError`` on timeout."""
    if sys.platform != "win32" or pid <= 0:
        return
    kernel32 = _kernel32()
    open_process = kernel32.OpenProcess
    handle = open_process(_SYNCHRONIZE, False, int(pid))
    if not handle:
        error = _last_error()
        if error in (_ERROR_INVALID_PARAMETER, _ERROR_NOT_FOUND):
            return
        raise RuntimeError(
            f"تعذر انتظار إغلاق عملية البرنامج الحالية (رمز الخطأ {error})"
        )
    try:
        wait = kernel32.WaitForSingleObject
        milliseconds = max(0, int(timeout * 1000))
        result = int(wait(handle, milliseconds))
        if result == _WAIT_OBJECT_0:
            return
        if result == _WAIT_TIMEOUT:
            raise TimeoutError("انتهت مهلة انتظار إغلاق البرنامج الحالي")
        raise RuntimeError(
            f"فشل انتظار إغلاق عملية البرنامج الحالية (رمز الخطأ {_last_error()})"
        )
    finally:
        close_handle = kernel32.CloseHandle
        close_handle(handle)


def launch_elevated_updater(
    helper_path: Path | str,
    args: Sequence[str],
    *,
    working_dir: Path | str,
) -> None:
    """Start the helper with UAC elevation through ``ShellExecuteW runas``."""
    if sys.platform != "win32":
        raise UpdaterLaunchError("التحديث اليدوي من ملف ZIP متاح فقط على Windows")
    helper = Path(helper_path)
    if not helper.is_file():
        raise UpdaterLaunchError(f"ملف أداة التحديث غير موجود: {helper}")
    parameters = subprocess.list2cmdline([str(arg) for arg in args])
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    shell_execute = shell32.ShellExecuteW
    shell_execute.argtypes = [
        wintypes.HWND,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        ctypes.c_int,
    ]
    shell_execute.restype = ctypes.c_void_p
    raw_result = shell_execute(
        None,
        "runas",
        str(helper),
        parameters,
        str(working_dir),
        _SW_SHOWNORMAL,
    )
    code = int(raw_result or 0)
    if code <= 32:
        hint = ""
        if code == 5:
            hint = " — ربما تم إلغاء نافذة صلاحيات المسؤول (UAC)."
        raise UpdaterLaunchError(
            f"تعذر تشغيل أداة التحديث بصلاحيات المسؤول (رمز ShellExecute={code}){hint}"
        )


class _WindowsProcessHandle:
    def __init__(self, handle: int, pid: int) -> None:
        self._handle = int(handle)
        self._pid = int(pid)
        self._closed = False
        self._exit_code: int | None = None

    @property
    def pid(self) -> int:
        return self._pid

    def _close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._handle and sys.platform == "win32":
            _kernel32().CloseHandle(self._handle)
        self._handle = 0

    def _read_exit_code(self) -> int:
        kernel32 = _kernel32()
        code = wintypes.DWORD(0)
        get_exit = kernel32.GetExitCodeProcess
        if not get_exit(self._handle, ctypes.byref(code)):
            raise RuntimeError(f"تعذر قراءة حالة عملية البرنامج (رمز {_last_error()})")
        return int(code.value)

    def poll(self) -> int | None:
        if self._exit_code is not None:
            return self._exit_code
        if self._closed:
            return None
        if sys.platform != "win32":
            return None
        wait = _kernel32().WaitForSingleObject
        result = int(wait(self._handle, 0))
        if result == _WAIT_OBJECT_0:
            try:
                self._exit_code = self._read_exit_code()
            finally:
                self._close()
            return self._exit_code
        return None

    def kill(self) -> None:
        if self._closed or self._exit_code is not None:
            return
        if sys.platform != "win32":
            return
        terminate = _kernel32().TerminateProcess
        terminate(self._handle, 1)

    def wait(self, timeout: float | None = None) -> int:
        if self._exit_code is not None:
            return self._exit_code
        if self._closed:
            return 0
        milliseconds = _INFINITE if timeout is None else max(0, int(timeout * 1000))
        wait = _kernel32().WaitForSingleObject
        result = int(wait(self._handle, milliseconds))
        if result == _WAIT_TIMEOUT:
            raise TimeoutError("انتهت مهلة انتظار إنهاء عملية البرنامج")
        if result != _WAIT_OBJECT_0:
            raise RuntimeError(
                f"فشل انتظار إنهاء عملية البرنامج (رمز الخطأ {_last_error()})"
            )
        try:
            self._exit_code = self._read_exit_code()
        finally:
            self._close()
        return self._exit_code


def _try_launch_with_explorer_token(
    exe: Path,
    args: Sequence[str],
    cwd: Path,
) -> ProcessHandle | None:
    """Start a non-elevated process with the desktop explorer user token."""
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    get_shell_window = user32.GetShellWindow
    get_shell_window.argtypes = []
    get_shell_window.restype = wintypes.HWND
    get_window_pid = user32.GetWindowThreadProcessId
    get_window_pid.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    get_window_pid.restype = wintypes.DWORD
    shell_window = get_shell_window()
    if not shell_window:
        return None
    explorer_pid = wintypes.DWORD(0)
    get_window_pid(shell_window, ctypes.byref(explorer_pid))
    if explorer_pid.value == 0:
        return None
    kernel32 = _kernel32()
    open_process = kernel32.OpenProcess
    explorer_process = open_process(
        _PROCESS_QUERY_LIMITED_INFORMATION, False, int(explorer_pid.value)
    )
    if not explorer_process:
        return None
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    try:
        open_token = advapi32.OpenProcessToken
        open_token.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.HANDLE),
        ]
        open_token.restype = wintypes.BOOL
        token = wintypes.HANDLE()
        access = _TOKEN_QUERY | _TOKEN_DUPLICATE | _TOKEN_ASSIGN_PRIMARY
        if not open_token(explorer_process, access, ctypes.byref(token)):
            return None
    finally:
        kernel32.CloseHandle(explorer_process)
    try:
        duplicate = advapi32.DuplicateTokenEx
        duplicate.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.POINTER(wintypes.HANDLE),
        ]
        duplicate.restype = wintypes.BOOL
        primary_token = wintypes.HANDLE()
        if not duplicate(
            token,
            _MAXIMUM_ALLOWED,
            None,
            _IMPERSONATION_LEVEL,
            _TOKEN_PRIMARY,
            ctypes.byref(primary_token),
        ):
            return None
    finally:
        kernel32.CloseHandle(token)
    create_process = advapi32.CreateProcessWithTokenW
    create_process.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPCWSTR,
        wintypes.LPWSTR,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.LPCWSTR,
        ctypes.POINTER(_StartupInfoW),
        ctypes.POINTER(_ProcessInformation),
    ]
    create_process.restype = wintypes.BOOL
    try:
        command_line = ctypes.create_unicode_buffer(
            subprocess.list2cmdline([str(exe), *args])
        )
        startup = _StartupInfoW()
        startup.cb = ctypes.sizeof(_StartupInfoW)
        process_info = _ProcessInformation()
        started = create_process(
            primary_token,
            _LOGON_WITH_PROFILE,
            str(exe),
            command_line,
            _CREATE_NO_WINDOW,
            None,
            str(cwd),
            ctypes.byref(startup),
            ctypes.byref(process_info),
        )
        if not started:
            return None
        handle = int(process_info.hProcess or 0)
        pid = int(process_info.dwProcessId)
        if process_info.hThread:
            kernel32.CloseHandle(process_info.hThread)
        if not handle:
            return None
        return _WindowsProcessHandle(handle, pid)
    finally:
        kernel32.CloseHandle(primary_token)


_PYINSTALLER_ENV_KEYS = (
    "_PYI_APPLICATION_HOME_DIR",
    "_PYI_ARCHIVE_FILE",
    "_PYI_PARENT_PROCESS_LEVEL",
)


@contextmanager
def _clean_child_environment() -> Iterator[None]:
    """Hide the helper's PyInstaller one-file variables from the new app.

    The helper is a PyInstaller one-file executable, so its bootloader exports
    ``_PYI_*`` variables that point at the helper's temporary extraction folder.
    Passing those to a second PyInstaller application can confuse its startup.
    """
    names = (*_PYINSTALLER_ENV_KEYS, "PYINSTALLER_RESET_ENVIRONMENT")
    previous = {name: os.environ.get(name) for name in names}
    try:
        for name in _PYINSTALLER_ENV_KEYS:
            os.environ.pop(name, None)
        os.environ["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
        yield
    finally:
        for name, value in previous.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def launch_desktop_process(
    exe: Path | str,
    args: Sequence[str],
    cwd: Path | str,
) -> ProcessHandle:
    """Launch ``PharmaDesk.exe`` as the normal desktop user, not elevated."""
    executable = Path(exe)
    working_directory = Path(cwd)
    with _clean_child_environment():
        if sys.platform != "win32":
            popen = subprocess.Popen(
                [str(executable), *args],
                cwd=str(working_directory),
            )
            return PopenHandle(popen)
        if is_admin():
            de_elevated = _try_launch_with_explorer_token(
                executable, args, working_directory
            )
            if de_elevated is not None:
                return de_elevated
        popen = subprocess.Popen(
            [str(executable), *args],
            cwd=str(working_directory),
        )
        return PopenHandle(popen)


def show_error_message(title: str, message: str) -> None:
    """Show a blocking native Windows error message box."""
    if sys.platform != "win32":
        print(f"{title}: {message}", file=sys.stderr)
        return
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    message_box = user32.MessageBoxW
    message_box.argtypes = [
        wintypes.HWND,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.UINT,
    ]
    message_box.restype = ctypes.c_int
    message_box(
        None,
        message,
        title,
        _MB_ICONERROR | _MB_SETFOREGROUND | _MB_TOPMOST,
    )


__all__ = [
    "UpdaterLaunchError",
    "is_admin",
    "launch_desktop_process",
    "launch_elevated_updater",
    "show_error_message",
    "wait_for_process_exit",
]
