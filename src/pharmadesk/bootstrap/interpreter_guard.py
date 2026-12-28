"""Refuse to run PharmaDesk on an unsupported Python runtime."""

from __future__ import annotations

import platform
import struct
import sys
from collections.abc import Sequence

REQUIRED_VERSION = (3, 12)
REQUIRED_BITS = 64


class UnsupportedRuntimeError(RuntimeError):
    """The current interpreter is not the approved runtime."""


def validate_runtime(
    *,
    version: Sequence[int] | None = None,
    implementation: str = platform.python_implementation(),
    bits: int = struct.calcsize("P") * 8,
    executable: str = sys.executable,
    version_text: str = sys.version,
    prefix: str = sys.prefix,
    base_prefix: str = sys.base_prefix,
    require_venv: bool | None = None,
) -> None:
    """Validate the runtime and raise one error listing every violation."""
    errors: list[str] = []
    current = (sys.version_info[0], sys.version_info[1]) if version is None else version
    # A packaged application carries its own interpreter; it must not be
    # required to run from a developer virtual environment.
    if require_venv is None:
        require_venv = not bool(getattr(sys, "frozen", False))

    if tuple(current[:2]) != REQUIRED_VERSION:
        errors.append(
            f"Python {REQUIRED_VERSION[0]}.{REQUIRED_VERSION[1]} is required "
            f"(found {current[0]}.{current[1]})"
        )
    if implementation != "CPython":
        errors.append(f"CPython is required (found {implementation})")
    if bits != REQUIRED_BITS:
        errors.append(f"64-bit Python is required (found {bits}-bit)")

    haystack = f"{executable} {version_text}".upper()
    if "MSYS" in haystack or "MINGW" in haystack:
        errors.append("MSYS2/MinGW Python is not supported")

    if require_venv and prefix == base_prefix:
        errors.append("a project virtual environment is required")

    if errors:
        raise UnsupportedRuntimeError("; ".join(errors))
