"""Fetch multi-source drug datasets, merge safely and enforce a Quality Gate.

The script is designed for the owner's GitHub Actions workflow:

* Reads the ordered source registry from ``owner-tools/sources.json``.
* Probes every source through the GitHub commits API and falls back to the
  raw file's ``Last-Modified`` header when the API is unavailable.
* Uses the primary dataset normally, or switches to the fallback dataset when
  the primary fails or is older.
* When the fallback dataset is used, performs a smart merge against the latest
  signed ``.pdcat`` package: existing drugs keep their names, units and valid
  barcodes, matched prices are updated, and unmatched fallback drugs are added
  with deterministic ``FB-...`` global codes.
* Enforces the Quality Gate before writing the builder CSV: empty/corrupt
  output is rejected, and a drug-count drop greater than 5% compared with the
  latest package rejects the build/upload (the script exits non-zero).
"""

from __future__ import annotations

import argparse
import collections
import csv
import hashlib
import io
import json
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Protocol

ROOT = Path(__file__).resolve().parents[1]
OWNER_TOOLS = Path(__file__).resolve().parent
for _path in (ROOT / "src", OWNER_TOOLS):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from catalog_builder.catalog_data import ParsedCatalog, parse_catalog_rows  # noqa: E402
from catalog_builder.errors import CatalogBuilderError  # noqa: E402
from catalog_builder.spreadsheet import REQUIRED_COLUMNS, read_spreadsheet  # noqa: E402
from convert_eg_drugs import (  # noqa: E402
    FACTOR_TO_BASE,
    IS_BASE,
    TRADE_STATUS,
    UNIT_CODE,
    UNIT_NAME_AR,
    choose_company_spellings,
    clean_company,
    convert_rows,
    normalise_price,
)

from pharmadesk.application.catalog_keys import (  # noqa: E402
    CatalogKeyError,
    CatalogKeyring,
)
from pharmadesk.application.catalog_package import (  # noqa: E402
    CatalogPackageVerificationError,
    read_package_file,
)
from pharmadesk.domain.catalog_package import (  # noqa: E402
    CatalogDrug,
    CatalogPackage,
    CatalogPackageError,
    load_envelope,
)
from pharmadesk.domain.drug import normalize_ingredient  # noqa: E402
from pharmadesk.domain.money import Money  # noqa: E402
from pharmadesk.domain.quantity import Quantity  # noqa: E402
from pharmadesk.domain.text import compact_text  # noqa: E402

DEFAULT_SOURCES = OWNER_TOOLS / "sources.json"
DEFAULT_OUTPUT = OWNER_TOOLS / "catalog_eg_v1.csv"
DEFAULT_MANIFEST = ROOT / "dist" / "catalog" / "manifest.json"
DEFAULT_PACKAGES_DIR = ROOT / "dist" / "catalog" / "packages"
DEFAULT_TIMEOUT = 60.0
MAX_SOURCE_BYTES = 32 * 1024 * 1024
QUALITY_GATE_MAX_DROP_PERCENT = 5
FALLBACK_CODE_PREFIX = "FB-"
USER_AGENT = "PharmaDesk-catalog-updater/1.0"
GITHUB_API_BASE = "https://api.github.com"
RAW_GITHUB_BASE = "https://raw.githubusercontent.com"
SOURCES_SCHEMA = "pharmadesk.catalog.sources/1"

PRIMARY_REQUIRED_COLUMNS = {
    "id",
    "name",
    "arabic",
    "company",
    "price",
    "barcode",
    "barcode_valid",
}
FALLBACK_REQUIRED_COLUMNS = {
    "commercial_name_en",
    "manufacturer",
    "price_egp",
}

_REPOSITORY_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_ID_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_SOURCE_KEYS = {"id", "role", "repository", "branch", "path", "format"}
_ROLES = {"primary", "fallback"}
_FORMATS = {"eg_drugs_v1", "egyptian_drugs_v1"}


class CatalogMergeError(Exception):
    """Base error for multi-source fetch, merge and Quality Gate failures."""


class SourceError(CatalogMergeError):
    """A source could not be downloaded or parsed safely."""


class QualityGateError(CatalogMergeError):
    """The Quality Gate rejected the candidate catalogue."""


class TransportError(CatalogMergeError):
    """Network transport failed after all retries."""


@dataclass(frozen=True, slots=True)
class SourceDefinition:
    id: str
    role: str
    repository: str
    branch: str
    path: str
    format: str

    @property
    def raw_url(self) -> str:
        quoted_path = urllib.parse.quote(self.path, safe="/")
        return f"{RAW_GITHUB_BASE}/{self.repository}/{self.branch}/{quoted_path}"

    @property
    def commits_api_url(self) -> str:
        query = urllib.parse.urlencode(
            {"path": self.path, "sha": self.branch, "per_page": "1"}
        )
        return f"{GITHUB_API_BASE}/repos/{self.repository}/commits?{query}"


@dataclass(frozen=True, slots=True)
class HttpResult:
    status: int
    body: bytes = b""
    headers: Mapping[str, str] = field(default_factory=dict)

    def header(self, name: str) -> str | None:
        wanted = name.casefold()
        for key, value in self.headers.items():
            if key.casefold() == wanted:
                return value
        return None


class HttpTransport(Protocol):
    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> HttpResult: ...


