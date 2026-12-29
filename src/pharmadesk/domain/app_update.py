"""Signed application update manifest format (``update-manifest.json``).

An application update is a ZIP archive that contains ``update-manifest.json`` at
its root plus the built application files.  The manifest is an Ed25519-signed
envelope with the same canonical JSON scheme as the offline catalogue packages:

    {
      "format": "pharmadesk.app_update.manifest/1",
      "key_id": "update-2026",
      "payload": {
        "schema_version": 1,
        "version": "0.1.0",
        "release_date": "2026-12-29",
        "release_notes": "...",
        "files": [
          {"path": "PharmaDesk.exe", "sha256": "<64 hex>", "size": 123},
          ...
        ]
      },
      "signature": "<128 lowercase hex characters>"
    }

The signature covers the canonical UTF-8 JSON of ``{format, key_id, payload}``
with sorted keys, compact separators and non-ASCII text preserved.

This module is pure: no database, Qt, ZIP or filesystem access.  Archive I/O
and verification live in :mod:`pharmadesk.application.update_package`.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date
from typing import Any

UPDATE_FORMAT = "pharmadesk.app_update.manifest/1"
UPDATE_SCHEMA_VERSION = 1
UPDATE_MANIFEST_NAME = "update-manifest.json"
UPDATE_PACKAGE_EXTENSION = ".zip"
REQUIRED_UPDATE_EXECUTABLES = ("PharmaDesk.exe", "PharmaDeskUpdater.exe")
ROLLBACK_DIR_NAME = "rollback"

MAX_VERSION_LENGTH = 40
MAX_RELEASE_NOTES_LENGTH = 20_000
MAX_UPDATE_PATH_LENGTH = 400
MAX_UPDATE_FILES = 50_000
MAX_UPDATE_FILE_BYTES = 2 * 1024 * 1024 * 1024
MAX_UPDATE_TOTAL_BYTES = 4 * 1024 * 1024 * 1024
MAX_MANIFEST_BYTES = 16 * 1024 * 1024
MAX_PACKAGE_BYTES = 4 * 1024 * 1024 * 1024

_VERSION_PATTERN = re.compile(r"^(?:0|[1-9]\d{0,5})(?:\.(?:0|[1-9]\d{0,5})){2,3}$")
_HEX_PATTERN = re.compile(r"^[0-9a-f]{64}$")
_INVALID_WINDOWS_CHARS = set('<>:"|?*')
_RESERVED_WINDOWS_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{index}" for index in range(1, 10)),
        *(f"LPT{index}" for index in range(1, 10)),
    }
)
_FORBIDDEN_TOP_LEVEL_DIRECTORIES = frozenset(
    {"data", "logs", "backups", "exports", "cache", "tmp", ROLLBACK_DIR_NAME}
)
_FORBIDDEN_FILE_NAMES = frozenset(
    {
        UPDATE_MANIFEST_NAME.lower(),
        "settings.json",
        "local-settings.json",
        "pharmadesk-settings.json",
        ".acl-v1",
        ".acl-v2",
        "pharmadesk.log",
    }
)
_FORBIDDEN_SUFFIXES = (
    ".db",
    ".db-wal",
    ".db-shm",
    ".db-journal",
    ".sqlite",
    ".sqlite-wal",
    ".sqlite-shm",
    ".sqlite3",
    ".sqlite3-wal",
    ".sqlite3-shm",
    ".pdbk",
    ".pdbk.zip",
    ".log",
    ".ini",
    ".env",
    ".key",
    ".pfx",
    ".p12",
)


class AppUpdateError(ValueError):
    """A signed application update manifest or package path is invalid."""


@dataclass(frozen=True, slots=True)
class UpdateFileEntry:
    """One application file listed and hashed by the signed manifest."""

    path: str
    sha256: str
    size: int


@dataclass(frozen=True, slots=True)
class AppUpdateManifest:
    """Canonical payload of a signed application update package."""

    version: str
    release_date: str
    release_notes: str
    files: tuple[UpdateFileEntry, ...]
    schema_version: int = UPDATE_SCHEMA_VERSION

    def __post_init__(self) -> None:
        object.__setattr__(self, "files", tuple(self.files))

    def file_entry(self, path: str) -> UpdateFileEntry | None:
        key = path.casefold()
        for entry in self.files:
            if entry.path.casefold() == key:
                return entry
        return None

    @property
    def total_bytes(self) -> int:
        return sum(entry.size for entry in self.files)


@dataclass(frozen=True, slots=True)
class SignedAppUpdateManifest:
    """A verified envelope plus its canonical bytes for deterministic hashing."""

    format: str
    key_id: str
    manifest: AppUpdateManifest
    signature: str
    payload_json: str
    signing_message: bytes
    envelope_json: str

    @property
    def envelope_sha256(self) -> str:
        import hashlib

        return hashlib.sha256(self.envelope_json.encode("utf-8")).hexdigest()


def _fail(message: str) -> AppUpdateError:
    return AppUpdateError(message)


def canonical_json_text(value: object) -> str:
    """Return deterministic UTF-8 canonical JSON text."""
    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise _fail(f"تعذر ترميز بيان التحديث بصيغة JSON صالحة: {exc}") from exc


def canonical_json_bytes(value: object) -> bytes:
    return canonical_json_text(value).encode("utf-8")


def app_update_signing_message(format_name: str, key_id: str, payload: object) -> bytes:
    """Return the exact bytes covered by the Ed25519 signature."""
    return canonical_json_bytes({"format": format_name, "key_id": key_id, "payload": payload})


def _require_object(value: object, label: str) -> dict[str, Any]:
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise _fail(f"{label} يجب أن يكون كائن JSON")
    return value


def _check_keys(
    value: Mapping[str, Any],
    *,
    label: str,
    required: Iterable[str],
    optional: Iterable[str] = (),
) -> None:
    allowed = set(required) | set(optional)
    missing = [name for name in required if name not in value]
    if missing:
        raise _fail(f"{label}: حقول مطلوبة مفقودة ({', '.join(missing)})")
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise _fail(f"{label}: حقول غير معروفة ({', '.join(unknown)})")


def _strict_int(value: object, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise _fail(f"{label} يجب أن يكون عددًا صحيحًا")
    return value


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise _fail(f"مفتاح JSON مكرر: {key}")
        result[key] = value
    return result


def validate_version(value: object, label: str = "إصدار التحديث") -> str:
    """Validate and return a dotted numeric application version."""
    if not isinstance(value, str):
        raise _fail(f"{label} يجب أن يكون نصًا")
    cleaned = value.strip()
    if not cleaned:
        raise _fail(f"{label} مطلوب")
    if len(cleaned) > MAX_VERSION_LENGTH:
        raise _fail(f"{label} أطول من الحد المسموح ({MAX_VERSION_LENGTH})")
    if not _VERSION_PATTERN.match(cleaned):
        raise _fail(f"{label} غير صالح: {cleaned!r} — استخدم صيغة مثل 0.1.0")
    return cleaned


def parse_version(value: object, label: str = "إصدار التحديث") -> tuple[int, int, int, int]:
    cleaned = validate_version(value, label)
    parts = [int(part) for part in cleaned.split(".")]
    while len(parts) < 4:
        parts.append(0)
    return (parts[0], parts[1], parts[2], parts[3])


def compare_versions(left: str, right: str) -> int:
    """Compare two application versions; returns -1, 0 or 1."""
    left_key = parse_version(left, "الإصدار الأول")
    right_key = parse_version(right, "الإصدار الثاني")
    if left_key < right_key:
        return -1
    if left_key > right_key:
        return 1
    return 0


def validate_release_date(value: object) -> str:
    if not isinstance(value, str):
        raise _fail("تاريخ الإصدار يجب أن يكون نصًا بصيغة YYYY-MM-DD")
    cleaned = value.strip()
    if len(cleaned) != 10:
        raise _fail("تاريخ الإصدار يجب أن يكون بصيغة YYYY-MM-DD")
    try:
        parsed = date.fromisoformat(cleaned)
    except ValueError as exc:
        raise _fail(f"تاريخ الإصدار غير صالح: {cleaned}") from exc
    return parsed.isoformat()


def validate_release_notes(value: object) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise _fail("ملاحظات الإصدار يجب أن تكون نصًا")
    cleaned = value.replace("\r\n", "\n").replace("\r", "\n").strip()
    if len(cleaned) > MAX_RELEASE_NOTES_LENGTH:
        raise _fail(
            f"ملاحظات الإصدار أطول من الحد المسموح ({MAX_RELEASE_NOTES_LENGTH} حرفًا)"
        )
    for ch in cleaned:
        if ord(ch) < 32 and ch not in {"\n", "\t"}:
            raise _fail("ملاحظات الإصدار تحتوي على أحرف تحكم غير صالحة")
    return cleaned


def validate_update_relative_path(raw: object) -> str:
    """Validate a manifest/ZIP relative path and return it unchanged.

    Paths must use ``/`` separators, stay relative and cannot use ``..``,
    drive letters, Windows-reserved names or characters.
    """
    if not isinstance(raw, str):
        raise _fail("مسار الملف داخل التحديث يجب أن يكون نصًا")
    path = raw
    if not path:
        raise _fail("مسار الملف داخل التحديث مطلوب")
    if len(path) > MAX_UPDATE_PATH_LENGTH:
        raise _fail(f"مسار الملف داخل التحديث أطول من الحد المسموح: {path[:80]}…")
    if path != path.strip():
        raise _fail(f"مسار الملف يبدأ أو ينتهي بمسافات: {path!r}")
    if "\\" in path:
        raise _fail(f"مسار الملف يجب أن يستخدم الشرطة المائلة / فقط: {path}")
    if path.startswith("/") or path.endswith("/"):
        raise _fail(f"مسار الملف يجب أن يكون نسبيًا وليس مجلدًا: {path}")
    if "//" in path:
        raise _fail(f"مسار الملف يحتوي على فاصل فارغ: {path}")
    if ":" in path:
        raise _fail(f"مسار الملف يحتوي على محرف غير صالح (:): {path}")
    segments = path.split("/")
    for segment in segments:
        if segment in {"", ".", ".."}:
            raise _fail(f"مسار الملف يحتوي على جزء غير آمن: {path}")
        if any(ch in _INVALID_WINDOWS_CHARS or ord(ch) < 32 for ch in segment):
            raise _fail(f"مسار الملف يحتوي على محرف غير صالح: {path}")
        if segment.endswith((".", " ")):
            raise _fail(f"مسار الملف ينتهي بنقطة أو مسافة: {path}")
        base = segment.split(".", 1)[0].upper()
        if segment.upper() in _RESERVED_WINDOWS_NAMES or base in _RESERVED_WINDOWS_NAMES:
            raise _fail(f"مسار الملف يستخدم اسمًا محجوزًا في Windows: {path}")
    return path


def forbidden_update_path_reason(path: str) -> str | None:
    """Return an Arabic reason when ``path`` looks like data/local settings."""
    segments = path.split("/")
    lowered = [segment.casefold() for segment in segments]
    if any(segment == "programdata" for segment in lowered):
        return "المسار يشير إلى مجلد بيانات ProgramData"
    if lowered[0] in _FORBIDDEN_TOP_LEVEL_DIRECTORIES:
        return f"المسار داخل مجلد محلي/محمي غير مسموح: {segments[0]}"
    name = lowered[-1]
    if name in _FORBIDDEN_FILE_NAMES:
        return f"الملف يبدو كبيانات أو إعدادات محلية: {segments[-1]}"
    if name.startswith("pharmadesk.db"):
        return f"الملف يبدو كقاعدة بيانات PharmaDesk: {segments[-1]}"
    if name.startswith(".acl-"):
        return f"الملف يبدو كعلامة أذونات محلية: {segments[-1]}"
    for suffix in _FORBIDDEN_SUFFIXES:
        if name.endswith(suffix):
            return f"الملف يبدو كبيانات أو إعدادات محلية ({suffix}): {segments[-1]}"
    return None


def validate_update_path(raw: object) -> str:
    """Validate a manifest path including forbidden data/settings rules."""
    path = validate_update_relative_path(raw)
    reason = forbidden_update_path_reason(path)
    if reason is not None:
        raise _fail(f"مسار غير مسموح داخل حزمة التحديث: {path} — {reason}")
    return path


def validate_manifest_file_set(entries: Iterable[UpdateFileEntry]) -> tuple[UpdateFileEntry, ...]:
    """Check uniqueness, parent/child conflicts and required executables."""
    result: list[UpdateFileEntry] = []
    seen_files: set[str] = set()
    seen_dirs: set[str] = set()
    for entry in entries:
        key = entry.path.casefold()
        if key in seen_files:
            raise _fail(f"مسار الملف مكرر في البيان: {entry.path}")
        if key in seen_dirs:
            raise _fail(f"المسار مستخدم كملف ومجلد في الوقت نفسه: {entry.path}")
        parts = key.split("/")
        for index in range(1, len(parts)):
            parent = "/".join(parts[:index])
            if parent in seen_files:
                raise _fail(f"المسار مستخدم كملف ومجلد في الوقت نفسه: {entry.path}")
            seen_dirs.add(parent)
        seen_files.add(key)
        result.append(entry)
    lowered = {entry.path.casefold() for entry in result}
    missing = [
        executable
        for executable in REQUIRED_UPDATE_EXECUTABLES
        if executable.casefold() not in lowered
    ]
    if missing:
        raise _fail(
            "حزمة التحديث يجب أن تحتوي على الملفات التنفيذية المطلوبة في الجذر: "
            + "، ".join(missing)
        )
    return tuple(result)


def _parse_file_entry(raw: object, index: int) -> UpdateFileEntry:
    label = f"ملف التحديث رقم {index}"
    data = _require_object(raw, label)
    _check_keys(data, label=label, required=("path", "sha256", "size"))
    path = validate_update_path(data["path"])
    digest = data["sha256"]
    if not isinstance(digest, str):
        raise _fail(f"{label}: بصمة SHA-256 يجب أن تكون نصًا")
    cleaned_digest = digest.strip().lower()
    if not _HEX_PATTERN.match(cleaned_digest):
        raise _fail(f"{label}: بصمة SHA-256 يجب أن تكون 64 حرف hex")
    size = _strict_int(data["size"], f"{label}: الحجم")
    if size < 0:
        raise _fail(f"{label}: الحجم لا يكون سالبًا")
    if size > MAX_UPDATE_FILE_BYTES:
        raise _fail(f"{label}: الحجم أكبر من الحد المسموح للملف الواحد")
    return UpdateFileEntry(path=path, sha256=cleaned_digest, size=size)


def parse_manifest_payload(payload: object) -> AppUpdateManifest:
    """Validate and parse the signed manifest payload strictly."""
    data = _require_object(payload, "حمولة بيان التحديث")
    _check_keys(
        data,
        label="حمولة بيان التحديث",
        required=("schema_version", "version", "release_date", "release_notes", "files"),
    )
    schema_version = _strict_int(data["schema_version"], "إصدار مخطط بيان التحديث")
    if schema_version != UPDATE_SCHEMA_VERSION:
        raise _fail(
            f"إصدار مخطط بيان التحديث غير مدعوم: {schema_version} "
            f"(المطلوب {UPDATE_SCHEMA_VERSION})"
        )
    version = validate_version(data["version"])
    release_date = validate_release_date(data["release_date"])
    release_notes = validate_release_notes(data["release_notes"])
    files_raw = data["files"]
    if not isinstance(files_raw, list):
        raise _fail("قائمة ملفات التحديث يجب أن تكون قائمة")
    if not files_raw:
        raise _fail("حزمة التحديث يجب أن تحتوي على ملف واحد على الأقل")
    if len(files_raw) > MAX_UPDATE_FILES:
        raise _fail("عدد ملفات التحديث أكبر من الحد المسموح")
    entries = [_parse_file_entry(raw, index) for index, raw in enumerate(files_raw, start=1)]
    entries_tuple = validate_manifest_file_set(entries)
    total = sum(entry.size for entry in entries_tuple)
    if total > MAX_UPDATE_TOTAL_BYTES:
        raise _fail("الحجم الإجمالي لملفات التحديث أكبر من الحد المسموح")
    return AppUpdateManifest(
        version=version,
        release_date=release_date,
        release_notes=release_notes,
        files=entries_tuple,
        schema_version=schema_version,
    )


def manifest_to_payload(manifest: AppUpdateManifest) -> dict[str, Any]:
    """Serialize ``manifest`` to its canonical dictionary, validating strictly."""
    if not isinstance(manifest, AppUpdateManifest):
        raise _fail("بيان التحديث يجب أن يكون AppUpdateManifest")
    if isinstance(manifest.schema_version, bool) or not isinstance(manifest.schema_version, int):
        raise _fail("إصدار مخطط بيان التحديث يجب أن يكون عددًا صحيحًا")
    if manifest.schema_version != UPDATE_SCHEMA_VERSION:
        raise _fail(
            f"إصدار مخطط بيان التحديث غير مدعوم: {manifest.schema_version} "
            f"(المطلوب {UPDATE_SCHEMA_VERSION})"
        )
    files = tuple(manifest.files)
    payload: dict[str, Any] = {
        "schema_version": manifest.schema_version,
        "version": validate_version(manifest.version),
        "release_date": validate_release_date(manifest.release_date),
        "release_notes": validate_release_notes(manifest.release_notes),
        "files": [
            {
                "path": validate_update_path(entry.path),
                "sha256": entry.sha256.strip().lower(),
                "size": _strict_int(entry.size, f"حجم الملف {entry.path}"),
            }
            for entry in sorted(files, key=lambda item: item.path)
        ],
    }
    parse_manifest_payload(payload)
    return payload


def build_manifest_envelope(
    manifest: AppUpdateManifest,
    *,
    key_id: str,
    signature_hex: str,
) -> dict[str, Any]:
    """Assemble the canonical envelope dictionary for a signed manifest."""
    if not isinstance(key_id, str) or not key_id.strip():
        raise _fail("معرّف المفتاح مطلوب لتوقيع بيان التحديث")
    signature = signature_hex.strip().lower()
    if len(signature) != 128 or any(ch not in "0123456789abcdef" for ch in signature):
        raise _fail("توقيع البيان يجب أن يكون 64 بايت بصيغة hex")
    payload = manifest_to_payload(manifest)
    return {
        "format": UPDATE_FORMAT,
        "key_id": key_id.strip(),
        "payload": payload,
        "signature": signature,
    }


def load_manifest_envelope(data: bytes | str) -> dict[str, Any]:
    """Decode a manifest envelope JSON document, rejecting duplicate keys."""
    if isinstance(data, bytes):
        if len(data) > MAX_MANIFEST_BYTES:
            raise _fail("حجم ملف بيان التحديث أكبر من الحد المسموح")
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise _fail("ملف بيان التحديث ليس UTF-8 صالحًا") from exc
    elif isinstance(data, str):
        if len(data.encode("utf-8")) > MAX_MANIFEST_BYTES:
            raise _fail("حجم ملف بيان التحديث أكبر من الحد المسموح")
        text = data
    else:
        raise _fail("بيانات بيان التحديث يجب أن تكون نصًا أو bytes")
    def reject_constant(value: str) -> Any:
        raise _fail(f"قيمة JSON غير صالحة في بيان التحديث: {value}")

    try:
        parsed = json.loads(
            text,
            object_pairs_hook=_no_duplicate_keys,
            parse_constant=reject_constant,
        )
    except AppUpdateError:
        raise
    except json.JSONDecodeError as exc:
        raise _fail(f"ملف بيان التحديث ليس JSON صالحًا: {exc.msg}") from exc
    raw = _require_object(parsed, "غلاف بيان التحديث")
    _check_keys(
        raw,
        label="غلاف بيان التحديث",
        required=("format", "key_id", "payload", "signature"),
    )
    if raw["format"] != UPDATE_FORMAT:
        raise _fail(f"صيغة غلاف بيان التحديث غير مدعومة: {raw['format']!r}")
    key_id = raw["key_id"]
    if not isinstance(key_id, str) or not key_id.strip():
        raise _fail("معرّف المفتاح مطلوب في غلاف بيان التحديث")
    signature = raw["signature"]
    if not isinstance(signature, str):
        raise _fail("توقيع البيان يجب أن يكون نصًا")
    signature = signature.strip().lower()
    if len(signature) != 128 or any(ch not in "0123456789abcdef" for ch in signature):
        raise _fail("توقيع البيان يجب أن يكون 64 بايت بصيغة hex")
    if not isinstance(raw["payload"], dict):
        raise _fail("حمولة بيان التحديث يجب أن تكون كائن JSON")
    raw["key_id"] = key_id.strip()
    raw["signature"] = signature
    return raw


__all__ = [
    "MAX_MANIFEST_BYTES",
    "MAX_PACKAGE_BYTES",
    "MAX_RELEASE_NOTES_LENGTH",
    "MAX_UPDATE_FILES",
    "MAX_UPDATE_FILE_BYTES",
    "MAX_UPDATE_PATH_LENGTH",
    "MAX_UPDATE_TOTAL_BYTES",
    "MAX_VERSION_LENGTH",
    "REQUIRED_UPDATE_EXECUTABLES",
    "ROLLBACK_DIR_NAME",
    "UPDATE_FORMAT",
    "UPDATE_MANIFEST_NAME",
    "UPDATE_PACKAGE_EXTENSION",
    "UPDATE_SCHEMA_VERSION",
    "AppUpdateError",
    "AppUpdateManifest",
    "SignedAppUpdateManifest",
    "UpdateFileEntry",
    "app_update_signing_message",
    "build_manifest_envelope",
    "canonical_json_bytes",
    "canonical_json_text",
    "compare_versions",
    "forbidden_update_path_reason",
    "load_manifest_envelope",
    "manifest_to_payload",
    "parse_manifest_payload",
    "parse_version",
    "validate_manifest_file_set",
    "validate_release_date",
    "validate_release_notes",
    "validate_update_path",
    "validate_update_relative_path",
    "validate_version",
]
