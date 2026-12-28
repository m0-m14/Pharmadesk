"""Optional online client for master-catalogue packages (offline-first).

Online catalogue sync is **disabled by default**.  The application never needs
a network connection: operators deliver signed ``.pdcat`` files offline and
apply them through :class:`~pharmadesk.application.catalog_sync_service.CatalogSyncService`.
When an operator explicitly configures ``CATALOG_SYNC_URL`` the HTTP client
below can list and download already-signed packages; verification, conflict
preview and atomic apply stay entirely local and unchanged.

Wire contract (all responses are UTF-8 JSON unless noted)::

    GET {base_url}/v1/catalog/manifest?since=<sequence>

    200 OK
    {
      "format": "pharmadesk.catalog.manifest/1",
      "latest_sequence": 7,
      "packages": [
        {
          "package_id": "pkg-2026-001",
          "sequence": 1,
          "key_id": "catalog-2026",
          "sha256": "<64 lowercase hex>",
          "size_bytes": 12345,
          "url": "/v1/catalog/packages/pkg-2026-001.pdcat"
        }
      ]
    }

``packages`` lists packages with ``sequence > since`` in strictly ascending
sequence order.  Relative ``url`` values are resolved against the configured
base URL; absolute URLs must share the configured scheme and host.  The client
downloads each listed package with ``GET <url>`` and expects the raw ``.pdcat``
bytes (``application/octet-stream``).  Responses larger than the package size
cap, of the wrong SHA-256 or of a mismatched length are rejected.  The client
never parses or trusts catalogue content: signature verification and strict
payload validation happen locally in the application layer.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from pharmadesk.application.dto import (
    CatalogDownloadedPackage,
    CatalogManifest,
    CatalogPackageRef,
)
from pharmadesk.application.errors import ValidationError
from pharmadesk.domain.catalog_package import MAX_PACKAGE_BYTES

ENV_CATALOG_SYNC_URL = "CATALOG_SYNC_URL"
MANIFEST_FORMAT = "pharmadesk.catalog.manifest/1"
MANIFEST_PATH = "/v1/catalog/manifest"
DEFAULT_TIMEOUT_SECONDS = 15.0
MAX_MANIFEST_BYTES = 1024 * 1024
MAX_MANIFEST_PACKAGES = 1000

_KEY_ID_PATTERN = re.compile(r"^[^\s=,;]+$")
_HEX64_PATTERN = re.compile(r"^[0-9a-f]{64}$")
_PACKAGE_ID_PATTERN = re.compile(r"^[^\s]+$")

Transport = Callable[[str, float], tuple[int, bytes]]


class CatalogOnlineError(ValidationError, ValueError):
    """Online catalogue sync is disabled or a network response was rejected."""

    code = "catalog_online"


class CatalogOnlineDisabledError(CatalogOnlineError):
    """No catalogue sync server is configured or online sync is turned off."""

    code = "catalog_online_disabled"


def _normalize_base_url(raw: str | None) -> str:
    text = (raw or "").strip()
    if not text:
        return ""
    parts = urllib.parse.urlsplit(text)
    if parts.scheme.lower() != "https":
        raise CatalogOnlineError("عنوان خادم مزامنة دليل الأدوية يجب أن يبدأ بـ https://")
    if not parts.hostname:
        raise CatalogOnlineError("عنوان خادم مزامنة دليل الأدوية غير صالح")
    if parts.username or parts.password:
        raise CatalogOnlineError("لا يجوز تضمين اسم مستخدم أو كلمة مرور في عنوان خادم المزامنة")
    if parts.query or parts.fragment:
        raise CatalogOnlineError(
            "عنوان خادم مزامنة دليل الأدوية لا يجوز أن يحتوي على استعلام أو جزء"
        )
    return urllib.parse.urlunsplit(
        (parts.scheme.lower(), parts.netloc, parts.path.rstrip("/"), "", "")
    )


def _default_transport(url: str, timeout: float) -> tuple[int, bytes]:
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json, application/octet-stream",
            "User-Agent": "PharmaDesk-CatalogSync/1",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return int(response.status), bytes(response.read())
    except urllib.error.HTTPError as exc:
        return int(exc.code), b""
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        raise CatalogOnlineError(f"تعذر الاتصال بخادم مزامنة دليل الأدوية: {exc}") from exc


def parse_manifest(data: bytes) -> CatalogManifest:
    """Strictly parse a manifest response body."""
    if len(data) > MAX_MANIFEST_BYTES:
        raise CatalogOnlineError("بيان خادم المزامنة أكبر من الحد المسموح")
    try:
        parsed = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CatalogOnlineError("بيان خادم المزامنة ليس JSON صالحًا") from exc
    if not isinstance(parsed, dict):
        raise CatalogOnlineError("بيان خادم المزامنة يجب أن يكون كائن JSON")
    expected_keys = {"format", "latest_sequence", "packages"}
    if set(parsed) != expected_keys:
        raise CatalogOnlineError("بيان خادم المزامنة يحتوي على حقول غير متوقعة")
    if parsed["format"] != MANIFEST_FORMAT:
        raise CatalogOnlineError(f"صيغة بيان خادم المزامنة غير مدعومة: {parsed['format']!r}")
    latest = parsed["latest_sequence"]
    if isinstance(latest, bool) or not isinstance(latest, int) or latest < 0:
        raise CatalogOnlineError("تسلسل بيان خادم المزامنة غير صالح")
    raw_packages = parsed["packages"]
    if not isinstance(raw_packages, list):
        raise CatalogOnlineError("قائمة حزم بيان خادم المزامنة غير صالحة")
    if len(raw_packages) > MAX_MANIFEST_PACKAGES:
        raise CatalogOnlineError("عدد حزم بيان خادم المزامنة أكبر من الحد المسموح")
    refs: list[CatalogPackageRef] = []
    seen_ids: set[str] = set()
    seen_sequences: set[int] = set()
    previous_sequence = 0
    for index, entry in enumerate(raw_packages, start=1):
        label = f"حزمة البيان رقم {index}"
        if not isinstance(entry, dict):
            raise CatalogOnlineError(f"{label}: يجب أن تكون كائن JSON")
        if set(entry) != {
            "package_id",
            "sequence",
            "key_id",
            "sha256",
            "size_bytes",
            "url",
        }:
            raise CatalogOnlineError(f"{label}: حقول غير متوقعة")
        package_id = entry["package_id"]
        if (
            not isinstance(package_id, str)
            or not package_id.strip()
            or len(package_id) > 120
            or not _PACKAGE_ID_PATTERN.match(package_id)
        ):
            raise CatalogOnlineError(f"{label}: معرّف الحزمة غير صالح")
        sequence = entry["sequence"]
        if isinstance(sequence, bool) or not isinstance(sequence, int) or sequence < 1:
            raise CatalogOnlineError(f"{label}: تسلسل الحزمة غير صالح")
        if sequence > latest:
            raise CatalogOnlineError(
                f"{label}: التسلسل {sequence} يتجاوز آخر تسلسل معلن ({latest})"
            )
        if sequence <= previous_sequence:
            raise CatalogOnlineError(f"{label}: الحزم يجب أن تكون مرتبة تصاعديًا بتسلسل فريد")
        previous_sequence = sequence
        key_id = entry["key_id"]
        if (
            not isinstance(key_id, str)
            or not key_id.strip()
            or len(key_id) > 80
            or not _KEY_ID_PATTERN.match(key_id)
        ):
            raise CatalogOnlineError(f"{label}: معرّف مفتاح التوقيع غير صالح")
        sha256 = entry["sha256"]
        if not isinstance(sha256, str) or not _HEX64_PATTERN.match(sha256):
            raise CatalogOnlineError(f"{label}: بصمة SHA-256 غير صالحة")
        size_bytes = entry["size_bytes"]
        if (
            isinstance(size_bytes, bool)
            or not isinstance(size_bytes, int)
            or size_bytes < 0
            or size_bytes > MAX_PACKAGE_BYTES
        ):
            raise CatalogOnlineError(f"{label}: حجم الحزمة غير صالح")
        url = entry["url"]
        if not isinstance(url, str) or not url.strip() or len(url) > 2000:
            raise CatalogOnlineError(f"{label}: رابط الحزمة غير صالح")
        if package_id in seen_ids or sequence in seen_sequences:
            raise CatalogOnlineError(f"{label}: حزمة مكررة في البيان")
        seen_ids.add(package_id)
        seen_sequences.add(sequence)
        refs.append(
            CatalogPackageRef(
                package_id=package_id,
                sequence=sequence,
                key_id=key_id,
                sha256=sha256,
                size_bytes=size_bytes,
                url=url,
            )
        )
    return CatalogManifest(latest_sequence=latest, packages=tuple(refs))


@dataclass(frozen=True, slots=True)
class HttpCatalogClient:
    """Offline-by-default HTTPS catalogue package client.

    Construct with an empty ``base_url`` to get a disabled client.  Tests inject
    a fake ``transport`` so no real network is ever used.
    """

    base_url: str = ""
    timeout: float = DEFAULT_TIMEOUT_SECONDS
    transport: Transport | None = None

    def __post_init__(self) -> None:
        normalized = _normalize_base_url(self.base_url)
        object.__setattr__(self, "base_url", normalized)
        if not isinstance(self.timeout, (int, float)) or isinstance(self.timeout, bool):
            raise CatalogOnlineError("مهلة الاتصال بخادم المزامنة غير صالحة")
        if not (0.1 <= float(self.timeout) <= 300.0):
            raise CatalogOnlineError("مهلة الاتصال بخادم المزامنة خارج النطاق")
        object.__setattr__(self, "timeout", float(self.timeout))

    @classmethod
    def from_env(
        cls,
        env: Mapping[str, str] | None = None,
        *,
        transport: Transport | None = None,
    ) -> HttpCatalogClient:
        source = os.environ if env is None else env
        return cls(
            base_url=source.get(ENV_CATALOG_SYNC_URL, ""),
            transport=transport,
        )

    @property
    def enabled(self) -> bool:
        return bool(self.base_url)

    def _require_enabled(self) -> None:
        if not self.enabled:
            raise CatalogOnlineDisabledError(
                "المزامنة عبر الإنترنت غير مفعّلة. استخدم حزم .pdcat المحلية "
                "أو اضبط عنوان خادم المزامنة في إعدادات النظام."
            )

    def _send(self, url: str) -> tuple[int, bytes]:
        sender = self.transport or _default_transport
        try:
            status, data = sender(url, self.timeout)
        except CatalogOnlineError:
            raise
        except Exception as exc:  # transport implementations vary
            raise CatalogOnlineError(f"تعذر تنفيذ طلب خادم مزامنة دليل الأدوية: {exc}") from exc
        if not isinstance(status, int) or isinstance(status, bool):
            raise CatalogOnlineError("رد خادم المزامنة غير صالح")
        if not isinstance(data, (bytes, bytearray)):
            raise CatalogOnlineError("محتوى رد خادم المزامنة غير صالح")
        return status, bytes(data)

    def _resolve_url(self, raw: str) -> str:
        base = urllib.parse.urlsplit(self.base_url)
        resolved = urllib.parse.urljoin(self.base_url + "/", raw.strip())
        parts = urllib.parse.urlsplit(resolved)
        if parts.scheme.lower() != "https" or not parts.hostname:
            raise CatalogOnlineError("رابط الحزمة في البيان ليس رابط https صالحًا")
        if parts.netloc.lower() != base.netloc.lower():
            raise CatalogOnlineError("رابط الحزمة في البيان يشير إلى خادم مختلف عن الخادم المهيأ")
        if parts.username or parts.password:
            raise CatalogOnlineError("رابط الحزمة في البيان يحتوي على بيانات دخول")
        return resolved

    def manifest(self, *, since_sequence: int = 0) -> CatalogManifest:
        self._require_enabled()
        if (
            isinstance(since_sequence, bool)
            or not isinstance(since_sequence, int)
            or since_sequence < 0
        ):
            raise CatalogOnlineError("تسلسل بداية المزامنة غير صالح")
        query = urllib.parse.urlencode({"since": since_sequence})
        url = f"{self.base_url}{MANIFEST_PATH}?{query}"
        status, data = self._send(url)
        if status != 200:
            raise CatalogOnlineError(f"خادم المزامنة رفض طلب البيان (رمز الحالة {status})")
        manifest = parse_manifest(data)
        return CatalogManifest(
            latest_sequence=manifest.latest_sequence,
            packages=tuple(ref for ref in manifest.packages if ref.sequence > since_sequence),
        )

    def download_package(self, ref: CatalogPackageRef) -> CatalogDownloadedPackage:
        self._require_enabled()
        url = self._resolve_url(ref.url)
        status, data = self._send(url)
        if status != 200:
            raise CatalogOnlineError(
                f"خادم المزامنة رفض تنزيل الحزمة {ref.package_id} (رمز الحالة {status})"
            )
        if len(data) > MAX_PACKAGE_BYTES:
            raise CatalogOnlineError(f"حجم الحزمة {ref.package_id} أكبر من الحد المسموح")
        if len(data) != ref.size_bytes:
            raise CatalogOnlineError(
                f"حجم الحزمة {ref.package_id} المنزّل ({len(data)}) لا يطابق البيان "
                f"({ref.size_bytes})"
            )
        digest = hashlib.sha256(data).hexdigest()
        if digest != ref.sha256:
            raise CatalogOnlineError(
                f"بصمة SHA-256 للحزمة {ref.package_id} لا تطابق البيان؛ تم رفض التنزيل."
            )
        return CatalogDownloadedPackage(ref=ref, data=data, sha256=digest)

    def fetch_packages(self, *, since_sequence: int = 0) -> tuple[CatalogDownloadedPackage, ...]:
        """Download every package newer than ``since_sequence`` in order."""
        self._require_enabled()
        manifest = self.manifest(since_sequence=since_sequence)
        downloaded: list[CatalogDownloadedPackage] = []
        for ref in manifest.packages:
            downloaded.append(self.download_package(ref))
        return tuple(downloaded)


__all__ = [
    "DEFAULT_TIMEOUT_SECONDS",
    "ENV_CATALOG_SYNC_URL",
    "MANIFEST_FORMAT",
    "MANIFEST_PATH",
    "MAX_MANIFEST_BYTES",
    "CatalogOnlineDisabledError",
    "CatalogOnlineError",
    "HttpCatalogClient",
    "Transport",
    "parse_manifest",
]
