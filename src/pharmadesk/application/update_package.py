"""Signed application update package I/O, verification and safe extraction.

The pure :mod:`pharmadesk.domain.app_update` module defines the manifest grammar
and path rules.  This module adds Ed25519 signing for offline tooling/tests,
streaming verification of every entry in the update ZIP and extraction with a
second size/hash check so a file can never be written without being verified.
"""

from __future__ import annotations

import hashlib
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pharmadesk.application.errors import ValidationError
from pharmadesk.application.update_keys import UpdateKeyring
from pharmadesk.domain import ed25519
from pharmadesk.domain.app_update import (
    MAX_MANIFEST_BYTES,
    MAX_PACKAGE_BYTES,
    MAX_UPDATE_FILES,
    UPDATE_FORMAT,
    UPDATE_MANIFEST_NAME,
    UPDATE_PACKAGE_EXTENSION,
    AppUpdateError,
    AppUpdateManifest,
    SignedAppUpdateManifest,
    UpdateFileEntry,
    app_update_signing_message,
    build_manifest_envelope,
    canonical_json_bytes,
    canonical_json_text,
    load_manifest_envelope,
    manifest_to_payload,
    parse_manifest_payload,
    validate_update_relative_path,
)

_CHUNK_SIZE = 1024 * 1024
_ED25519_SIGNATURE_BYTES = 64
_ALLOWED_COMPRESSION = (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)


class AppUpdateVerificationError(ValidationError, ValueError):
    """A signed update package is malformed, untrusted or fails verification."""

    code = "app_update"


@dataclass(frozen=True, slots=True)
class VerifiedUpdatePackage:
    """A fully verified update archive and its signed manifest."""

    path: Path
    size_bytes: int
    sha256: str
    signed_manifest: SignedAppUpdateManifest

    @property
    def manifest(self) -> AppUpdateManifest:
        return self.signed_manifest.manifest

    @property
    def key_id(self) -> str:
        return self.signed_manifest.key_id

    @property
    def version(self) -> str:
        return self.manifest.version

    @property
    def manifest_sha256(self) -> str:
        return self.signed_manifest.envelope_sha256


def _verification_error(message: str) -> AppUpdateVerificationError:
    return AppUpdateVerificationError(message)


def _wrap_domain_error(exc: AppUpdateError) -> AppUpdateVerificationError:
    return AppUpdateVerificationError(str(exc))


def sign_manifest(
    manifest: AppUpdateManifest,
    *,
    key_id: str,
    seed: bytes,
) -> bytes:
    """Sign ``manifest`` with a 32-byte Ed25519 application-update seed."""
    if not isinstance(seed, bytes) or len(seed) != 32:
        raise _verification_error("بذرة توقيع تحديث البرنامج يجب أن تكون 32 بايت")
    try:
        payload = manifest_to_payload(manifest)
    except AppUpdateError as exc:
        raise _wrap_domain_error(exc) from exc
    message = app_update_signing_message(UPDATE_FORMAT, key_id, payload)
    signature = ed25519.sign(seed, message).hex()
    try:
        envelope = build_manifest_envelope(manifest, key_id=key_id, signature_hex=signature)
    except AppUpdateError as exc:
        raise _wrap_domain_error(exc) from exc
    return canonical_json_bytes(envelope)


