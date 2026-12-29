"""Build and sign a manual application update ZIP from a PyInstaller bundle."""

from __future__ import annotations

import hashlib
import os
import uuid
import zipfile
from dataclasses import dataclass
from pathlib import Path

from pharmadesk.application.update_keys import UpdateKeyring
from pharmadesk.application.update_package import (
    compute_package_sha256,
    sign_manifest,
    verify_update_package,
)
from pharmadesk.domain.app_update import (
    UPDATE_MANIFEST_NAME,
    UPDATE_PACKAGE_EXTENSION,
    AppUpdateError,
    AppUpdateManifest,
    UpdateFileEntry,
    manifest_to_payload,
    parse_manifest_payload,
    validate_release_date,
    validate_release_notes,
    validate_update_path,
    validate_version,
)

from .errors import UpdateBuilderError
from .keygen import public_key_hex_from_seed, validate_key_id

_CHUNK_SIZE = 1024 * 1024


@dataclass(frozen=True, slots=True)
class UpdateBuildResult:
    output_path: Path
    version: str
    release_date: str
    release_notes: str
    file_count: int
    total_bytes: int
    package_size: int
    package_sha256: str
    manifest_sha256: str
    key_id: str
    public_key_hex: str


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(_CHUNK_SIZE), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _is_reparse(path: Path) -> bool:
    try:
        return path.is_symlink() or path.is_junction()
    except OSError:
        return True


def _collect_source_files(source_dir: Path) -> list[tuple[UpdateFileEntry, Path]]:
    collected: list[tuple[UpdateFileEntry, Path]] = []
    for root, dirnames, filenames in os.walk(source_dir, followlinks=False):
        dirnames.sort()
        filenames.sort()
        root_path = Path(root)
        for dirname in list(dirnames):
            candidate = root_path / dirname
            if _is_reparse(candidate):
                relative = candidate.relative_to(source_dir).as_posix()
                raise UpdateBuilderError(
                    f"مجلد مصدر التحديث يحتوي على رابط أو Junction غير مسموح: {relative}"
                )
        for filename in filenames:
            file_path = root_path / filename
            if _is_reparse(file_path):
                relative = file_path.relative_to(source_dir).as_posix()
                raise UpdateBuilderError(
                    f"مصدر التحديث يحتوي على رابط رمزي غير مسموح: {relative}"
                )
            relative = file_path.relative_to(source_dir).as_posix()
            if relative.casefold() == UPDATE_MANIFEST_NAME.casefold():
                raise UpdateBuilderError(
                    "مجلد مصدر التحديث يحتوي على update-manifest.json قديم؛ أعد بناء التطبيق أولًا."
                )
            try:
                validated = validate_update_path(relative)
                size = file_path.stat().st_size
                digest = _sha256_file(file_path)
            except AppUpdateError as exc:
                raise UpdateBuilderError(
                    f"ملف غير مسموح داخل مصدر التحديث ({relative}): {exc}"
                ) from exc
            except OSError as exc:
                raise UpdateBuilderError(f"تعذر قراءة ملف المصدر {relative}: {exc}") from exc
            collected.append(
                (
                    UpdateFileEntry(path=validated, sha256=digest, size=size),
                    file_path,
                )
            )
    if not collected:
        raise UpdateBuilderError("مجلد مصدر التحديث فارغ")
    collected.sort(key=lambda item: item[0].path)
    return collected


def build_update_package(
    source_dir: Path | str,
    *,
    version: str,
    release_date: str,
    release_notes: str,
    key_id: str,
    seed: bytes,
    output_path: Path | str,
) -> UpdateBuildResult:
    """Collect ``source_dir``, sign its manifest and write a verified update ZIP."""
    source = Path(source_dir)
    if not source.exists() or not source.is_dir():
        raise UpdateBuilderError(f"مجلد مصدر التحديث غير موجود: {source}")
    if _is_reparse(source):
        raise UpdateBuilderError(f"مجلد مصدر التحديث رابط أو Junction غير مسموح: {source}")
    cleaned_key_id = validate_key_id(key_id)
    cleaned_version = validate_version(version)
    cleaned_date = validate_release_date(release_date)
    cleaned_notes = validate_release_notes(release_notes)
    if not isinstance(seed, bytes) or len(seed) != 32:
        raise UpdateBuilderError("بذرة توقيع تحديث البرنامج يجب أن تكون 32 بايت")
    cleaned_seed_public = public_key_hex_from_seed(seed)
    output = Path(output_path)
    if output.suffix.lower() != UPDATE_PACKAGE_EXTENSION:
        raise UpdateBuilderError(
            f"امتداد ملف التحديث الناتج يجب أن يكون {UPDATE_PACKAGE_EXTENSION}"
        )
    source_resolved = source.resolve()
    output_resolved = output.resolve()
    if output_resolved == source_resolved or source_resolved in output_resolved.parents:
        raise UpdateBuilderError("لا يجوز كتابة ملف التحديث داخل مجلد مصدر التحديث نفسه")

    entries = _collect_source_files(source)
    manifest = AppUpdateManifest(
        version=cleaned_version,
        release_date=cleaned_date,
        release_notes=cleaned_notes,
        files=tuple(entry for entry, _path in entries),
    )
    try:
        parse_manifest_payload(manifest_to_payload(manifest))
        manifest_bytes = sign_manifest(manifest, key_id=cleaned_key_id, seed=seed)
    except AppUpdateError as exc:
        raise UpdateBuilderError(f"بيان التحديث غير صالح: {exc}") from exc

    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_name(f".{output.name}.{uuid.uuid4().hex}.tmp.zip")
    try:
        with zipfile.ZipFile(
            temporary,
            "w",
            compression=zipfile.ZIP_DEFLATED,
            compresslevel=6,
        ) as archive:
            archive.writestr(UPDATE_MANIFEST_NAME, manifest_bytes)
            for entry, file_path in entries:
                archive.write(file_path, arcname=entry.path)
        keyring = UpdateKeyring.from_mapping({cleaned_key_id: cleaned_seed_public})
        verified = verify_update_package(temporary, keyring)
        if verified.version != cleaned_version:
            raise UpdateBuilderError("إصدار بيان التحديث الناتج لا يطابق الإصدار المطلوب")
        package_sha = compute_package_sha256(temporary)
        package_size = temporary.stat().st_size
        os.replace(temporary, output)
    except UpdateBuilderError:
        temporary.unlink(missing_ok=True)
        raise
    except Exception as exc:
        temporary.unlink(missing_ok=True)
        raise UpdateBuilderError(f"تعذر إنشاء ملف التحديث والتحقق منه: {exc}") from exc
    return UpdateBuildResult(
        output_path=output,
        version=cleaned_version,
        release_date=cleaned_date,
        release_notes=cleaned_notes,
        file_count=len(entries),
        total_bytes=sum(entry.size for entry, _path in entries),
        package_size=package_size,
        package_sha256=package_sha,
        manifest_sha256=verified.manifest_sha256,
        key_id=cleaned_key_id,
        public_key_hex=cleaned_seed_public,
    )


__all__ = ["UpdateBuildResult", "build_update_package"]
