"""Runtime keyring for signed master-catalogue packages.

Catalogue packages are verified with a **separate** Ed25519 key that is never
the offline licence key.  The production catalogue public key is embedded in
``CATALOG_PUBLIC_KEYS`` below so installed applications can verify signed
packages out of the box.  Operators can add or override trusted public keys at
runtime through the ``CATALOG_PUBLIC_KEYS`` environment variable, either as a
JSON object::

    CATALOG_PUBLIC_KEYS={"catalog-2026":"<64 hex chars>"}

or as comma/semicolon/newline-separated ``key_id=<64 hex chars>`` entries::

    CATALOG_PUBLIC_KEYS=catalog-2026=<hex>,catalog-2025=<hex>

Environment entries are merged with the embedded keys and override the same
key id when both define it.  Any malformed entry, duplicate key id, invalid key
length or any key equal to the offline licence public key is rejected rather
than silently ignored.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

from pharmadesk.application.errors import ValidationError
from pharmadesk.application.license_key import PUBLIC_KEY_HEX
from pharmadesk.domain.ed25519 import verify

ENV_CATALOG_PUBLIC_KEYS = "CATALOG_PUBLIC_KEYS"
# Production catalogue verification key (public only; the private seed stays
# offline under owner-tools/private-keys/ and is never shipped).
CATALOG_PUBLIC_KEYS = {
    "catalog-2026": "f12edb36d7dfb340d1d0d24e8bf30c4b0ae235d4104d6235f9994dde163fcdf1",
}
_KEY_ID_PATTERN = re.compile(r"^[^\s=,;]+$")
_HEX_PATTERN = re.compile(r"^[0-9a-f]{64}$")
_LICENSE_PUBLIC_KEY = bytes.fromhex(PUBLIC_KEY_HEX)


class CatalogKeyError(ValidationError, ValueError):
    """The configured catalogue keyring is missing or malformed."""

    code = "catalog_key"


def _key_id(value: object, label: str) -> str:
    if not isinstance(value, str):
        raise CatalogKeyError(f"{label}: معرّف المفتاح يجب أن يكون نصًا")
    cleaned = value.strip()
    if not cleaned:
        raise CatalogKeyError(f"{label}: معرّف المفتاح مطلوب")
    if len(cleaned) > 80:
        raise CatalogKeyError(f"{label}: معرّف المفتاح أطول من 80 حرفًا")
    if not _KEY_ID_PATTERN.match(cleaned):
        raise CatalogKeyError(f"{label}: معرّف المفتاح يحتوي على رموز غير صالحة")
    return cleaned


def _public_key(value: object, label: str) -> bytes:
    if not isinstance(value, str):
        raise CatalogKeyError(f"{label}: المفتاح العام يجب أن يكون نصًا بصيغة hex")
    cleaned = value.strip().lower()
    if len(cleaned) != 64:
        raise CatalogKeyError(
            f"{label}: المفتاح العام يجب أن يكون 32 بايت (64 حرف hex)، الطول الحالي {len(cleaned)}"
        )
    if not _HEX_PATTERN.match(cleaned):
        raise CatalogKeyError(f"{label}: المفتاح العام يحتوي على رموز hex غير صالحة")
    key = bytes.fromhex(cleaned)
    if key == _LICENSE_PUBLIC_KEY:
        raise CatalogKeyError(
            f"{label}: لا يجوز إعادة استخدام مفتاح الترخيص كمفتاح توقيع لحزم دليل الأدوية"
        )
    return key


def _duplicate_hook(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise CatalogKeyError(f"معرّف المفتاح مكرر في CATALOG_PUBLIC_KEYS: {key}")
        result[key] = value
    return result


def parse_catalog_public_keys(raw: str | None) -> dict[str, bytes]:
    """Parse the environment value into an ordered mapping ``key_id -> key``.

    Returns an empty mapping for ``None`` or whitespace-only input.
    """
    if raw is None or not raw.strip():
        return {}
    stripped = raw.strip()
    entries: list[tuple[str, object]] = []
    if stripped.startswith("{"):
        try:
            parsed = json.loads(stripped, object_pairs_hook=_duplicate_hook)
        except CatalogKeyError:
            raise
        except json.JSONDecodeError as exc:
            raise CatalogKeyError(f"CATALOG_PUBLIC_KEYS ليس JSON صالحًا: {exc.msg}") from exc
        if not isinstance(parsed, dict):
            raise CatalogKeyError("CATALOG_PUBLIC_KEYS يجب أن يكون كائن JSON")
        for key, value in parsed.items():
            entries.append((key, value))
    else:
        for part in re.split(r"[,;\r\n]+", stripped):
            chunk = part.strip()
            if not chunk:
                continue
            if "=" not in chunk:
                raise CatalogKeyError(
                    "صيغة CATALOG_PUBLIC_KEYS غير صالحة؛ استخدم key_id=hex مفصولة بفواصل"
                )
            key, value = chunk.split("=", 1)
            entries.append((key.strip(), value.strip()))
    result: dict[str, bytes] = {}
    for raw_id, raw_key in entries:
        key_id = _key_id(raw_id, "CATALOG_PUBLIC_KEYS")
        label = f"CATALOG_PUBLIC_KEYS[{key_id}]"
        if key_id in result:
            raise CatalogKeyError(f"معرّف المفتاح مكرر في CATALOG_PUBLIC_KEYS: {key_id}")
        result[key_id] = _public_key(raw_key, label)
    return result


@dataclass(frozen=True, slots=True)
class CatalogKeyring:
    """Immutable set of trusted catalogue verification keys."""

    _keys: Mapping[str, bytes] = field(default_factory=lambda: MappingProxyType({}))

    @classmethod
    def empty(cls) -> CatalogKeyring:
        return cls(MappingProxyType({}))

    @classmethod
    def from_mapping(cls, keys: Mapping[str, str | bytes]) -> CatalogKeyring:
        parsed: dict[str, bytes] = {}
        for raw_id, raw_key in keys.items():
            key_id = _key_id(raw_id, "مفاتيح الكتالوج")
            if key_id in parsed:
                raise CatalogKeyError(f"معرّف المفتاح مكرر: {key_id}")
            if isinstance(raw_key, bytes):
                if len(raw_key) != 32:
                    raise CatalogKeyError(f"المفتاح العام للمعرّف {key_id} يجب أن يكون 32 بايت")
                if raw_key == _LICENSE_PUBLIC_KEY:
                    raise CatalogKeyError(
                        "لا يجوز إعادة استخدام مفتاح الترخيص كمفتاح توقيع لحزم دليل الأدوية: "
                        f"{key_id}"
                    )
                parsed[key_id] = raw_key
            else:
                parsed[key_id] = _public_key(raw_key, f"المفتاح {key_id}")
        return cls(MappingProxyType(parsed))

    @classmethod
    def from_raw(cls, raw: str | None) -> CatalogKeyring:
        return cls(MappingProxyType(parse_catalog_public_keys(raw)))

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> CatalogKeyring:
        source = os.environ if env is None else env
        environment_keys = cls.from_raw(source.get(ENV_CATALOG_PUBLIC_KEYS))
        embedded = cls.from_mapping(CATALOG_PUBLIC_KEYS)
        if not environment_keys:
            return embedded
        merged = dict(embedded._keys)
        merged.update(environment_keys._keys)
        return cls(MappingProxyType(merged))

    @property
    def key_ids(self) -> tuple[str, ...]:
        return tuple(self._keys)

    def __len__(self) -> int:
        return len(self._keys)

    def __bool__(self) -> bool:
        return bool(self._keys)

    def has_key(self, key_id: str) -> bool:
        return key_id in self._keys

    def public_key(self, key_id: str) -> bytes | None:
        return self._keys.get(key_id)

    def verify(self, key_id: str, message: bytes, signature: bytes) -> bool:
        key = self._keys.get(key_id)
        if key is None:
            return False
        return verify(key, message, signature)


__all__ = [
    "CATALOG_PUBLIC_KEYS",
    "ENV_CATALOG_PUBLIC_KEYS",
    "CatalogKeyError",
    "CatalogKeyring",
    "parse_catalog_public_keys",
]