class UrllibTransport:
    """Standard-library HTTP transport with bounded retries and safe errors."""

    def __init__(self, *, retries: int = 3, backoff_seconds: float = 1.0) -> None:
        self._retries = max(1, retries)
        self._backoff_seconds = max(0.0, backoff_seconds)

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> HttpResult:
        last_error: Exception | None = None
        for attempt in range(self._retries):
            request = urllib.request.Request(
                url,
                headers=dict(headers or {}),
                method=method.upper(),
            )
            try:
                with urllib.request.urlopen(request, timeout=timeout) as response:
                    body = (
                        b""
                        if method.upper() == "HEAD"
                        else response.read(MAX_SOURCE_BYTES + 1)
                    )
                    if len(body) > MAX_SOURCE_BYTES:
                        raise SourceError(
                            f"Source response exceeds {MAX_SOURCE_BYTES} bytes: {url}"
                        )
                    response_headers = {
                        str(key): str(value) for key, value in response.headers.items()
                    }
                    return HttpResult(
                        status=int(response.status),
                        body=body,
                        headers=response_headers,
                    )
            except urllib.error.HTTPError as exc:
                response_headers = {
                    str(key): str(value) for key, value in (exc.headers or {}).items()
                }
                if exc.code >= 500 and attempt + 1 < self._retries:
                    self._sleep(attempt)
                    continue
                return HttpResult(status=int(exc.code), body=b"", headers=response_headers)
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_error = exc
                if attempt + 1 < self._retries:
                    self._sleep(attempt)
                    continue
        raise TransportError(f"Network error for {url}: {last_error}")

    def _sleep(self, attempt: int) -> None:
        if self._backoff_seconds:
            time.sleep(min(self._backoff_seconds * (2**attempt), 5.0))


@dataclass(frozen=True, slots=True)
class SourceProbe:
    source_id: str
    reachable: bool
    last_modified: datetime | None = None
    commit_sha: str | None = None
    method: str = "none"
    size_bytes: int | None = None
    error: str | None = None


@dataclass(frozen=True, slots=True)
class QualityGateResult:
    base_drug_count: int
    candidate_drug_count: int
    dropped_drug_count: int
    drop_percent: str

    @property
    def passed(self) -> bool:
        return True


@dataclass(slots=True)
class Candidate:
    rows: list[dict[str, str]]
    mode: str
    stats: dict[str, object]


@dataclass(frozen=True, slots=True)
class MergeReport:
    selected_source_id: str
    selected_role: str
    selected_repository: str
    selected_path: str
    selected_format: str
    selection_reason: str
    probes: tuple[SourceProbe, ...]
    failed_attempts: tuple[tuple[str, str], ...]
    base_package: str
    base_drug_count: int
    output_drug_count: int
    output_path: str
    mode: str
    gate: QualityGateResult
    stats: Mapping[str, object]


# ------------------------------------------------------------------ source registry
def load_sources(path: Path | str = DEFAULT_SOURCES) -> tuple[SourceDefinition, ...]:
    source_path = Path(path)
    try:
        raw = source_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise CatalogMergeError(f"Unable to read sources registry {source_path}: {exc}") from exc
    try:
        document = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise CatalogMergeError(f"Invalid JSON in {source_path}: {exc.msg}") from exc
    if not isinstance(document, dict):
        raise CatalogMergeError(f"Sources registry must be a JSON object: {source_path}")
    if document.get("schema") != SOURCES_SCHEMA:
        raise CatalogMergeError(
            f"Unsupported sources schema in {source_path}: {document.get('schema')!r}"
        )
    entries = document.get("sources")
    if not isinstance(entries, list) or not entries:
        raise CatalogMergeError(f"Sources registry has no sources: {source_path}")

    result: list[SourceDefinition] = []
    seen_ids: set[str] = set()
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise CatalogMergeError(f"Source #{index + 1} must be a JSON object")
        unknown = sorted(set(entry) - _SOURCE_KEYS)
        missing = sorted(_SOURCE_KEYS - set(entry))
        if missing:
            raise CatalogMergeError(f"Source #{index + 1} is missing fields: {', '.join(missing)}")
        if unknown:
            raise CatalogMergeError(f"Source #{index + 1} has unknown fields: {', '.join(unknown)}")
        values = {key: str(entry[key]).strip() for key in _SOURCE_KEYS}
        role = values["role"]
        if role not in _ROLES:
            raise CatalogMergeError(f"Source #{index + 1} has invalid role: {role!r}")
        if index == 0 and role != "primary":
            raise CatalogMergeError("The first source must have role 'primary'")
        if index > 0 and role != "fallback":
            raise CatalogMergeError("Sources after the first must have role 'fallback'")
        source_id = values["id"]
        if not source_id or not _ID_RE.match(source_id):
            raise CatalogMergeError(f"Source #{index + 1} has an invalid id: {source_id!r}")
        if source_id in seen_ids:
            raise CatalogMergeError(f"Duplicate source id: {source_id}")
        seen_ids.add(source_id)
        repository = values["repository"]
        if not _REPOSITORY_RE.match(repository):
            raise CatalogMergeError(
                f"Source {source_id} repository must be in owner/repo form: {repository!r}"
            )
        branch = values["branch"]
        if not branch or any(character.isspace() for character in branch):
            raise CatalogMergeError(f"Source {source_id} has an invalid branch: {branch!r}")
        relative_path = values["path"].replace("\\", "/")
        if (
            not relative_path
            or relative_path.startswith("/")
            or ".." in relative_path.split("/")
        ):
            raise CatalogMergeError(f"Source {source_id} has an invalid path: {relative_path!r}")
        source_format = values["format"]
        if source_format not in _FORMATS:
            raise CatalogMergeError(
                f"Source {source_id} has an unsupported format: {source_format!r}"
            )
        result.append(
            SourceDefinition(
                id=source_id,
                role=role,
                repository=repository,
                branch=branch,
                path=relative_path,
                format=source_format,
            )
        )
    return tuple(result)


