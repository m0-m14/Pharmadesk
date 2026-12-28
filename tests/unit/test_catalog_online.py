"""Optional online catalogue client: disabled default, manifest parsing and downloads."""

from __future__ import annotations

import hashlib
import json
from typing import Any

import pytest

from pharmadesk.application.catalog_online import (
    DEFAULT_TIMEOUT_SECONDS,
    ENV_CATALOG_SYNC_URL,
    MANIFEST_PATH,
    MAX_MANIFEST_BYTES,
    CatalogOnlineDisabledError,
    CatalogOnlineError,
    HttpCatalogClient,
    parse_manifest,
)
from pharmadesk.application.dto import (
    CatalogDownloadedPackage,
    CatalogManifest,
    CatalogPackageRef,
)
from pharmadesk.application.errors import ValidationError
from pharmadesk.domain.catalog_package import MAX_PACKAGE_BYTES

BASE = "https://sync.example.com"
PACKAGE_URL = "/v1/catalog/packages/pkg-2026-001.pdcat"


def _ref(**overrides: Any) -> CatalogPackageRef:
    data: dict[str, Any] = {
        "package_id": "pkg-2026-001",
        "sequence": 1,
        "key_id": "catalog-2026",
        "sha256": "a" * 64,
        "size_bytes": 10,
        "url": PACKAGE_URL,
    }
    data.update(overrides)
    return CatalogPackageRef(**data)


def _entry(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "package_id": "pkg-2026-001",
        "sequence": 1,
        "key_id": "catalog-2026",
        "sha256": "a" * 64,
        "size_bytes": 10,
        "url": PACKAGE_URL,
    }
    data.update(overrides)
    return data


def _manifest_doc(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "format": "pharmadesk.catalog.manifest/1",
        "latest_sequence": 1,
        "packages": [_entry()],
    }
    data.update(overrides)
    return data


def _manifest_bytes(**overrides: Any) -> bytes:
    return json.dumps(_manifest_doc(**overrides), ensure_ascii=False).encode("utf-8")


class _Transport:
    def __init__(self, responses: dict[str, tuple[int, bytes]] | None = None) -> None:
        self.responses = responses or {}
        self.calls: list[tuple[str, float]] = []

    def __call__(self, url: str, timeout: float) -> tuple[int, bytes]:
        self.calls.append((url, timeout))
        if url not in self.responses:
            raise AssertionError(f"unexpected URL: {url}")
        return self.responses[url]


# --------------------------------------------------------------- disabled state
def test_default_client_is_disabled_and_refuses_every_operation() -> None:
    client = HttpCatalogClient()
    assert client.enabled is False
    assert client.base_url == ""
    assert client.timeout == DEFAULT_TIMEOUT_SECONDS

    for call in (
        lambda: client.manifest(),
        lambda: client.manifest(since_sequence=3),
        lambda: client.download_package(_ref()),
        lambda: client.fetch_packages(),
    ):
        with pytest.raises(CatalogOnlineDisabledError) as excinfo:
            call()
        assert isinstance(excinfo.value, CatalogOnlineError)
        assert isinstance(excinfo.value, ValidationError)
        assert "غير مفعّلة" in str(excinfo.value)


def test_from_env_is_disabled_when_missing_or_blank() -> None:
    assert HttpCatalogClient.from_env({}).enabled is False
    assert HttpCatalogClient.from_env({ENV_CATALOG_SYNC_URL: ""}).enabled is False
    assert HttpCatalogClient.from_env({ENV_CATALOG_SYNC_URL: "   "}).enabled is False


def test_from_env_builds_enabled_client_with_transport() -> None:
    transport = _Transport()
    client = HttpCatalogClient.from_env(
        {ENV_CATALOG_SYNC_URL: " https://sync.example.com/base/ "},
        transport=transport,
    )
    assert client.enabled is True
    assert client.base_url == "https://sync.example.com/base"
    assert client.transport is transport


