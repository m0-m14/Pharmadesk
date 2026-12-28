"""Build, sign and publish catalogue snapshot/delta packages plus manifest."""

from __future__ import annotations

import contextlib
import hashlib
import os
import tempfile
import urllib.parse
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pharmadesk.application.catalog_keys import CatalogKeyError, CatalogKeyring
from pharmadesk.application.catalog_package import (
    CatalogPackageVerificationError,
    read_package_file,
    sign_package,
    verify_package_bytes,
    write_package_file,
)
from pharmadesk.domain.catalog_package import (
    PACKAGE_EXTENSION,
    CatalogPackage,
    CatalogPackageError,
    SignedCatalogPackage,
    load_envelope,
    package_to_payload,
)

from .catalog_data import parse_catalog_rows
from .errors import CatalogBuilderError
from .keygen import public_key_hex_from_seed, validate_key_id
from .manifest import PreparedManifest, prepare_manifest_update
from .spreadsheet import read_spreadsheet

DEFAULT_URL_PREFIX = "/v1/catalog/packages/"


@dataclass(frozen=True, slots=True)
class BuildResult:
    kind: str
    sequence: int
    package_id: str
    created_at: str
    package: CatalogPackage | None
    package_bytes: bytes | None
    output_path: Path | None
    manifest_path: Path | None
    manifest_document: dict[str, Any] | None
    manifest_bytes: bytes | None
    manifest_latest_sequence: int | None
    changed_global_codes: tuple[str, ...]
    added_global_codes: tuple[str, ...]
    updated_global_codes: tuple[str, ...]
    total_drugs: int

    @property
    def written(self) -> bool:
        return self.package_bytes is not None

    @property
    def sha256(self) -> str | None:
        if self.package_bytes is None:
            return None
        return hashlib.sha256(self.package_bytes).hexdigest()


def _utc_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _public_key_bytes(seed: bytes) -> bytes:
    return bytes.fromhex(public_key_hex_from_seed(seed))


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        prefix=path.name + ".", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
    except OSError as exc:
        with contextlib.suppress(OSError):
            os.unlink(temp_name)
        raise CatalogBuilderError(f"تعذر حفظ الملف {path}: {exc}") from exc


def _validated_payload(package: CatalogPackage) -> dict[str, Any]:
    try:
        return package_to_payload(package)
    except CatalogPackageError as exc:
        raise CatalogBuilderError(f"تعذر التحقق من بيانات الحزمة: {exc}") from exc


def load_base_package(
    base_path: Path | str,
    *,
    seed: bytes,
    base_public_key: str | None = None,
) -> SignedCatalogPackage:
    """Read and authenticate the previous ``.pdcat`` snapshot used for a delta."""
    path = Path(base_path)
    if path.suffix.lower() != PACKAGE_EXTENSION:
        raise CatalogBuilderError(f"امتداد الحزمة الأساسية يجب أن يكون {PACKAGE_EXTENSION}")
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise CatalogBuilderError(f"تعذر قراءة الحزمة الأساسية {path}: {exc}") from exc
    try:
        envelope = load_envelope(raw)
    except CatalogPackageError as exc:
        raise CatalogBuilderError(f"الحزمة الأساسية غير صالحة: {exc}") from exc
    base_key_id = str(envelope["key_id"])
    if base_public_key is None:
        base_public = _public_key_bytes(seed)
    else:
        cleaned = base_public_key.strip().lower()
        if len(cleaned) != 64:
            raise CatalogBuilderError("--base-public-key يجب أن يكون 64 حرف hex")
        try:
            base_public = bytes.fromhex(cleaned)
        except ValueError as exc:
            raise CatalogBuilderError("--base-public-key ليس hex صالحًا") from exc
    try:
        keyring = CatalogKeyring.from_mapping({base_key_id: base_public})
    except CatalogKeyError as exc:
        raise CatalogBuilderError(f"مفتاح الحزمة الأساسية غير صالح: {exc}") from exc
    try:
        return read_package_file(path, keyring)
    except CatalogPackageVerificationError as exc:
        raise CatalogBuilderError(
            f"تعذر التحقق من الحزمة الأساسية {path}: {exc}. "
            "تأكد من أن --base حزمة موقعة بالمفتاح الصحيح، أو مرّر --base-public-key."
        ) from exc


