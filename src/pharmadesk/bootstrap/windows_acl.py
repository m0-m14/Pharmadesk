"""Windows ACLs for the shared production data folder (OD-01 / OD-05).

The installer owns the application files, creates the dedicated local group
``PharmaDeskUsers`` once while elevated, prepares the shared data folder and
grants Modify rights to both ``BUILTIN\\Users`` and ``PharmaDeskUsers``.  The
installed application runs as a normal user, so ordinary pharmacy accounts
must be able to write without a manual ``icacls`` step.  ``SYSTEM`` and
``BUILTIN\\Administrators`` keep full control; ``Everyone`` is never granted
access.  Inherited entries are removed from the root so unrelated broad ACEs
cannot leak in from ``%PROGRAMDATA%``.

The ACL is applied to a newly created empty root at creation time.  It is
never reapplied recursively to an existing tree (`/T` is never used): doing so
strips the inherited ACEs from already-created SQLite and log files and makes
the data unreadable.  In production the installer applies the ACL and writes
the ``.acl-v2`` marker, so the runtime skips reapplication entirely.  The
only later runtime reapplication is a non-recursive root upgrade when a root
carries the legacy ``.acl-v1`` marker and no current ``.acl-v2`` marker.
"""

from __future__ import annotations

import ctypes
import locale
import subprocess
import sys
from collections.abc import Callable
from ctypes import wintypes
from pathlib import Path

from pharmadesk.bootstrap.paths import ACL_MARKER_NAME

PHARMADESK_USERS_GROUP = "PharmaDeskUsers"
SYSTEM_SID = "*S-1-5-18"
ADMINS_SID = "*S-1-5-32-544"
BUILTIN_USERS_SID = "*S-1-5-32-545"


class AclError(RuntimeError):
    """The production data ACL could not be applied or verified."""


Runner = Callable[..., subprocess.CompletedProcess[bytes]]
SidResolver = Callable[[str], str]


def acl_marker(root: Path) -> Path:
    """Return the marker that records a successful ACL application."""
    return root / ACL_MARKER_NAME


def resolve_local_group_sid(group_name: str = PHARMADESK_USERS_GROUP) -> str:
    """Resolve a local Windows group name to its ``S-1-...`` SID string.

    Raises :class:`AclError` when the group does not exist or lookup fails.
    """
    if sys.platform != "win32":
        raise AclError("حل معرّف مجموعة Windows متاح على Windows فقط")
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    lookup = advapi32.LookupAccountNameW
    lookup.argtypes = [
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.DWORD),
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(wintypes.DWORD),
    ]
    lookup.restype = wintypes.BOOL

    convert = advapi32.ConvertSidToStringSidW
    convert.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)]
    convert.restype = wintypes.BOOL

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    local_free = kernel32.LocalFree
    local_free.argtypes = [ctypes.c_void_p]
    local_free.restype = ctypes.c_void_p

    sid_size = wintypes.DWORD(0)
    domain_size = wintypes.DWORD(0)
    sid_use = wintypes.DWORD(0)
    lookup(
        None,
        group_name,
        None,
        ctypes.byref(sid_size),
        None,
        ctypes.byref(domain_size),
        ctypes.byref(sid_use),
    )
    if sid_size.value == 0:
        raise AclError(
            f"مجموعة Windows المخصصة «{group_name}» غير موجودة. "
            f"أعد تشغيل المثبّت أو أنشئها بصلاحية Administrator عبر: "
            f"net localgroup {group_name} /add"
        )
    sid_buf = ctypes.create_string_buffer(sid_size.value)
    domain_buf = ctypes.create_unicode_buffer(domain_size.value)
    if not lookup(
        None,
        group_name,
        sid_buf,
        ctypes.byref(sid_size),
        domain_buf,
        ctypes.byref(domain_size),
        ctypes.byref(sid_use),
    ):
        err = ctypes.get_last_error()
        raise AclError(f"تعذر قراءة معرّف المجموعة «{group_name}» (error={err})")

    sid_ptr = wintypes.LPWSTR()
    if not convert(sid_buf, ctypes.byref(sid_ptr)):
        err = ctypes.get_last_error()
        raise AclError(f"تعذر تحويل معرّف المجموعة «{group_name}» إلى نص (error={err})")
    try:
        return str(sid_ptr.value)
    finally:
        local_free(ctypes.cast(sid_ptr, ctypes.c_void_p))


def _grants_for_sid(group_sid: str) -> tuple[tuple[str, str], ...]:
    sid_arg = group_sid if group_sid.startswith("*") else f"*{group_sid}"
    return (
        (SYSTEM_SID, "F"),  # SYSTEM
        (ADMINS_SID, "F"),  # BUILTIN\Administrators
        (BUILTIN_USERS_SID, "M"),  # BUILTIN\Users (normal pharmacy accounts)
        (sid_arg, "M"),  # PharmaDeskUsers (OD-05)
    )


def acl_command(
    root: Path,
    *,
    group_sid: str | None = None,
    sid_resolver: SidResolver | None = None,
) -> list[str]:
    """Return the exact, non-recursive ACL command used for a new root.

    ``/T`` is deliberately absent.  The grants carry ``(OI)(CI)`` so newly
    created subdirectories and files inherit the expected permissions.  Both
    ``BUILTIN\\Users`` (``S-1-5-32-545``) and ``PharmaDeskUsers`` receive
    Modify; inherited entries are removed and ``Everyone`` is never granted.
    """
    resolved = group_sid
    if resolved is None:
        if sid_resolver is not None:
            resolved = sid_resolver(PHARMADESK_USERS_GROUP)
        elif sys.platform == "win32":
            resolved = resolve_local_group_sid(PHARMADESK_USERS_GROUP)
        else:
            resolved = "*S-1-5-21-0-0-0-0"
    command = ["icacls", str(root), "/inheritance:r", "/grant:r"]
    command.extend(f"{sid}:(OI)(CI){rights}" for sid, rights in _grants_for_sid(resolved))
    command.append("/Q")
    return command


def _decode(raw: bytes) -> str:
    encoding = "mbcs" if sys.platform == "win32" else locale.getpreferredencoding(False)
    return raw.decode(encoding, errors="replace")


def apply_data_acl(
    root: Path,
    *,
    runner: Runner | None = None,
    sid_resolver: SidResolver | None = None,
) -> None:
    """Apply the hardened production ACL to ``root`` only, never recursively.

    On non-Windows platforms this is a no-op.  On Windows a failure is fatal.
    """
    if sys.platform != "win32":
        return
    if not root.is_dir():
        raise AclError(f"مجلد البيانات غير موجود: {root}")
    command = acl_command(root, sid_resolver=sid_resolver)
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    run: Runner = runner or subprocess.run
    try:
        result = run(command, capture_output=True, creationflags=flags, check=False)
    except OSError as exc:
        raise AclError(f"تعذر تشغيل icacls لضبط أذونات مجلد البيانات: {exc}") from exc
    if result.returncode != 0:
        detail = _decode(result.stderr or result.stdout).strip()
        raise AclError(f"تعذر ضبط أذونات مجلد البيانات ({root}): {detail}")


__all__ = [
    "ADMINS_SID",
    "BUILTIN_USERS_SID",
    "PHARMADESK_USERS_GROUP",
    "SYSTEM_SID",
    "AclError",
    "acl_command",
    "acl_marker",
    "apply_data_acl",
    "resolve_local_group_sid",
]