def test_from_env_reads_process_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ENV_CATALOG_SYNC_URL, raising=False)
    assert HttpCatalogClient.from_env().enabled is False
    monkeypatch.setenv(ENV_CATALOG_SYNC_URL, BASE)
    client = HttpCatalogClient.from_env()
    assert client.enabled is True
    assert client.base_url == BASE


# ------------------------------------------------------------------ base URL
@pytest.mark.parametrize(
    "raw",
    [
        "http://sync.example.com",
        "ftp://sync.example.com",
        "sync.example.com",
        "https://",
        "https://user:pass@sync.example.com",
        "https://user@sync.example.com",
        "https://sync.example.com?x=1",
        "https://sync.example.com#frag",
    ],
)
def test_insecure_or_malformed_base_urls_are_rejected(raw: str) -> None:
    with pytest.raises(CatalogOnlineError):
        HttpCatalogClient(base_url=raw)


def test_base_url_is_normalised_and_upper_scheme_and_host_preserved() -> None:
    client = HttpCatalogClient(base_url="HTTPS://Sync.Example.com/api///")
    assert client.base_url == "https://Sync.Example.com/api"


@pytest.mark.parametrize("timeout", [0, 0.05, 300.1, -1, True, "5", None])
def test_timeout_must_be_a_bounded_number(timeout: object) -> None:
    with pytest.raises(CatalogOnlineError):
        HttpCatalogClient(base_url=BASE, timeout=timeout)  # type: ignore[arg-type]


def test_timeout_accepts_bounds_as_float() -> None:
    client = HttpCatalogClient(base_url=BASE, timeout=5)
    assert client.timeout == 5.0
    assert isinstance(client.timeout, float)
    assert HttpCatalogClient(base_url=BASE, timeout=0.1).timeout == 0.1
    assert HttpCatalogClient(base_url=BASE, timeout=300).timeout == 300.0


# --------------------------------------------------------------- parse_manifest
def test_parse_manifest_returns_strict_dto() -> None:
    refs = [
        _entry(package_id="pkg-1", sequence=1),
        _entry(package_id="pkg-2", sequence=2, sha256="b" * 64, size_bytes=20),
    ]
    raw = json.dumps(
        {
            "format": "pharmadesk.catalog.manifest/1",
            "latest_sequence": 2,
            "packages": refs,
        }
    ).encode("utf-8")
    manifest = parse_manifest(raw)
    assert isinstance(manifest, CatalogManifest)
    assert manifest.latest_sequence == 2
    assert [item.package_id for item in manifest.packages] == ["pkg-1", "pkg-2"]
    assert manifest.packages[1].sha256 == "b" * 64
    assert manifest.packages[0] == CatalogPackageRef(
        package_id="pkg-1",
        sequence=1,
        key_id="catalog-2026",
        sha256="a" * 64,
        size_bytes=10,
        url=PACKAGE_URL,
    )


def test_parse_manifest_accepts_empty_package_list() -> None:
    manifest = parse_manifest(_manifest_bytes(latest_sequence=0, packages=[]))
    assert manifest.latest_sequence == 0
    assert manifest.packages == ()


def test_parse_manifest_rejects_invalid_json_and_envelope() -> None:
    with pytest.raises(CatalogOnlineError):
        parse_manifest(b"\xff\xfe")
    with pytest.raises(CatalogOnlineError):
        parse_manifest(b"not json")
    with pytest.raises(CatalogOnlineError):
        parse_manifest(b"[]")
    with pytest.raises(CatalogOnlineError):
        parse_manifest(b" " * (MAX_MANIFEST_BYTES + 1))


def test_parse_manifest_rejects_unknown_missing_or_wrong_fields() -> None:
    doc = _manifest_doc()
    doc["extra"] = 1
    with pytest.raises(CatalogOnlineError):
        parse_manifest(json.dumps(doc).encode())
    for key in ("format", "latest_sequence", "packages"):
        doc = _manifest_doc()
        del doc[key]
        with pytest.raises(CatalogOnlineError):
            parse_manifest(json.dumps(doc).encode())
    with pytest.raises(CatalogOnlineError):
        parse_manifest(_manifest_bytes(format="other/1"))


