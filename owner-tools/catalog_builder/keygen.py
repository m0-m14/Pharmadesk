"""Dedicated Ed25519 catalogue key generation and loading.

The catalogue signing key is completely separate from the offline licence key.
Its private seed is stored only under ``owner-tools/private-keys/`` and is
never bundled with the application.
"""

from __future__ import annotations

import contextlib
import os
import re
from dataclasses import dataclass
from pathlib import Path

from pharmadesk.application.license_key import PUBLIC_KEY_HEX as LICENSE_PUBLIC_KEY_HEX
from pharmadesk.domain.ed25519 import generate_seed, public_key_from_seed

from .errors import CatalogBuilderError

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_KEY_DIR = ROOT / "owner-tools" / "private-keys"
DEFAULT_CATALOG_SEED_FILE = DEFAULT_KEY_DIR / "catalog_ed25519_private.key"
LICENSE_SEED_FILE = DEFAULT_KEY_DIR / "ed25519_private.key"
DEFAULT_KEY_ID = "catalog-2026"

_LICENSE_PUBLIC_KEY = bytes.fromhex(LICENSE_PUBLIC_KEY_HEX)
_KEY_ID_PATTERN = re.compile(r"^[^\s=,;]+$")


@dataclass(frozen=True, slots=True)
class GeneratedCatalogKey:
    key_id: str
    seed: bytes
    public_key_hex: str
    seed_path: Path


def _same_path(left: Path, right: Path) -> bool:
    return os.path.normcase(str(left.resolve())) == os.path.normcase(str(right.resolve()))


def validate_key_id(key_id: str) -> str:
    cleaned = (key_id or "").strip()
    if not cleaned:
        raise CatalogBuilderError("معرّف المفتاح (--key-id) مطلوب")
    if len(cleaned) > 80:
        raise CatalogBuilderError("معرّف المفتاح أطول من 80 حرفًا")
    if not _KEY_ID_PATTERN.match(cleaned):
        raise CatalogBuilderError("معرّف المفتاح يحتوي على رموز غير صالحة")
    return cleaned


def public_key_hex_from_seed(seed: bytes) -> str:
    """Validate a catalogue seed and return its public key as lowercase hex."""
    if not isinstance(seed, bytes) or len(seed) != 32:
        raise CatalogBuilderError("بذرة توقيع الكتالوج يجب أن تكون 32 بايت")
    public = public_key_from_seed(seed)
    if public == _LICENSE_PUBLIC_KEY:
        raise CatalogBuilderError(
            "لا يجوز استخدام مفتاح الترخيص نفسه لتوقيع حزم دليل الأدوية؛ "
            "ولّد مفتاح كتالوج منفصلًا بالأمر keygen."
        )
    return public.hex()


def format_public_key_lines(key_id: str, public_key_hex: str) -> str:
    """Return ready-to-copy snippets for the runtime catalogue keyring."""
    return (
        "Add to the environment (or deployment configuration):\n"
        f"CATALOG_PUBLIC_KEYS={key_id}={public_key_hex}\n"
        "\n"
        "JSON form:\n"
        f'CATALOG_PUBLIC_KEYS={{"{key_id}":"{public_key_hex}"}}\n'
        "\n"
        "Python snippet for application/catalog_keys.py:\n"
        f'CATALOG_PUBLIC_KEYS = {{"{key_id}": "{public_key_hex}"}}\n'
    )


def generate_catalog_key(
    *,
    key_id: str,
    output_path: Path | str = DEFAULT_CATALOG_SEED_FILE,
    force: bool = False,
) -> GeneratedCatalogKey:
    """Generate a fresh catalogue keypair and save only the private seed to disk."""
    cleaned_key_id = validate_key_id(key_id)
    seed_path = Path(output_path)
    if _same_path(seed_path, LICENSE_SEED_FILE):
        raise CatalogBuilderError(
            "لا يجوز استبدال مفتاح الترخيص الخاص. اختر ملفًا منفصلًا للكتالوج "
            f"(الافتراضي: {DEFAULT_CATALOG_SEED_FILE})."
        )
    if seed_path.exists() and not force:
        raise CatalogBuilderError(
            f"ملف المفتاح الخاص موجود بالفعل: {seed_path}. "
            "استخدم --force فقط إذا كنت متأكدًا من استبداله."
        )
    seed = generate_seed()
    public_hex = public_key_hex_from_seed(seed)
    try:
        seed_path.parent.mkdir(parents=True, exist_ok=True)
        seed_path.write_text(seed.hex() + "\n", encoding="utf-8")
        # Windows ACLs do not map directly to POSIX modes; the directory is
        # already excluded from the application and from git.
        with contextlib.suppress(OSError):
            os.chmod(seed_path, 0o600)
    except OSError as exc:
        raise CatalogBuilderError(f"تعذر حفظ المفتاح الخاص في {seed_path}: {exc}") from exc
    return GeneratedCatalogKey(
        key_id=cleaned_key_id,
        seed=seed,
        public_key_hex=public_hex,
        seed_path=seed_path,
    )


def load_catalog_seed(seed_path: Path | str) -> bytes:
    """Load and validate a 32-byte catalogue private seed."""
    path = Path(seed_path)
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise CatalogBuilderError(f"تعذر قراءة ملف المفتاح الخاص {path}: {exc}") from exc
    if len(raw) != 64:
        raise CatalogBuilderError(
            f"ملف المفتاح الخاص {path} يجب أن يحتوي على 64 حرف hex (32 بايت)"
        )
    try:
        seed = bytes.fromhex(raw)
    except ValueError as exc:
        raise CatalogBuilderError(f"ملف المفتاح الخاص {path} ليس hex صالحًا") from exc
    public_key_hex_from_seed(seed)
    return seed
