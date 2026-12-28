from __future__ import annotations

import pytest

from pharmadesk.bootstrap.interpreter_guard import (
    UnsupportedRuntimeError,
    validate_runtime,
)

VALID = {
    "version": (3, 12, 8),
    "implementation": "CPython",
    "bits": 64,
    "executable": r"D:\سيستم الصيدليه\.venv\Scripts\python.exe",
    "version_text": "3.12.8 (tags/v3.12.8) [MSC v.1942 64 bit (AMD64)]",
    "prefix": r"D:\سيستم الصيدليه\.venv",
    "base_prefix": r"C:\Python312",
    "require_venv": True,
}


def test_current_runtime_is_supported() -> None:
    validate_runtime()


def test_wrong_python_version_is_rejected() -> None:
    with pytest.raises(UnsupportedRuntimeError, match=r"3\.12 is required"):
        validate_runtime(**{**VALID, "version": (3, 14, 0)})


def test_non_cpython_implementation_is_rejected() -> None:
    with pytest.raises(UnsupportedRuntimeError, match="CPython"):
        validate_runtime(**{**VALID, "implementation": "PyPy"})


def test_32_bit_interpreter_is_rejected() -> None:
    with pytest.raises(UnsupportedRuntimeError, match="64-bit"):
        validate_runtime(**{**VALID, "bits": 32})


def test_msys2_interpreter_is_rejected() -> None:
    with pytest.raises(UnsupportedRuntimeError, match="MSYS2"):
        validate_runtime(**{**VALID, "executable": r"C:\msys64\mingw64\bin\python.exe"})


def test_mingw_build_is_rejected() -> None:
    with pytest.raises(UnsupportedRuntimeError, match="MSYS2"):
        validate_runtime(**{**VALID, "version_text": "3.12.8 [MINGW 64 bit (AMD64)]"})


def test_running_outside_a_virtual_environment_is_rejected() -> None:
    with pytest.raises(UnsupportedRuntimeError, match="virtual environment"):
        validate_runtime(**{**VALID, "prefix": VALID["base_prefix"]})


def test_virtual_environment_check_can_be_disabled() -> None:
    validate_runtime(**{**VALID, "prefix": VALID["base_prefix"], "require_venv": False})


def test_packaged_runtime_does_not_require_a_venv(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sys

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    validate_runtime(**{**VALID, "prefix": VALID["base_prefix"], "require_venv": None})