@pytest.mark.parametrize("latest", [-1, True, "1", 1.5, None])
def test_parse_manifest_rejects_invalid_latest_sequence(latest: object) -> None:
    with pytest.raises(CatalogOnlineError):
        parse_manifest(_manifest_bytes(latest_sequence=latest))


@pytest.mark.parametrize(
    "packages",
    [
        "not-a-list",
        [None],
        [1],
        [{"package_id": "pkg-1"}],
        [_entry(extra=1)],
        [_entry(package_id="")],
        [_entry(package_id="  ")],
        [_entry(package_id=5)],
        [_entry(package_id="has space")],
        [_entry(package_id="x" * 121)],
        [_entry(sequence=0)],
        [_entry(sequence=-1)],
        [_entry(sequence=True)],
        [_entry(sequence="1")],
        [_entry(key_id="")],
        [_entry(key_id="has space")],
        [_entry(key_id="a=b")],
        [_entry(key_id="x" * 81)],
        [_entry(sha256="A" * 64)],
        [_entry(sha256="a" * 63)],
        [_entry(sha256="g" * 64)],
        [_entry(sha256=5)],
        [_entry(size_bytes=-1)],
        [_entry(size_bytes=True)],
        [_entry(size_bytes="10")],
        [_entry(size_bytes=MAX_PACKAGE_BYTES + 1)],
        [_entry(url="")],
        [_entry(url="  ")],
        [_entry(url="x" * 2001)],
        [_entry(url=5)],
    ],
)
def test_parse_manifest_rejects_invalid_package_refs(packages: object) -> None:
    with pytest.raises(CatalogOnlineError):
        parse_manifest(_manifest_bytes(latest_sequence=5, packages=packages))


def test_parse_manifest_rejects_sequence_beyond_latest() -> None:
    with pytest.raises(CatalogOnlineError) as excinfo:
        parse_manifest(_manifest_bytes(latest_sequence=1, packages=[_entry(sequence=2)]))
    assert "يتجاوز آخر تسلسل" in str(excinfo.value)


def test_parse_manifest_rejects_duplicate_ids_or_sequences_and_unordered_entries() -> None:
    duplicate_id = [_entry(package_id="pkg-1", sequence=1), _entry(package_id="pkg-1", sequence=2)]
    with pytest.raises(CatalogOnlineError):
        parse_manifest(_manifest_bytes(latest_sequence=2, packages=duplicate_id))

    duplicate_sequence = [
        _entry(package_id="pkg-1", sequence=1),
        _entry(package_id="pkg-2", sequence=1),
    ]
    with pytest.raises(CatalogOnlineError):
        parse_manifest(_manifest_bytes(latest_sequence=2, packages=duplicate_sequence))

    unordered = [
        _entry(package_id="pkg-2", sequence=2),
        _entry(package_id="pkg-1", sequence=1),
    ]
    with pytest.raises(CatalogOnlineError):
        parse_manifest(_manifest_bytes(latest_sequence=2, packages=unordered))


def test_parse_manifest_rejects_too_many_packages() -> None:
    entries = [_entry(package_id=f"pkg-{index}", sequence=index) for index in range(1, 1002)]
    with pytest.raises(CatalogOnlineError) as excinfo:
        parse_manifest(
            json.dumps(
                {
                    "format": "pharmadesk.catalog.manifest/1",
                    "latest_sequence": 1001,
                    "packages": entries,
                }
            ).encode()
        )
    assert "أكبر من الحد" in str(excinfo.value)


# ----------------------------------------------------------------- manifest()
def test_manifest_calls_expected_url_and_filters_packages() -> None:
    body = json.dumps(
        {
            "format": "pharmadesk.catalog.manifest/1",
            "latest_sequence": 3,
            "packages": [
                _entry(package_id="pkg-1", sequence=1),
                _entry(package_id="pkg-2", sequence=2),
                _entry(package_id="pkg-3", sequence=3),
            ],
        }
    ).encode()
    transport = _Transport({f"{BASE}{MANIFEST_PATH}?since=1": (200, body)})
    client = HttpCatalogClient(base_url=BASE, transport=transport)

    manifest = client.manifest(since_sequence=1)
    assert transport.calls == [(f"{BASE}{MANIFEST_PATH}?since=1", DEFAULT_TIMEOUT_SECONDS)]
    assert manifest.latest_sequence == 3
    assert [item.sequence for item in manifest.packages] == [2, 3]

    # parse_manifest itself does not filter
    assert [item.sequence for item in parse_manifest(body).packages] == [1, 2, 3]


