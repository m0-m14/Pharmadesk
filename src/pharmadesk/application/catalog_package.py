"""Signed catalogue package I/O and Ed25519 verification.

The pure ``pharmadesk.domain.catalog_package`` module defines the payload and
envelope grammar.  This application module adds filesystem helpers, signature
creation for offline tooling/tests, and verification against a
:class:`~pharmadesk.application.catalog_keys.CatalogKeyring`.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from pharmadesk.application.catalog_keys import CatalogKeyring
from pharmadesk.application.errors import ValidationError
from pharmadesk.domain import ed25519
from pharmadesk.domain.catalog_package import (
    MAX_PACKAGE_BYTES,
    PACKAGE_EXTENSION,
    PACKAGE_FORMAT,
    CatalogPackage,
    CatalogPackageError,
    SignedCatalogPackage,
    build_envelope,
    canonical_json_bytes,
    canonical_json_text,
    load_envelope,
    package_signing_message,
    package_to_payload,
    parse_package_payload,
)

_ED25519_SIGNATURE_BYTES = 64


class CatalogPackageVerificationError(ValidationError, ValueError):
    """A signed catalogue package is malformed, untrusted or fails validation."""

    code = "catalog_package"


def _verification_error(message: str) -> CatalogPackageVerificationError:
    return CatalogPackageVerificationError(message)


def _wrap_domain_error(exc: CatalogPackageError) -> CatalogPackageVerificationError:
    return CatalogPackageVerificationError(str(exc))


def sign_package(
    package: CatalogPackage,
    *,
    key_id: str,
    seed: bytes,
) -> bytes:
    """Sign ``package`` with a 32-byte Ed25519 catalogue seed.

    Only offline owner tooling and tests call this.  The matching public key
    must be trusted in :mod:`pharmadesk.application.catalog_keys`
    (``CATALOG_PUBLIC_KEYS``).
    """
    if not isinstance(seed, bytes) or len(seed) != 32:
        raise CatalogPackageVerificationError("بذرة توقيع الحزمة يجب أن تكون 32 بايت")
    try:
        payload = package_to_payload(package)
    except CatalogPackageError as exc:
        raise _wrap_domain_error(exc) from exc
    message = package_signing_message(PACKAGE_FORMAT, key_id, payload)
    signature = ed25519.sign(seed, message).hex()
    try:
        envelope = build_envelope(package, key_id=key_id, signature_hex=signature)
    except CatalogPackageError as exc:
        raise _wrap_domain_error(exc) from exc
    return canonical_json_bytes(envelope)


def verify_package_bytes(
    data: bytes | str,
    keyring: CatalogKeyring,
) -> SignedCatalogPackage:
    """Decode, authenticate and strictly validate a signed package document."""
    if isinstance(data, bytes) and len(data) > MAX_PACKAGE_BYTES:
        raise _verification_error(
            f"حجم ملف الحزمة أكبر من الحد المسموح ({MAX_PACKAGE_BYTES // (1024 * 1024)} ميجابايت)"
        )
    if isinstance(data, str) and len(data.encode("utf-8")) > MAX_PACKAGE_BYTES:
        raise _verification_error(
            f"حجم ملف الحزمة أكبر من الحد المسموح ({MAX_PACKAGE_BYTES // (1024 * 1024)} ميجابايت)"
        )
    try:
        envelope = load_envelope(data)
    except CatalogPackageError as exc:
        raise _wrap_domain_error(exc) from exc
    key_id = str(envelope["key_id"])
    if not keyring.has_key(key_id):
        raise _verification_error(
            f"مفتاح توقيع الحزمة غير معروف: {key_id}. "
            "أضف المفتاح العام الصحيح إلى CATALOG_PUBLIC_KEYS ثم أعد المحاولة."
        )
    payload_obj: Any = envelope["payload"]
    message = package_signing_message(PACKAGE_FORMAT, key_id, payload_obj)
    signature_hex = str(envelope["signature"])
    try:
        signature = bytes.fromhex(signature_hex)
    except ValueError as exc:  # defensive: load_envelope already validated hex
        raise _verification_error("توقيع الحزمة ليس hex صالحًا") from exc
    if len(signature) != _ED25519_SIGNATURE_BYTES or not keyring.verify(key_id, message, signature):
        raise _verification_error(
            "توقيع الحزمة غير صالح. الملف معدّل أو لا يطابق المفتاح العام المكوّن."
        )
    try:
        package = parse_package_payload(payload_obj)
    except CatalogPackageError as exc:
        raise _wrap_domain_error(exc) from exc
    return SignedCatalogPackage(
        format=PACKAGE_FORMAT,
        key_id=key_id,
        package=package,
        signature=signature_hex,
        payload_json=canonical_json_text(payload_obj),
        signing_message=message,
        envelope_json=canonical_json_text(envelope),
    )


def _check_extension(path: Path) -> None:
    if path.suffix.lower() != PACKAGE_EXTENSION:
        raise _verification_error(f"امتداد ملف الحزمة يجب أن يكون {PACKAGE_EXTENSION}")


def read_package_file(path: Path | str, keyring: CatalogKeyring) -> SignedCatalogPackage:
    """Read and verify a ``.pdcat`` file from disk."""
    file_path = Path(path)
    _check_extension(file_path)
    try:
        size = file_path.stat().st_size
    except OSError as exc:
        raise _verification_error(f"تعذر قراءة ملف الحزمة: {exc}") from exc
    if size > MAX_PACKAGE_BYTES:
        raise _verification_error(
            f"حجم ملف الحزمة أكبر من الحد المسموح ({MAX_PACKAGE_BYTES // (1024 * 1024)} ميجابايت)"
        )
    try:
        data = file_path.read_bytes()
    except OSError as exc:
        raise _verification_error(f"تعذر قراءة ملف الحزمة: {exc}") from exc
    return verify_package_bytes(data, keyring)


def write_package_file(path: Path | str, data: bytes) -> None:
    """Write package bytes to a ``.pdcat`` file (used by tooling/tests)."""
    file_path = Path(path)
    _check_extension(file_path)
    if len(data) > MAX_PACKAGE_BYTES:
        raise _verification_error(
            f"حجم ملف الحزمة أكبر من الحد المسموح ({MAX_PACKAGE_BYTES // (1024 * 1024)} ميجابايت)"
        )
    try:
        file_path.write_bytes(data)
    except OSError as exc:
        raise _verification_error(f"تعذر حفظ ملف الحزمة: {exc}") from exc


__all__ = [
    "CatalogPackageVerificationError",
    "read_package_file",
    "sign_package",
    "verify_package_bytes",
    "write_package_file",
]