def verify_manifest_bytes(
    data: bytes | str,
    keyring: UpdateKeyring,
) -> SignedAppUpdateManifest:
    """Decode, authenticate and strictly validate a signed manifest document."""
    if isinstance(data, bytes) and len(data) > MAX_MANIFEST_BYTES:
        raise _verification_error("حجم ملف بيان التحديث أكبر من الحد المسموح")
    if isinstance(data, str) and len(data.encode("utf-8")) > MAX_MANIFEST_BYTES:
        raise _verification_error("حجم ملف بيان التحديث أكبر من الحد المسموح")
    try:
        envelope = load_manifest_envelope(data)
    except AppUpdateError as exc:
        raise _wrap_domain_error(exc) from exc
    key_id = str(envelope["key_id"])
    if not keyring.has_key(key_id):
        raise _verification_error(
            f"مفتاح توقيع تحديث البرنامج غير معروف: {key_id}. "
            "أضف المفتاح العام الصحيح إلى PHARMADESK_UPDATE_PUBLIC_KEYS ثم أعد المحاولة."
        )
    payload_obj: Any = envelope["payload"]
    message = app_update_signing_message(UPDATE_FORMAT, key_id, payload_obj)
    signature_hex = str(envelope["signature"])
    try:
        signature = bytes.fromhex(signature_hex)
    except ValueError as exc:  # defensive: load_manifest_envelope already validated hex
        raise _verification_error("توقيع بيان التحديث ليس hex صالحًا") from exc
    if len(signature) != _ED25519_SIGNATURE_BYTES or not keyring.verify(key_id, message, signature):
        raise _verification_error(
            "توقيع بيان تحديث البرنامج غير صالح. الملف معدّل أو لا يطابق المفتاح العام المكوّن."
        )
    try:
        manifest = parse_manifest_payload(payload_obj)
    except AppUpdateError as exc:
        raise _wrap_domain_error(exc) from exc
    return SignedAppUpdateManifest(
        format=UPDATE_FORMAT,
        key_id=key_id,
        manifest=manifest,
        signature=signature_hex,
        payload_json=canonical_json_text(payload_obj),
        signing_message=message,
        envelope_json=canonical_json_text(envelope),
    )


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(_CHUNK_SIZE), b""):
            digest.update(chunk)
    return digest.hexdigest()


def compute_package_sha256(path: Path | str) -> str:
    """Return the lowercase SHA-256 of a whole package file."""
    package_path = Path(path)
    try:
        return _file_sha256(package_path)
    except OSError as exc:
        raise _verification_error(f"تعذر قراءة ملف التحديث: {exc}") from exc


def _check_zip_info(info: zipfile.ZipInfo) -> str:
    if info.flag_bits & 0x1:
        raise _verification_error(
            f"ملف التحديث يحتوي على عنصر مشفّر غير مدعوم: {info.filename}"
        )
    try:
        name = validate_update_relative_path(info.filename)
    except AppUpdateError as exc:
        raise _wrap_domain_error(exc) from exc
    if info.is_dir():
        raise _verification_error(f"ملف التحديث لا يجوز أن يحتوي على مجلدات فارغة: {name}")
    unix_mode = (info.external_attr >> 16) & 0o170000
    if unix_mode == 0o120000:
        raise _verification_error(f"ملف التحديث يحتوي على رابط رمزي غير مسموح: {name}")
    if info.compress_type not in _ALLOWED_COMPRESSION:
        raise _verification_error(f"نوع ضغط غير مدعوم في ملف التحديث: {name}")
    return name


def _read_manifest_from_archive(
    archive: zipfile.ZipFile,
    infos: list[zipfile.ZipInfo],
    keyring: UpdateKeyring,
) -> tuple[SignedAppUpdateManifest, zipfile.ZipInfo]:
    manifest_infos = [
        info for info in infos if info.filename.casefold() == UPDATE_MANIFEST_NAME.casefold()
    ]
    if not manifest_infos:
        raise _verification_error(
            f"ملف التحديث لا يحتوي على بيان موقّع ({UPDATE_MANIFEST_NAME})"
        )
    if len(manifest_infos) > 1:
        raise _verification_error("ملف التحديث يحتوي على بيان تحديث مكرر")
    manifest_info = manifest_infos[0]
    if manifest_info.filename != UPDATE_MANIFEST_NAME:
        raise _verification_error(f"اسم بيان التحديث يجب أن يكون {UPDATE_MANIFEST_NAME} بالضبط")
    if manifest_info.is_dir() or manifest_info.file_size > MAX_MANIFEST_BYTES:
        raise _verification_error("حجم ملف بيان التحديث أكبر من الحد المسموح")
    try:
        raw = archive.read(manifest_info)
    except Exception as exc:
        raise _verification_error(f"تعذر قراءة بيان التحديث من الملف: {exc}") from exc
    signed = verify_manifest_bytes(raw, keyring)
    return signed, manifest_info