def test_manifest_default_since_is_zero_and_base_path_is_kept() -> None:
    body = _manifest_bytes(latest_sequence=0, packages=[])
    transport = _Transport(
        {"https://sync.example.com/api/v1/catalog/manifest?since=0": (200, body)}
    )
    client = HttpCatalogClient(base_url="https://sync.example.com/api", transport=transport)
    assert client.manifest().packages == ()
    assert transport.calls[0][0] == "https://sync.example.com/api/v1/catalog/manifest?since=0"


@pytest.mark.parametrize("since", [-1, True, 1.5, "1", None])
def test_manifest_rejects_invalid_since_without_network(since: object) -> None:
    transport = _Transport()
    client = HttpCatalogClient(base_url=BASE, transport=transport)
    with pytest.raises(CatalogOnlineError):
        client.manifest(since_sequence=since)  # type: ignore[arg-type]
    assert transport.calls == []


@pytest.mark.parametrize("status", [404, 500, 301, 204])
def test_manifest_rejects_non_200_status(status: int) -> None:
    transport = _Transport({f"{BASE}{MANIFEST_PATH}?since=0": (status, _manifest_bytes())})
    client = HttpCatalogClient(base_url=BASE, transport=transport)
    with pytest.raises(CatalogOnlineError) as excinfo:
        client.manifest()
    assert str(status) in str(excinfo.value)


def test_manifest_rejects_invalid_manifest_body() -> None:
    transport = _Transport({f"{BASE}{MANIFEST_PATH}?since=0": (200, b"not-json")})
    client = HttpCatalogClient(base_url=BASE, transport=transport)
    with pytest.raises(CatalogOnlineError):
        client.manifest()


def test_transport_errors_and_bad_shapes_become_catalog_online_errors() -> None:
    def raise_os(*_args: object) -> tuple[int, bytes]:
        raise OSError("offline")

    client = HttpCatalogClient(base_url=BASE, transport=raise_os)
    with pytest.raises(CatalogOnlineError) as excinfo:
        client.manifest()
    assert "تعذر" in str(excinfo.value)

    def raise_catalog(*_args: object) -> tuple[int, bytes]:
        raise CatalogOnlineError("custom")

    client = HttpCatalogClient(base_url=BASE, transport=raise_catalog)
    with pytest.raises(CatalogOnlineError) as excinfo:
        client.manifest()
    assert str(excinfo.value) == "custom"

    bad_status = HttpCatalogClient(
        base_url=BASE,
        transport=lambda url, timeout: ("200", b"{}"),  # type: ignore[arg-type,return-value]
    )
    with pytest.raises(CatalogOnlineError):
        bad_status.manifest()

    bad_data = HttpCatalogClient(
        base_url=BASE,
        transport=lambda url, timeout: (200, "text"),  # type: ignore[arg-type,return-value]
    )
    with pytest.raises(CatalogOnlineError):
        bad_data.manifest()

    bytearray_data = HttpCatalogClient(
        base_url=BASE,
        transport=lambda url, timeout: (200, bytearray(_manifest_bytes())),
    )
    assert bytearray_data.manifest().latest_sequence == 1


def test_manifest_query_encoding_and_timeout_forwarding() -> None:
    transport = _Transport({f"{BASE}{MANIFEST_PATH}?since=42": (200, _manifest_bytes())})
    client = HttpCatalogClient(base_url=BASE, timeout=2.5, transport=transport)
    client.manifest(since_sequence=42)
    assert transport.calls == [(f"{BASE}{MANIFEST_PATH}?since=42", 2.5)]