def _default_package_url(prefix: str, filename: str) -> str:
    cleaned = (prefix or "").strip()
    if not cleaned:
        raise CatalogBuilderError("بادئة رابط الحزمة (--url-prefix) مطلوبة")
    return f"{cleaned.rstrip('/')}/{urllib.parse.quote(filename)}"


def build_catalog(
    input_path: Path | str,
    *,
    kind: str = "snapshot",
    key_id: str,
    seed: bytes,
    output_path: Path | str,
    base_path: Path | str | None = None,
    manifest_path: Path | str | None = None,
    sequence: int | None = None,
    package_id: str | None = None,
    created_at: str | None = None,
    sheet: str | None = None,
    package_url: str | None = None,
    url_prefix: str = DEFAULT_URL_PREFIX,
    replace_manifest_entry: bool = False,
    base_public_key: str | None = None,
) -> BuildResult:
    """Build a signed snapshot or delta package and update ``manifest.json``."""
    if kind not in ("snapshot", "delta"):
        raise CatalogBuilderError("--kind يجب أن يكون snapshot أو delta")
    cleaned_key_id = validate_key_id(key_id)
    current_public = _public_key_bytes(seed)
    output = Path(output_path)
    if output.suffix.lower() != PACKAGE_EXTENSION:
        raise CatalogBuilderError(f"امتداد ملف الحزمة الناتج يجب أن يكون {PACKAGE_EXTENSION}")
    if kind == "delta":
        if not base_path:
            raise CatalogBuilderError("وضع delta يتطلب --base <previous_snapshot.pdcat>")
        base_signed = load_base_package(
            base_path, seed=seed, base_public_key=base_public_key
        )
        base_package = base_signed.package
        expected_sequence = base_package.sequence + 1
        if sequence is not None and sequence != expected_sequence:
            raise CatalogBuilderError(
                f"تسلسل الحزمة (--sequence {sequence}) يجب أن يساوي "
                f"تسلسل الحزمة الأساسية + 1 ({expected_sequence})"
            )
        resolved_sequence = expected_sequence
    else:
        if base_path:
            raise CatalogBuilderError("--base مسموح فقط مع --kind delta")
        resolved_sequence = 1 if sequence is None else sequence
        if resolved_sequence < 1:
            raise CatalogBuilderError("تسلسل الحزمة يجب أن يكون أكبر من صفر")
        base_package = None

    resolved_created_at = (created_at or _utc_now()).strip()
    if not resolved_created_at:
        raise CatalogBuilderError("وقت إنشاء الحزمة (--created-at) لا يكون فارغًا")
    if package_id and package_id.strip():
        resolved_package_id = package_id.strip()
    else:
        resolved_package_id = f"catalog-{resolved_sequence:04d}"

    rows = read_spreadsheet(input_path, sheet=sheet)
    parsed = parse_catalog_rows(rows)

    full_package = CatalogPackage(
        package_id=resolved_package_id,
        sequence=resolved_sequence,
        created_at=resolved_created_at,
        manufacturers=parsed.manufacturers,
        drugs=parsed.drugs,
    )
    full_payload = _validated_payload(full_package)
    full_drug_payloads = {
        str(item["global_code"]): item for item in full_payload["drugs"]
    }

    if kind == "snapshot":
        selected_package = full_package
        changed_codes = tuple(drug.global_code for drug in parsed.drugs)
        added_codes = changed_codes
        updated_codes: tuple[str, ...] = ()
    else:
        assert base_package is not None
        base_payload = _validated_payload(base_package)
        base_drug_payloads = {
            str(item["global_code"]): item for item in base_payload["drugs"]
        }
        selected_drugs = []
        added: list[str] = []
        updated: list[str] = []
        for drug in parsed.drugs:
            base_entry = base_drug_payloads.get(drug.global_code)
            if base_entry is None:
                added.append(drug.global_code)
                selected_drugs.append(drug)
            elif base_entry != full_drug_payloads[drug.global_code]:
                updated.append(drug.global_code)
                selected_drugs.append(drug)
        added_codes = tuple(added)
        updated_codes = tuple(updated)
        changed_codes = tuple(drug.global_code for drug in selected_drugs)
        if not selected_drugs:
            return BuildResult(
                kind=kind,
                sequence=resolved_sequence,
                package_id=resolved_package_id,
                created_at=resolved_created_at,
                package=None,
                package_bytes=None,
                output_path=None,
                manifest_path=None,
                manifest_document=None,
                manifest_bytes=None,
                manifest_latest_sequence=None,
                changed_global_codes=(),
                added_global_codes=(),
                updated_global_codes=(),
                total_drugs=len(parsed.drugs),
            )
        needed_manufacturers = {drug.manufacturer_code for drug in selected_drugs}
        selected_manufacturers = tuple(
            item for item in parsed.manufacturers if item.code in needed_manufacturers
        )
        selected_package = CatalogPackage(
            package_id=resolved_package_id,
            sequence=resolved_sequence,
            created_at=resolved_created_at,
            manufacturers=selected_manufacturers,
            drugs=tuple(selected_drugs),
        )

    _validated_payload(selected_package)
    signed_bytes = sign_package(selected_package, key_id=cleaned_key_id, seed=seed)
    try:
        verify_package_bytes(
            signed_bytes,
            CatalogKeyring.from_mapping({cleaned_key_id: current_public}),
        )
    except (CatalogKeyError, CatalogPackageVerificationError) as exc:
        raise CatalogBuilderError(f"فشل التحقق الذاتي من الحزمة الموقعة: {exc}") from exc

    manifest_file = (
        Path(manifest_path)
        if manifest_path is not None
        else output.parent / "manifest.json"
    )
    resolved_url = (
        package_url.strip()
        if package_url is not None and package_url.strip()
        else _default_package_url(url_prefix, output.name)
    )
    entry: dict[str, Any] = {
        "package_id": resolved_package_id,
        "sequence": resolved_sequence,
        "key_id": cleaned_key_id,
        "sha256": hashlib.sha256(signed_bytes).hexdigest(),
        "size_bytes": len(signed_bytes),
        "url": resolved_url,
    }
    prepared: PreparedManifest = prepare_manifest_update(
        manifest_file, entry, replace_existing=replace_manifest_entry
    )

    try:
        output.parent.mkdir(parents=True, exist_ok=True)
        write_package_file(output, signed_bytes)
    except CatalogPackageVerificationError as exc:
        raise CatalogBuilderError(f"تعذر حفظ الحزمة {output}: {exc}") from exc
    try:
        _atomic_write(manifest_file, prepared.data)
    except CatalogBuilderError as exc:
        raise CatalogBuilderError(
            f"تم حفظ الحزمة في {output} لكن تعذر تحديث البيان {manifest_file}: {exc}"
        ) from exc

    return BuildResult(
        kind=kind,
        sequence=resolved_sequence,
        package_id=resolved_package_id,
        created_at=resolved_created_at,
        package=selected_package,
        package_bytes=signed_bytes,
        output_path=output,
        manifest_path=manifest_file,
        manifest_document=prepared.document,
        manifest_bytes=prepared.data,
        manifest_latest_sequence=prepared.latest_sequence,
        changed_global_codes=changed_codes,
        added_global_codes=added_codes,
        updated_global_codes=updated_codes,
        total_drugs=len(parsed.drugs),
    )


__all__ = ["DEFAULT_URL_PREFIX", "BuildResult", "build_catalog", "load_base_package"]