# ------------------------------------------------------------------------ probing
def _parse_timestamp(raw: str | None) -> datetime | None:
    if not raw:
        return None
    text = raw.strip()
    if not text:
        return None
    try:
        if re.match(r"^\d{4}-\d{2}-\d{2}", text):
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        else:
            parsed = parsedate_to_datetime(text)
    except (TypeError, ValueError):
        return None
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def probe_source(
    source: SourceDefinition,
    *,
    transport: HttpTransport,
    timeout: float = DEFAULT_TIMEOUT,
    token: str | None = None,
) -> SourceProbe:
    api_headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": USER_AGENT,
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        api_headers["Authorization"] = f"Bearer {token}"
    api_error = ""
    try:
        response = transport.request(
            "GET",
            source.commits_api_url,
            headers=api_headers,
            timeout=timeout,
        )
    except Exception as exc:
        api_error = f"GitHub API request failed: {exc}"
    else:
        if response.status == 200:
            try:
                payload = json.loads(response.body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                api_error = f"GitHub API returned invalid JSON: {exc}"
            else:
                if isinstance(payload, list) and payload:
                    entry = payload[0]
                    commit = entry.get("commit") if isinstance(entry, dict) else None
                    date_value: Any = None
                    if isinstance(commit, dict):
                        committer = commit.get("committer")
                        author = commit.get("author")
                        if isinstance(committer, dict):
                            date_value = committer.get("date")
                        if not date_value and isinstance(author, dict):
                            date_value = author.get("date")
                    last_modified = (
                        _parse_timestamp(date_value) if isinstance(date_value, str) else None
                    )
                    if last_modified is not None:
                        sha_value = entry.get("sha") if isinstance(entry, dict) else None
                        return SourceProbe(
                            source_id=source.id,
                            reachable=True,
                            last_modified=last_modified,
                            commit_sha=str(sha_value) if sha_value else None,
                            method="github-api",
                        )
                    api_error = "GitHub API response has no commit date"
                else:
                    api_error = "GitHub API returned no commits"
        else:
            api_error = f"GitHub API HTTP {response.status}"

    try:
        head = transport.request(
            "HEAD",
            source.raw_url,
            headers={"User-Agent": USER_AGENT},
            timeout=timeout,
        )
    except Exception as exc:
        return SourceProbe(
            source_id=source.id,
            reachable=False,
            error=f"{api_error}; Last-Modified check failed: {exc}",
        )
    if 200 <= head.status < 400:
        last_modified = _parse_timestamp(head.header("Last-Modified"))
        size_bytes: int | None = None
        length = head.header("Content-Length")
        if length and length.strip().isdigit():
            size_bytes = int(length.strip())
        return SourceProbe(
            source_id=source.id,
            reachable=True,
            last_modified=last_modified,
            method="last-modified",
            size_bytes=size_bytes,
            error=api_error or None,
        )
    return SourceProbe(
        source_id=source.id,
        reachable=False,
        error=f"{api_error}; HEAD HTTP {head.status}",
    )


def probe_sources(
    sources: tuple[SourceDefinition, ...],
    *,
    transport: HttpTransport,
    timeout: float = DEFAULT_TIMEOUT,
    token: str | None = None,
) -> tuple[SourceProbe, ...]:
    return tuple(
        probe_source(source, transport=transport, timeout=timeout, token=token)
        for source in sources
    )


def select_source_order(
    sources: tuple[SourceDefinition, ...],
    probes: tuple[SourceProbe, ...],
) -> list[SourceDefinition]:
    """Order sources for fetching: fresh primary first, newer/failed fallback next."""
    if not sources:
        return []
    primary = sources[0]
    fallbacks = list(sources[1:])
    probes_by_id = {probe.source_id: probe for probe in probes}
    primary_probe = probes_by_id.get(primary.id)
    if primary_probe is not None and primary_probe.reachable:
        newer: list[tuple[datetime, SourceDefinition]] = []
        if primary_probe.last_modified is not None:
            for fallback in fallbacks:
                fallback_probe = probes_by_id.get(fallback.id)
                if (
                    fallback_probe is not None
                    and fallback_probe.reachable
                    and fallback_probe.last_modified is not None
                    and fallback_probe.last_modified > primary_probe.last_modified
                ):
                    newer.append((fallback_probe.last_modified, fallback))
        if newer:
            chosen = max(newer, key=lambda item: item[0])[1]
            return [chosen, *[source for source in sources if source.id != chosen.id]]
        return [primary, *fallbacks]
    return [*fallbacks, primary]


# ------------------------------------------------------------------- HTTP fetching
def download_source(
    source: SourceDefinition,
    *,
    transport: HttpTransport,
    timeout: float = DEFAULT_TIMEOUT,
) -> bytes:
    response = transport.request(
        "GET",
        source.raw_url,
        headers={
            "Accept": "text/csv, text/plain;q=0.9, */*;q=0.1",
            "User-Agent": USER_AGENT,
        },
        timeout=timeout,
    )
    if response.status != 200:
        raise SourceError(f"Source {source.id} download failed: HTTP {response.status}")
    if not response.body or not response.body.strip():
        raise SourceError(f"Source {source.id} returned an empty file")
    if len(response.body) > MAX_SOURCE_BYTES:
        raise SourceError(f"Source {source.id} exceeds {MAX_SOURCE_BYTES} bytes")
    return response.body


def read_csv_payload(
    raw: bytes,
    *,
    source_label: str,
    required_columns: set[str],
) -> list[dict[str, str]]:
    if not raw or not raw.strip():
        raise SourceError(f"Source {source_label}: file is empty")
    if b"\x00" in raw:
        raise SourceError(f"Source {source_label}: file is corrupt (contains NUL bytes)")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise SourceError(f"Source {source_label}: file is not valid UTF-8 ({exc})") from exc
    if not text.strip():
        raise SourceError(f"Source {source_label}: file is empty")
    try:
        parsed_rows = list(csv.reader(io.StringIO(text, newline="")))
    except csv.Error as exc:
        raise SourceError(f"Source {source_label}: corrupt CSV ({exc})") from exc
    if not parsed_rows:
        raise SourceError(f"Source {source_label}: file is empty")
    header = [cell.strip().lstrip("\ufeff") for cell in parsed_rows[0]]
    if not header or not any(header):
        raise SourceError(f"Source {source_label}: missing CSV header")
    if len(set(header)) != len(header):
        raise SourceError(f"Source {source_label}: duplicate CSV header columns")
    missing = sorted(required_columns - set(header))
    if missing:
        raise SourceError(
            f"Source {source_label}: corrupt schema, missing columns: {', '.join(missing)}"
        )
    rows: list[dict[str, str]] = []
    for line_number, cells in enumerate(parsed_rows[1:], start=2):
        if not any(cell.strip() for cell in cells):
            continue
        if len(cells) > len(header) and any(cell.strip() for cell in cells[len(header) :]):
            raise SourceError(
                f"Source {source_label}: corrupt row {line_number} has extra columns"
            )
        values = {
            column: (cells[index].strip() if index < len(cells) else "")
            for index, column in enumerate(header)
        }
        rows.append(values)
    if not rows:
        raise SourceError(f"Source {source_label}: file has no data rows")
    return rows


# --------------------------------------------------------------- base package loading
def latest_base_package_path(
    manifest_path: Path | str = DEFAULT_MANIFEST,
    packages_dir: Path | str | None = None,
) -> Path:
    manifest = Path(manifest_path)
    if not manifest.is_file():
        raise CatalogMergeError(
            f"Latest catalogue manifest is missing: {manifest}; a base .pdcat package is required"
        )
    try:
        document = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise CatalogMergeError(f"Unable to read catalogue manifest {manifest}: {exc}") from exc
    packages = document.get("packages") if isinstance(document, dict) else None
    if not isinstance(packages, list) or not packages:
        raise CatalogMergeError(f"Catalogue manifest has no packages: {manifest}")
    entries: list[tuple[int, dict[str, Any]]] = []
    for entry in packages:
        if not isinstance(entry, dict):
            raise CatalogMergeError(
                f"Catalogue manifest has a non-object package entry: {manifest}"
            )
        try:
            sequence = int(entry["sequence"])
        except (KeyError, TypeError, ValueError) as exc:
            raise CatalogMergeError(
                f"Catalogue manifest entry has invalid sequence: {entry!r}"
            ) from exc
        entries.append((sequence, entry))
    sequence, latest = max(entries, key=lambda item: item[0])
    url = urllib.parse.urlsplit(str(latest.get("url", "")))
    filename = urllib.parse.unquote(url.path.rsplit("/", 1)[-1])
    if not filename or Path(filename).name != filename:
        raise CatalogMergeError(f"Latest manifest entry has an invalid package URL: {latest!r}")
    directory = Path(packages_dir) if packages_dir is not None else manifest.parent / "packages"
    package_path = directory / filename
    if not package_path.is_file():
        raise CatalogMergeError(
            f"Latest base package (sequence {sequence}) is missing: {package_path}"
        )
    expected_sha = str(latest.get("sha256", "")).strip().lower()
    if expected_sha:
        try:
            actual_sha = hashlib.sha256(package_path.read_bytes()).hexdigest()
        except OSError as exc:
            raise CatalogMergeError(f"Unable to read base package {package_path}: {exc}") from exc
        if actual_sha != expected_sha:
            raise CatalogMergeError(
                f"Base package checksum does not match manifest: {package_path}"
            )
    expected_size = latest.get("size_bytes")
    if (
        isinstance(expected_size, int)
        and expected_size > 0
        and package_path.stat().st_size != expected_size
    ):
        raise CatalogMergeError(f"Base package size does not match manifest: {package_path}")
    return package_path


def load_verified_base(
    base_path: Path | str,
    *,
    keyring: CatalogKeyring | None = None,
    base_public_key: str | None = None,
) -> CatalogPackage:
    path = Path(base_path)
    if not path.is_file():
        raise CatalogMergeError(f"Base catalogue package is missing: {path}")
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise CatalogMergeError(f"Unable to read base package {path}: {exc}") from exc
    if not raw.strip():
        raise CatalogMergeError(f"Base package is empty: {path}")
    try:
        envelope = load_envelope(raw)
    except CatalogPackageError as exc:
        raise CatalogMergeError(f"Base package is corrupt: {exc}") from exc
    envelope_key_id = str(envelope["key_id"])

    if base_public_key is not None:
        cleaned = base_public_key.strip().lower()
        if not re.fullmatch(r"[0-9a-f]{64}", cleaned):
            raise CatalogMergeError("--base-public-key must be exactly 64 hex characters")
        try:
            resolved_keyring = CatalogKeyring.from_mapping({envelope_key_id: cleaned})
        except CatalogKeyError as exc:
            raise CatalogMergeError(f"Invalid --base-public-key: {exc}") from exc
    else:
        resolved_keyring = keyring if keyring is not None else CatalogKeyring.from_env()
    if not resolved_keyring.has_key(envelope_key_id):
        raise CatalogMergeError(
            f"No trusted public key is configured for base package key {envelope_key_id!r}"
        )
    try:
        signed = read_package_file(path, resolved_keyring)
    except CatalogPackageVerificationError as exc:
        raise CatalogMergeError(f"Base package verification failed for {path}: {exc}") from exc
    return signed.package


# ------------------------------------------------------------- base package -> rows
def _ingredients_text(drug: CatalogDrug) -> str:
    return "; ".join(
        f"{ingredient.name} {ingredient.strength.text()}" for ingredient in drug.ingredients
    )


def _find_base_unit_index(drug: CatalogDrug) -> int:
    units = drug.units
    if not units:
        raise CatalogMergeError(f"Base drug {drug.global_code} has no units")
    candidates = [
        index for index, unit in enumerate(units) if unit.factor_to_base == Quantity("1")
    ]
    if not candidates:
        raise CatalogMergeError(f"Base drug {drug.global_code} has no base unit with factor 1")
    preferred = [
        index for index in candidates if units[index].name_ar == drug.base_unit_name
    ]
    if preferred:
        return preferred[0]
    default_sale = [index for index in candidates if units[index].is_default_sale]
    if default_sale:
        return default_sale[0]
    return candidates[0]


def base_package_to_builder_rows(
    package: CatalogPackage,
) -> tuple[list[str], dict[str, list[dict[str, str]]], dict[str, dict[str, str]]]:
    manufacturers = {manufacturer.code: manufacturer.name for manufacturer in package.manufacturers}
    ordered_codes: list[str] = []
    rows_by_code: dict[str, list[dict[str, str]]] = {}
    base_row_by_code: dict[str, dict[str, str]] = {}
    for drug in package.drugs:
        manufacturer_name = manufacturers.get(drug.manufacturer_code)
        if not manufacturer_name:
            raise CatalogMergeError(
                f"Base drug {drug.global_code} references missing manufacturer "
                f"{drug.manufacturer_code}"
            )
        base_index = _find_base_unit_index(drug)
        rows: list[dict[str, str]] = []
        for index, unit in enumerate(drug.units):
            is_base = index == base_index
            unit_code = UNIT_CODE if is_base else f"unit-{index + 1}"
            row = {
                "global_code": drug.global_code,
                "name_ar": drug.name_ar,
                "name_en": drug.name_en,
                "trade_status": drug.trade_status,
                "manufacturer": manufacturer_name,
                "form": drug.form,
                "strength": drug.strength,
                "ingredients": _ingredients_text(drug),
                "unit_code": unit_code,
                "unit_name_ar": unit.name_ar,
                "factor_to_base": str(unit.factor_to_base),
                "is_base": "true" if is_base else "false",
                "retail_price": str(unit.retail_price),
                "barcode": ";".join(unit.barcodes),
            }
            rows.append(row)
            if is_base:
                base_row_by_code[drug.global_code] = row
        ordered_codes.append(drug.global_code)
        rows_by_code[drug.global_code] = rows
    return ordered_codes, rows_by_code, base_row_by_code


# ------------------------------------------------------------------- primary source
def build_primary_candidate(
    raw_rows: list[dict[str, str]],
    base_package: CatalogPackage,
) -> Candidate:
    output_rows, stats = convert_rows(raw_rows)
    if not output_rows:
        raise SourceError("Primary dataset produced no usable catalogue rows")
    base_barcodes: dict[tuple[str, str], tuple[str, ...]] = {}
    for drug in base_package.drugs:
        for unit in drug.units:
            if unit.barcodes:
                base_barcodes[(drug.global_code, unit.name_ar)] = unit.barcodes
    preserved = 0
    for row in output_rows:
        if not row.get("barcode"):
            existing = base_barcodes.get((row["global_code"], row["unit_name_ar"]))
            if existing:
                row["barcode"] = ";".join(existing)
                preserved += len(existing)
    stats["preserved_base_barcodes"] = preserved
    return Candidate(rows=output_rows, mode="primary", stats=dict(stats))


# ------------------------------------------------------------------ fallback merge
def _fallback_global_code(identity: tuple[str, str], used_codes: set[str]) -> str:
    digest = hashlib.sha256("\x1f".join(identity).encode("utf-8")).hexdigest().upper()
    base_code = f"{FALLBACK_CODE_PREFIX}{digest[:12]}"
    if base_code not in used_codes:
        return base_code
    suffix = 2
    while f"{base_code}-{suffix}" in used_codes:
        suffix += 1
    return f"{base_code}-{suffix}"


def smart_merge_fallback(
    fallback_rows: list[dict[str, str]],
    base_package: CatalogPackage,
) -> tuple[list[dict[str, str]], dict[str, object]]:
    """Merge fallback rows onto the latest package without losing base barcodes."""
    manufacturers = {
        manufacturer.code: manufacturer.name for manufacturer in base_package.manufacturers
    }
    ordered_codes, rows_by_code, base_row_by_code = base_package_to_builder_rows(base_package)
    merged_rows: list[dict[str, str]] = [
        row for code in ordered_codes for row in rows_by_code[code]
    ]
    base_barcode_count = sum(
        len(unit.barcodes) for drug in base_package.drugs for unit in drug.units
    )

    by_name: dict[str, list[str]] = collections.defaultdict(list)
    by_name_company: dict[tuple[str, str], list[str]] = collections.defaultdict(list)
    for drug in base_package.drugs:
        name_fold = normalize_ingredient(drug.name_en or drug.name_ar)
        company_fold = normalize_ingredient(manufacturers[drug.manufacturer_code])
        by_name[name_fold].append(drug.global_code)
        by_name_company[(name_fold, company_fold)].append(drug.global_code)

    placeholder_display, canonical_companies = choose_company_spellings(
        [{"company": row.get("manufacturer", "")} for row in fallback_rows]
    )
    base_manufacturer_by_fold: dict[str, str] = {}
    for name in manufacturers.values():
        base_manufacturer_by_fold.setdefault(normalize_ingredient(name), name)

    def resolve_company(raw: str) -> tuple[str, str]:
        cleaned = clean_company(raw)
        if not cleaned:
            key = normalize_ingredient(placeholder_display)
            return base_manufacturer_by_fold.get(key, placeholder_display), key
        key = normalize_ingredient(cleaned)
        display = base_manufacturer_by_fold.get(key) or canonical_companies.get(key, cleaned)
        return display, key

    used_codes = set(ordered_codes)
    new_identities: set[tuple[str, str]] = set()
    matched_codes: set[str] = set()
    price_changed_codes: set[str] = set()
    new_codes: list[str] = []
    stats: dict[str, object] = {
        "fallback_rows": len(fallback_rows),
        "usable_rows": 0,
        "matched_rows": 0,
        "matched_by_name_company": 0,
        "matched_by_unique_name": 0,
        "matched_drugs": 0,
        "price_changed_drugs": 0,
        "new_drugs_added": 0,
        "ambiguous_rows_skipped": 0,
        "duplicate_new_rows_skipped": 0,
        "invalid_rows_skipped": 0,
        "base_barcodes_preserved": base_barcode_count,
    }
    for row in fallback_rows:
        name_en = compact_text(row.get("commercial_name_en", ""))
        if not name_en:
            stats["invalid_rows_skipped"] = int(stats["invalid_rows_skipped"]) + 1
            continue
        price, _reason = normalise_price(row.get("price_egp", ""))
        if price is None:
            stats["invalid_rows_skipped"] = int(stats["invalid_rows_skipped"]) + 1
            continue
        stats["usable_rows"] = int(stats["usable_rows"]) + 1
        company_name, company_fold = resolve_company(row.get("manufacturer", ""))
        name_fold = normalize_ingredient(name_en)

        matched_code: str | None = None
        exact_matches = by_name_company.get((name_fold, company_fold), [])
        if len(exact_matches) == 1:
            matched_code = exact_matches[0]
            stats["matched_by_name_company"] = int(stats["matched_by_name_company"]) + 1
        else:
            name_matches = by_name.get(name_fold, [])
            if len(name_matches) == 1:
                matched_code = name_matches[0]
                stats["matched_by_unique_name"] = int(stats["matched_by_unique_name"]) + 1
            elif len(name_matches) > 1:
                stats["ambiguous_rows_skipped"] = int(stats["ambiguous_rows_skipped"]) + 1
                continue

        if matched_code is not None:
            base_row = base_row_by_code[matched_code]
            if Money(base_row["retail_price"]) != Money(price):
                base_row["retail_price"] = price
                price_changed_codes.add(matched_code)
            matched_codes.add(matched_code)
            stats["matched_rows"] = int(stats["matched_rows"]) + 1
            continue

        identity = (name_fold, company_fold)
        if identity in new_identities:
            stats["duplicate_new_rows_skipped"] = int(stats["duplicate_new_rows_skipped"]) + 1
            continue
        code = _fallback_global_code(identity, used_codes)
        used_codes.add(code)
        new_identities.add(identity)
        new_codes.append(code)
        name_ar = compact_text(row.get("commercial_name_ar", "")) or name_en
        merged_rows.append(
            {
                "global_code": code,
                "name_ar": name_ar,
                "name_en": name_en,
                "trade_status": TRADE_STATUS,
                "manufacturer": company_name,
                "form": "",
                "strength": "",
                "ingredients": "",
                "unit_code": UNIT_CODE,
                "unit_name_ar": UNIT_NAME_AR,
                "factor_to_base": FACTOR_TO_BASE,
                "is_base": IS_BASE,
                "retail_price": price,
                "barcode": "",
            }
        )
        stats["new_drugs_added"] = int(stats["new_drugs_added"]) + 1

    if int(stats["usable_rows"]) == 0:
        raise SourceError("Fallback dataset has no usable rows after validation")
    stats["matched_drugs"] = len(matched_codes)
    stats["price_changed_drugs"] = len(price_changed_codes)
    stats["new_global_codes"] = list(new_codes)
    return merged_rows, stats


# ------------------------------------------------------------------ candidate build
def build_candidate(
    source: SourceDefinition,
    raw: bytes,
    base_package: CatalogPackage,
) -> Candidate:
    if source.format == "eg_drugs_v1":
        rows = read_csv_payload(
            raw,
            source_label=source.id,
            required_columns=PRIMARY_REQUIRED_COLUMNS,
        )
        return build_primary_candidate(rows, base_package)
    if source.format == "egyptian_drugs_v1":
        rows = read_csv_payload(
            raw,
            source_label=source.id,
            required_columns=FALLBACK_REQUIRED_COLUMNS,
        )
        merged_rows, stats = smart_merge_fallback(rows, base_package)
        return Candidate(rows=merged_rows, mode="fallback_smart_merge", stats=stats)
    raise SourceError(f"Unsupported source format: {source.format}")


# ------------------------------------------------------------ Quality Gate & output
def enforce_quality_gate(
    candidate_drug_count: int,
    base_drug_count: int,
    *,
    source_label: str = "candidate",
) -> QualityGateResult:
    """Reject empty candidates and drug-count drops strictly greater than 5%."""
    if candidate_drug_count <= 0:
        raise QualityGateError(
            f"Quality Gate: {source_label}: candidate catalogue is empty (0 drugs)"
        )
    if base_drug_count <= 0:
        return QualityGateResult(
            base_drug_count=base_drug_count,
            candidate_drug_count=candidate_drug_count,
            dropped_drug_count=0,
            drop_percent="0.00",
        )
    dropped = max(0, base_drug_count - candidate_drug_count)
    percent = (Decimal(dropped) * Decimal(100)) / Decimal(base_drug_count)
    if dropped > 0 and dropped * 100 > base_drug_count * QUALITY_GATE_MAX_DROP_PERCENT:
        raise QualityGateError(
            f"Quality Gate: {source_label}: drug count dropped from {base_drug_count} "
            f"to {candidate_drug_count} ({percent:.2f}% > "
            f"{QUALITY_GATE_MAX_DROP_PERCENT}%); build/upload rejected"
        )
    return QualityGateResult(
        base_drug_count=base_drug_count,
        candidate_drug_count=candidate_drug_count,
        dropped_drug_count=dropped,
        drop_percent=f"{percent:.2f}",
    )


def validate_builder_csv(
    path: Path | str,
    *,
    source_label: str = "candidate",
) -> ParsedCatalog:
    csv_path = Path(path)
    try:
        raw = csv_path.read_bytes()
    except OSError as exc:
        raise QualityGateError(
            f"Quality Gate: {source_label}: unable to read candidate CSV: {exc}"
        ) from exc
    if not raw or not raw.strip():
        raise QualityGateError(f"Quality Gate: {source_label}: candidate CSV is empty")
    try:
        rows = read_spreadsheet(csv_path)
        parsed = parse_catalog_rows(rows)
    except CatalogBuilderError as exc:
        raise QualityGateError(
            f"Quality Gate: {source_label}: candidate CSV is corrupt: {exc}"
        ) from exc
    if not parsed.drugs:
        raise QualityGateError(f"Quality Gate: {source_label}: candidate catalogue is empty")
    return parsed


def _write_temp_builder_csv(output_path: Path, rows: list[dict[str, str]]) -> Path:
    try:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(
            prefix=f".{output_path.stem}.",
            suffix=".csv",
            dir=str(output_path.parent),
        )
    except OSError as exc:
        raise CatalogMergeError(
            f"Unable to create temporary output near {output_path}: {exc}"
        ) from exc
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.DictWriter(
                handle,
                fieldnames=list(REQUIRED_COLUMNS),
                extrasaction="raise",
                lineterminator="\r\n",
            )
            writer.writeheader()
            writer.writerows(rows)
            handle.flush()
            os.fsync(handle.fileno())
    except (OSError, ValueError) as exc:
        temp_path.unlink(missing_ok=True)
        raise CatalogMergeError(f"Unable to write candidate CSV {output_path}: {exc}") from exc
    return temp_path


# -------------------------------------------------------------------- orchestration
def _selection_reason(
    selected: SourceDefinition,
    sources: tuple[SourceDefinition, ...],
    probes: tuple[SourceProbe, ...],
    failures: list[tuple[str, Exception]],
) -> str:
    if failures:
        failed_ids = ",".join(source_id for source_id, _ in failures)
        return f"{selected.role}_after_failure({failed_ids})"
    if selected.role == "fallback":
        primary_probe = next((probe for probe in probes if probe.source_id == sources[0].id), None)
        if primary_probe is not None and not primary_probe.reachable:
            return "primary_unreachable"
        if primary_probe is not None and primary_probe.last_modified is not None:
            selected_probe = next(
                (probe for probe in probes if probe.source_id == selected.id), None
            )
            if (
                selected_probe is not None
                and selected_probe.last_modified is not None
                and selected_probe.last_modified > primary_probe.last_modified
            ):
                return "fallback_newer"
        return "fallback"
    return "primary"


def run_fetch_and_merge(
    *,
    sources_path: Path | str = DEFAULT_SOURCES,
    output_path: Path | str = DEFAULT_OUTPUT,
    base_path: Path | str | None = None,
    manifest_path: Path | str = DEFAULT_MANIFEST,
    packages_dir: Path | str | None = None,
    transport: HttpTransport | None = None,
    keyring: CatalogKeyring | None = None,
    base_public_key: str | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    github_token: str | None = None,
) -> MergeReport:
    sources = load_sources(sources_path)
    resolved_base_path = (
        Path(base_path)
        if base_path is not None
        else latest_base_package_path(manifest_path, packages_dir)
    )
    base_package = load_verified_base(
        resolved_base_path,
        keyring=keyring,
        base_public_key=base_public_key,
    )
    resolved_transport = transport if transport is not None else UrllibTransport()
    token = github_token
    if token is None:
        token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    probes = probe_sources(
        sources,
        transport=resolved_transport,
        timeout=timeout,
        token=token,
    )
    order = select_source_order(sources, probes)
    output = Path(output_path)
    base_drug_count = len(base_package.drugs)
    failures: list[tuple[str, Exception]] = []

    for source in order:
        try:
            raw = download_source(source, transport=resolved_transport, timeout=timeout)
            candidate = build_candidate(source, raw, base_package)
            temp_path = _write_temp_builder_csv(output, candidate.rows)
            try:
                parsed = validate_builder_csv(temp_path, source_label=source.id)
                gate = enforce_quality_gate(
                    len(parsed.drugs),
                    base_drug_count,
                    source_label=source.id,
                )
                os.replace(temp_path, output)
            except Exception:
                temp_path.unlink(missing_ok=True)
                raise
        except CatalogMergeError as exc:
            failures.append((source.id, exc))
            continue
        report = MergeReport(
            selected_source_id=source.id,
            selected_role=source.role,
            selected_repository=source.repository,
            selected_path=source.path,
            selected_format=source.format,
            selection_reason=_selection_reason(source, sources, probes, failures),
            probes=probes,
            failed_attempts=tuple((source_id, str(exc)) for source_id, exc in failures),
            base_package=str(resolved_base_path),
            base_drug_count=base_drug_count,
            output_drug_count=len(parsed.drugs),
            output_path=str(output),
            mode=candidate.mode,
            gate=gate,
            stats=candidate.stats,
        )
        return report

    details = "; ".join(f"{source_id}: {exc}" for source_id, exc in failures)
    if failures and all(isinstance(exc, QualityGateError) for _, exc in failures):
        raise QualityGateError(f"All sources rejected by Quality Gate: {details}")
    raise CatalogMergeError(f"All catalogue sources failed: {details}")


# ------------------------------------------------------------------------------ CLI
def _print_report(report: MergeReport) -> None:
    print(f"Selected source:       {report.selected_source_id} ({report.selected_role})")
    print(f"Repository:            {report.selected_repository}")
    print(f"Path:                  {report.selected_path}")
    print(f"Selection reason:      {report.selection_reason}")
    print("Source probes:")
    for probe in report.probes:
        timestamp = probe.last_modified.isoformat() if probe.last_modified else "unknown"
        state = "reachable" if probe.reachable else "unreachable"
        print(
            f"  - {probe.source_id}: {state}, method={probe.method}, "
            f"last_modified={timestamp}, error={probe.error or '-'}"
        )
    if report.failed_attempts:
        print("Failed attempts before selection:")
        for source_id, error in report.failed_attempts:
            print(f"  - {source_id}: {error}")
    print(f"Mode:                  {report.mode}")
    print(f"Base package:          {report.base_package}")
    print(f"Base drugs:            {report.base_drug_count}")
    print(f"Output drugs:          {report.output_drug_count}")
    print(
        f"Quality Gate:          passed "
        f"(drop={report.gate.dropped_drug_count}, {report.gate.drop_percent}%, "
        f"limit={QUALITY_GATE_MAX_DROP_PERCENT}%)"
    )
    print(f"Output CSV:            {report.output_path}")
    for key in (
        "matched_rows",
        "matched_drugs",
        "price_changed_drugs",
        "new_drugs_added",
        "ambiguous_rows_skipped",
        "duplicate_new_rows_skipped",
        "invalid_rows_skipped",
        "preserved_base_barcodes",
    ):
        if key in report.stats:
            print(f"  {key}: {report.stats[key]}")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Fetch multi-source Egyptian drug datasets, smart-merge with the latest "
            "signed .pdcat package and enforce the 5% Quality Gate."
        )
    )
    parser.add_argument("--sources", default=str(DEFAULT_SOURCES), help="sources.json path")
    parser.add_argument("--output", default=str(DEFAULT_OUTPUT), help="builder CSV output path")
    parser.add_argument(
        "--base",
        default=None,
        help="Explicit base .pdcat path (default: latest package from manifest.json)",
    )
    parser.add_argument(
        "--manifest",
        default=str(DEFAULT_MANIFEST),
        help="Latest catalogue manifest.json when --base is omitted",
    )
    parser.add_argument(
        "--base-public-key",
        default=None,
        help="Optional 64-hex public key override for verifying the base package",
    )
    parser.add_argument(
        "--timeout", type=float, default=DEFAULT_TIMEOUT, help="HTTP timeout seconds"
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        report = run_fetch_and_merge(
            sources_path=Path(args.sources),
            output_path=Path(args.output),
            base_path=Path(args.base) if args.base else None,
            manifest_path=Path(args.manifest),
            base_public_key=args.base_public_key,
            timeout=float(args.timeout),
        )
    except CatalogMergeError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    _print_report(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
