"""Strict ``manifest.json`` preparation for static catalogue hosting.

The generated document is validated with the same strict parser used by the
application's online sync client (``parse_manifest``), so it can be uploaded
as-is to Cloudflare R2 / GitHub Pages or any static HTTPS host.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pharmadesk.application.catalog_online import (
    MANIFEST_FORMAT,
    CatalogOnlineError,
    parse_manifest,
)

from .errors import CatalogBuilderError


@dataclass(frozen=True, slots=True)
class PreparedManifest:
    data: bytes
    document: dict[str, Any]
    latest_sequence: int


def _entry_from_ref(ref: Any) -> dict[str, Any]:
    return {
        "package_id": ref.package_id,
        "sequence": ref.sequence,
        "key_id": ref.key_id,
        "sha256": ref.sha256,
        "size_bytes": ref.size_bytes,
        "url": ref.url,
    }


def prepare_manifest_update(
    manifest_path: Path | str,
    entry: dict[str, Any],
    *,
    replace_existing: bool = False,
) -> PreparedManifest:
    """Merge ``entry`` into an existing manifest (if any) and validate the result."""
    path = Path(manifest_path)
    entries: list[dict[str, Any]] = []
    previous_latest = 0
    if path.exists():
        try:
            raw = path.read_bytes()
        except OSError as exc:
            raise CatalogBuilderError(f"تعذر قراءة ملف البيان الحالي {path}: {exc}") from exc
        try:
            existing = parse_manifest(raw)
        except CatalogOnlineError as exc:
            raise CatalogBuilderError(
                f"ملف البيان الحالي {path} غير متوافق مع عقد /v1/catalog/manifest: {exc}"
            ) from exc
        entries = [_entry_from_ref(ref) for ref in existing.packages]
        previous_latest = existing.latest_sequence

    new_sequence = entry["sequence"]
    new_package_id = entry["package_id"]
    same_sequence = [item for item in entries if item["sequence"] == new_sequence]
    if same_sequence and not replace_existing:
        raise CatalogBuilderError(
            f"التسلسل {new_sequence} موجود بالفعل في البيان ({same_sequence[0]['package_id']}). "
            "اختر تسلسلًا جديدًا أو استخدم --replace-manifest-entry لاستبداله."
        )
    same_id_other_sequence = [
        item
        for item in entries
        if item["package_id"] == new_package_id and item["sequence"] != new_sequence
    ]
    if same_id_other_sequence:
        raise CatalogBuilderError(
            f"معرّف الحزمة {new_package_id} مستخدم بالفعل في التسلسل "
            f"{same_id_other_sequence[0]['sequence']}"
        )
    entries = [
        item
        for item in entries
        if item["sequence"] != new_sequence and item["package_id"] != new_package_id
    ]
    entries.append(entry)
    entries.sort(key=lambda item: item["sequence"])
    latest_sequence = max(
        [previous_latest, new_sequence] + [int(item["sequence"]) for item in entries]
    )
    document: dict[str, Any] = {
        "format": MANIFEST_FORMAT,
        "latest_sequence": latest_sequence,
        "packages": entries,
    }
    data = (json.dumps(document, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    try:
        validated = parse_manifest(data)
    except CatalogOnlineError as exc:
        raise CatalogBuilderError(f"البيان الناتج غير صالح: {exc}") from exc
    return PreparedManifest(
        data=data,
        document=document,
        latest_sequence=validated.latest_sequence,
    )


__all__ = ["PreparedManifest", "prepare_manifest_update"]