def _verify_entry_bytes(
    archive: zipfile.ZipFile,
    info: zipfile.ZipInfo,
    entry: UpdateFileEntry,
) -> None:
    if info.file_size != entry.size:
        raise _verification_error(
            f"حجم الملف {entry.path} داخل التحديث لا يطابق البيان "
            f"({info.file_size} بدل {entry.size})"
        )
    digest = hashlib.sha256()
    count = 0
    try:
        with archive.open(info, "r") as source:
            while True:
                chunk = source.read(_CHUNK_SIZE)
                if not chunk:
                    break
                count += len(chunk)
                if count > entry.size:
                    raise _verification_error(
                        f"حجم الملف {entry.path} داخل التحديث أكبر من المعلن في البيان"
                    )
                digest.update(chunk)
    except AppUpdateVerificationError:
        raise
    except Exception as exc:
        raise _verification_error(f"تعذر قراءة الملف {entry.path} من التحديث: {exc}") from exc
    if count != entry.size:
        raise _verification_error(
            f"حجم الملف {entry.path} داخل التحديث لا يطابق البيان "
            f"({count} بدل {entry.size})"
        )
    if digest.hexdigest() != entry.sha256:
        raise _verification_error(f"بصمة SHA-256 للملف {entry.path} لا تطابق البيان الموقّع")


def verify_update_package(
    path: Path | str,
    keyring: UpdateKeyring,
    *,
    expected_sha256: str | None = None,
) -> VerifiedUpdatePackage:
    """Verify signature, file set, sizes and SHA-256 of every entry in a ZIP."""
    package_path = Path(path)
    if package_path.suffix.lower() != UPDATE_PACKAGE_EXTENSION:
        raise _verification_error(
            f"امتداد ملف التحديث يجب أن يكون {UPDATE_PACKAGE_EXTENSION}"
        )
    try:
        size = package_path.stat().st_size
    except OSError as exc:
        raise _verification_error(f"تعذر قراءة ملف التحديث: {exc}") from exc
    if size <= 0:
        raise _verification_error("ملف التحديث فارغ")
    if size > MAX_PACKAGE_BYTES:
        raise _verification_error("حجم ملف التحديث أكبر من الحد المسموح")
    package_sha = compute_package_sha256(package_path)
    if expected_sha256 is not None:
        expected = expected_sha256.strip().lower()
        if len(expected) != 64 or any(ch not in "0123456789abcdef" for ch in expected):
            raise _verification_error("بصمة ملف التحديث المتوقعة غير صالحة")
        if package_sha != expected:
            raise _verification_error(
                "بصمة ملف التحديث لا تطابق الملف الذي تمت معاينته؛ أعد اختيار الملف."
            )
    try:
        with zipfile.ZipFile(package_path) as archive:
            infos = archive.infolist()
            if len(infos) > MAX_UPDATE_FILES + 1:
                raise _verification_error("عدد عناصر ملف التحديث أكبر من الحد المسموح")
            seen: set[str] = set()
            checked: list[tuple[zipfile.ZipInfo, str]] = []
            for info in infos:
                name = _check_zip_info(info)
                key = name.casefold()
                if key in seen:
                    raise _verification_error(f"ملف التحديث يحتوي على مسار مكرر: {name}")
                seen.add(key)
                checked.append((info, name))
            signed, manifest_info = _read_manifest_from_archive(archive, infos, keyring)
            manifest = signed.manifest
            manifest_key = manifest_info.filename.casefold()
            by_name: dict[str, zipfile.ZipInfo] = {}
            for info, name in checked:
                if name.casefold() == manifest_key:
                    continue
                by_name[name.casefold()] = info
            expected_names = {entry.path.casefold(): entry for entry in manifest.files}
            if len(expected_names) != len(manifest.files):
                raise _verification_error("بيان التحديث يحتوي على مسارات مكررة")
            missing = [
                entry.path
                for entry in manifest.files
                if entry.path.casefold() not in by_name
            ]
            if missing:
                preview = "، ".join(missing[:5])
                raise _verification_error(
                    "ملفات مذكورة في بيان التحديث غير موجودة داخل الملف: " + preview
                )
            extra = [
                info.filename
                for info, name in checked
                if name.casefold() != manifest_key
                and name.casefold() not in expected_names
            ]
            if extra:
                preview = "، ".join(extra[:5])
                raise _verification_error(
                    "ملف التحديث يحتوي على ملفات غير مذكورة في البيان الموقّع: " + preview
                )
            for entry in manifest.files:
                info = by_name[entry.path.casefold()]
                if info.filename != entry.path:
                    raise _verification_error(
                        f"اسم الملف داخل التحديث لا يطابق البيان: {info.filename}"
                    )
                _verify_entry_bytes(archive, info, entry)
    except AppUpdateVerificationError:
        raise
    except (OSError, zipfile.BadZipFile, zipfile.LargeZipFile) as exc:
        raise _verification_error(f"ملف التحديث ليس أرشيف ZIP صالحًا: {exc}") from exc
    return VerifiedUpdatePackage(
        path=package_path,
        size_bytes=size,
        sha256=package_sha,
        signed_manifest=signed,
    )