# ------------------------------------------------------------ download_package
def _download_client(
    data: bytes, *, url: str = PACKAGE_URL
) -> tuple[HttpCatalogClient, _Transport]:
    url_abs = url if url.startswith("https://") else f"{BASE}{url}"
    transport = _Transport({url_abs: (200, data)})
    client = HttpCatalogClient(base_url=BASE, transport=transport)
    return client, transport


def test_download_package_resolves_relative_url_and_verifies_size_and_sha() -> None:
    data = b"signed package bytes"
    digest = hashlib.sha256(data).hexdigest()
    ref = _ref(sha256=digest, size_bytes=len(data))
    client, transport = _download_client(data)

    downloaded = client.download_package(ref)
    assert isinstance(downloaded, CatalogDownloadedPackage)
    assert downloaded.ref == ref
    assert downloaded.data == data
    assert downloaded.sha256 == digest
    assert transport.calls == [(f"{BASE}{PACKAGE_URL}", DEFAULT_TIMEOUT_SECONDS)]


def test_download_package_supports_relative_paths_with_base_path() -> None:
    data = b"data"
    digest = hashlib.sha256(data).hexdigest()
    transport = _Transport(
        {"https://sync.example.com/api/v1/catalog/packages/pkg.pdcat": (200, data)}
    )
    client = HttpCatalogClient(base_url="https://sync.example.com/api", transport=transport)
    ref = _ref(url="v1/catalog/packages/pkg.pdcat", sha256=digest, size_bytes=len(data))
    assert client.download_package(ref).data == data


def test_download_package_accepts_same_host_absolute_url() -> None:
    data = b"data"
    digest = hashlib.sha256(data).hexdigest()
    url = f"{BASE}/files/pkg.pdcat"
    transport = _Transport({url: (200, data)})
    client = HttpCatalogClient(base_url=BASE, transport=transport)
    ref = _ref(url=url, sha256=digest, size_bytes=len(data))
    assert client.download_package(ref).data == data


@pytest.mark.parametrize(
    "url",
    [
        "http://sync.example.com/pkg.pdcat",
        "https://evil.example.com/pkg.pdcat",
        "https://sync.example.com.evil.example.com/pkg.pdcat",
        "//evil.example.com/pkg.pdcat",
        "https://user:pass@sync.example.com/pkg.pdcat",
        "javascript:alert(1)",
    ],
)
def test_download_package_rejects_foreign_or_insecure_urls_without_network(url: str) -> None:
    transport = _Transport()
    client = HttpCatalogClient(base_url=BASE, transport=transport)
    ref = _ref(url=url, size_bytes=4, sha256=hashlib.sha256(b"data").hexdigest())
    with pytest.raises(CatalogOnlineError):
        client.download_package(ref)
    assert transport.calls == []


def test_download_package_rejects_non_200_response() -> None:
    digest = hashlib.sha256(b"data").hexdigest()
    ref = _ref(sha256=digest, size_bytes=4)
    transport = _Transport({f"{BASE}{PACKAGE_URL}": (404, b"data")})
    client = HttpCatalogClient(base_url=BASE, transport=transport)
    with pytest.raises(CatalogOnlineError) as excinfo:
        client.download_package(ref)
    assert "404" in str(excinfo.value)


def test_download_package_rejects_size_mismatch() -> None:
    data = b"data"
    digest = hashlib.sha256(data).hexdigest()
    client, _ = _download_client(data)

    with pytest.raises(CatalogOnlineError) as excinfo:
        client.download_package(_ref(sha256=digest, size_bytes=5))
    assert "لا يطابق البيان" in str(excinfo.value)

    with pytest.raises(CatalogOnlineError) as excinfo:
        client.download_package(_ref(sha256=digest, size_bytes=3))
    assert "لا يطابق البيان" in str(excinfo.value)


def test_download_package_rejects_sha_mismatch() -> None:
    data = b"data"
    client, _ = _download_client(data)
    with pytest.raises(CatalogOnlineError) as excinfo:
        client.download_package(_ref(sha256="f" * 64, size_bytes=len(data)))
    assert "SHA-256" in str(excinfo.value)


