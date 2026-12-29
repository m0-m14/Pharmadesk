"""Startup handshake file used by the external updater helper.

The helper launches the new ``PharmaDesk.exe`` with
``--update-handshake <path>``.  The new process writes a small JSON file
atomically after ``build_application`` succeeds (or with ``ok=false`` when
startup fails).  The helper watches this file to decide whether to keep the
new version or roll the previous files back.
"""

from __future__ import annotations

import json
import os
from collections.abc import Sequence
from pathlib import Path
from typing import Any

HANDSHAKE_FLAG = "--update-handshake"
MAX_HANDSHAKE_BYTES = 64 * 1024


def parse_update_handshake_argument(argv: Sequence[str]) -> Path | None:
    """Return the handshake path from command-line arguments, if present."""
    values = list(argv)
    for index, token in enumerate(values):
        if token == HANDSHAKE_FLAG:
            if index + 1 >= len(values) or not values[index + 1].strip():
                raise ValueError("مسار ملف مصافحة التحديث مطلوب بعد --update-handshake")
            return Path(values[index + 1])
        if token.startswith(f"{HANDSHAKE_FLAG}="):
            value = token.split("=", 1)[1].strip()
            if not value:
                raise ValueError("مسار ملف مصافحة التحديث مطلوب بعد --update-handshake")
            return Path(value)
    return None


def write_update_handshake(
    path: Path | str,
    *,
    ok: bool,
    version: str,
    message: str = "",
) -> None:
    """Atomically write the startup handshake marker."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "ok": bool(ok),
        "version": version,
        "message": message[:2000],
    }
    temporary = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    try:
        temporary.write_text(
            json.dumps(payload, ensure_ascii=False),
            encoding="utf-8",
        )
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


def read_update_handshake(path: Path | str) -> dict[str, Any] | None:
    """Read the handshake marker, returning ``None`` while it is absent/invalid."""
    target = Path(path)
    try:
        size = target.stat().st_size
        if size <= 0 or size > MAX_HANDSHAKE_BYTES:
            return None
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict) or not isinstance(raw.get("ok"), bool):
        return None
    return raw


__all__ = [
    "HANDSHAKE_FLAG",
    "MAX_HANDSHAKE_BYTES",
    "parse_update_handshake_argument",
    "read_update_handshake",
    "write_update_handshake",
]