def _extract_entry(
    archive: zipfile.ZipFile,
    info: zipfile.ZipInfo,
    target: Path,
    entry: UpdateFileEntry,
) -> None:
    digest = hashlib.sha256()
    count = 0
    target.parent.mkdir(parents=True, exist_ok=True)
    with archive.open(info, "r") as source, target.open("xb") as destination:
        while True:
            chunk = source.read(_CHUNK_SIZE)
            if not chunk:
                break
            count += len(chunk)
            if count > entry.size:
                raise _verification_error(
                    f"حجم الملف {entry.path} أثناء الاستخراج أكبر من المعلن في البيان"
                )
            digest.update(chunk)
            destination.write(chunk)
    if count != entry.size or digest.hexdigest() != entry.sha256:
        raise _verification_error(
            f"فشل التحقق من الملف {entry.path} أثناء الاستخراج؛ تم إيقاف التحديث"
        )


def extract_verified_package(
    package_path: Path | str,
    destination: Path | str,
    keyring: UpdateKeyring,
    *,
    expected_sha256: str | None = None,
    verified: VerifiedUpdatePackage | None = None,
) -> VerifiedUpdatePackage:
    """Verify a package and extract it under ``destination`` with re-hashing.

    Every extracted entry is re-read through its ZIP stream and hashed again,
    so a file is never written unless it matches the signed manifest.  On any
    failure the partially extracted files remain for the caller's rollback.
    When ``verified`` is supplied by the caller (after an earlier full
    verification in the same process) the archive hash and signature are not
    verified a second time, but every extracted entry is still re-hashed.
    """
    if verified is None:
        verified = verify_update_package(
            package_path, keyring, expected_sha256=expected_sha256
        )
    else:
        if Path(package_path).resolve() != verified.path.resolve():
            raise _verification_error("ملف التحديث الذي تم التحقق منه لا يطابق الملف المطلوب")
        if expected_sha256 is not None and expected_sha256.strip().lower() != verified.sha256:
            raise _verification_error("بصمة ملف التحديث المتوقعة لا تطابق الملف الذي تم التحقق منه")
    destination_root = Path(destination)
    destination_root.mkdir(parents=True, exist_ok=True)
    manifest = verified.manifest
    entries_by_name = {entry.path.casefold(): entry for entry in manifest.files}
    try:
        with zipfile.ZipFile(verified.path) as archive:
            infos = archive.infolist()
            for info in infos:
                if info.filename.casefold() == UPDATE_MANIFEST_NAME.casefold():
                    continue
                entry = entries_by_name.get(info.filename.casefold())
                if entry is None or info.filename != entry.path:
                    raise _verification_error(
                        f"ملف غير متوقع أثناء الاستخراج: {info.filename}"
                    )
                target = destination_root.joinpath(*entry.path.split("/"))
                _extract_entry(archive, info, target, entry)
    except AppUpdateVerificationError:
        raise
    except (OSError, zipfile.BadZipFile, zipfile.LargeZipFile) as exc:
        raise _verification_error(f"تعذر استخراج ملف التحديث: {exc}") from exc
    return verified


__all__ = [
    "AppUpdateVerificationError",
    "VerifiedUpdatePackage",
    "compute_package_sha256",
    "extract_verified_package",
    "sign_manifest",
    "verify_manifest_bytes",
    "verify_update_package",
]