def test_download_package_rejects_oversized_response() -> None:
    huge = b"\x00" * (MAX_PACKAGE_BYTES + 1)
    digest = hashlib.sha256(huge).hexdigest()
    transport = _Transport({f"{BASE}{PACKAGE_URL}": (200, huge)})
    client = HttpCatalogClient(base_url=BASE, transport=transport)
    ref = _ref(sha256=digest, size_bytes=MAX_PACKAGE_BYTES + 1)
    with pytest.raises(CatalogOnlineError) as excinfo:
        client.download_package(ref)
    assert "أكبر من الحد" in str(excinfo.value)


# -------------------------------------------------------------- fetch_packages()
def test_fetch_packages_downloads_manifest_entries_in_order() -> None:
    first = b"first package"
    second = b"second package longer"
    first_sha = hashlib.sha256(first).hexdigest()
    second_sha = hashlib.sha256(second).hexdigest()
    manifest = json.dumps(
        {
            "format": "pharmadesk.catalog.manifest/1",
            "latest_sequence": 2,
            "packages": [
                _entry(
                    package_id="pkg-1",
                    sequence=1,
                    sha256=first_sha,
                    size_bytes=len(first),
                    url="/pkg-1.pdcat",
                ),
                _entry(
                    package_id="pkg-2",
                    sequence=2,
                    sha256=second_sha,
                    size_bytes=len(second),
                    url="/pkg-2.pdcat",
                ),
            ],
        }
    ).encode()
    transport = _Transport(
        {
            f"{BASE}{MANIFEST_PATH}?since=0": (200, manifest),
            f"{BASE}/pkg-1.pdcat": (200, first),
            f"{BASE}/pkg-2.pdcat": (200, second),
        }
    )
    client = HttpCatalogClient(base_url=BASE, transport=transport)

    packages = client.fetch_packages()
    assert [item.ref.package_id for item in packages] == ["pkg-1", "pkg-2"]
    assert [item.data for item in packages] == [first, second]
    assert [item.sha256 for item in packages] == [first_sha, second_sha]
    assert [call[0] for call in transport.calls] == [
        f"{BASE}{MANIFEST_PATH}?since=0",
        f"{BASE}/pkg-1.pdcat",
        f"{BASE}/pkg-2.pdcat",
    ]


def test_fetch_packages_passes_since_and_handles_empty_manifest() -> None:
    body = _manifest_bytes(latest_sequence=5, packages=[])
    transport = _Transport({f"{BASE}{MANIFEST_PATH}?since=5": (200, body)})
    client = HttpCatalogClient(base_url=BASE, transport=transport)
    assert client.fetch_packages(since_sequence=5) == ()
    assert transport.calls == [(f"{BASE}{MANIFEST_PATH}?since=5", DEFAULT_TIMEOUT_SECONDS)]


def test_fetch_packages_stops_at_first_rejected_download() -> None:
    first = b"first package"
    first_sha = hashlib.sha256(first).hexdigest()
    manifest = json.dumps(
        {
            "format": "pharmadesk.catalog.manifest/1",
            "latest_sequence": 2,
            "packages": [
                _entry(
                    package_id="pkg-1",
                    sequence=1,
                    sha256=first_sha,
                    size_bytes=len(first),
                    url="/pkg-1.pdcat",
                ),
                _entry(
                    package_id="pkg-2",
                    sequence=2,
                    sha256="b" * 64,
                    size_bytes=4,
                    url="/pkg-2.pdcat",
                ),
            ],
        }
    ).encode()
    transport = _Transport(
        {
            f"{BASE}{MANIFEST_PATH}?since=0": (200, manifest),
            f"{BASE}/pkg-1.pdcat": (200, first),
            f"{BASE}/pkg-2.pdcat": (500, b""),
        }
    )
    client = HttpCatalogClient(base_url=BASE, transport=transport)
    with pytest.raises(CatalogOnlineError):
        client.fetch_packages()
    assert len(transport.calls) == 3
