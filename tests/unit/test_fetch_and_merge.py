"""Unit tests for multi-source fetch, smart merge and the 5% Quality Gate."""

from __future__ import annotations

import csv
import hashlib
import io
import json
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path

import fetch_and_merge as fm
import pytest
from catalog_builder.spreadsheet import REQUIRED_COLUMNS
from tests.support import (
    CATALOG_PUBLIC_KEY,
    catalog_barcode,
    catalog_drug,
    catalog_keyring,
    catalog_manufacturer,
    catalog_package,
    catalog_unit,
    signed_catalog_package,
)

from pharmadesk.application.catalog_keys import CatalogKeyring
from pharmadesk.domain.catalog_package import CatalogPackage


class FakeTransport:
    """Routes requests to a test handler and records each call."""

    def __init__(
        self,
        handler: Callable[[str, str, Mapping[str, str] | None], fm.HttpResult],
    ) -> None:
        self._handler = handler
        self.calls: list[tuple[str, str]] = []

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        timeout: float = fm.DEFAULT_TIMEOUT,
    ) -> fm.HttpResult:
        del timeout
        self.calls.append((method, url))
        return self._handler(method, url, headers)


def _api_ok(date: str, sha: str = "abc123") -> fm.HttpResult:
    payload = [{"sha": sha, "commit": {"committer": {"date": date}}}]
    return fm.HttpResult(status=200, body=json.dumps(payload).encode("utf-8"))


def _base_package() -> CatalogPackage:
    manufacturers = (
        catalog_manufacturer("MFR-001", name="Alpha Pharma"),
        catalog_manufacturer("MFR-002", name="Beta Labs"),
        catalog_manufacturer("MFR-003", name='Quote "Co"'),
    )
    drugs = (
        catalog_drug(
            "EG-00001",
            name_ar="باراسيتامول",
            name_en="Paracetamol 500",
            manufacturer_code="MFR-001",
            units=(
                catalog_unit(
                    "علبة",
                    factor_to_base="1",
                    retail_price="25.00",
                    is_default_sale=True,
                    is_default_purchase=True,
                    barcodes=(catalog_barcode(1), catalog_barcode(2)),
                ),
                catalog_unit(
                    "كرتونة",
                    factor_to_base="10",
                    retail_price="250.00",
                    barcodes=(catalog_barcode(7),),
                ),
            ),
        ),
        catalog_drug(
            "EG-00002",
            name_ar="أموكسيسيلين",
            name_en="Amoxicillin 500",
            manufacturer_code="MFR-002",
            units=(
                catalog_unit(
                    "علبة",
                    factor_to_base="1",
                    retail_price="40.00",
                    is_default_sale=True,
                    barcodes=(catalog_barcode(3),),
                ),
            ),
        ),
        catalog_drug(
            "EG-00003",
            name_ar="مكرر",
            name_en="Duplicate Name",
            manufacturer_code="MFR-001",
            units=(
                catalog_unit(
                    "علبة",
                    factor_to_base="1",
                    retail_price="10.00",
                    is_default_sale=True,
                    barcodes=(catalog_barcode(4),),
                ),
            ),
        ),
        catalog_drug(
            "EG-00004",
            name_ar="مكرر",
            name_en="Duplicate Name",
            manufacturer_code="MFR-002",
            units=(
                catalog_unit(
                    "علبة",
                    factor_to_base="1",
                    retail_price="12.00",
                    is_default_sale=True,
                    barcodes=(catalog_barcode(5),),
                ),
            ),
        ),
        catalog_drug(
            "EG-00005",
            name_ar="مقتبس",
            name_en="Quoted Maker Drug",
            manufacturer_code="MFR-003",
            units=(
                catalog_unit(
                    "علبة",
                    factor_to_base="1",
                    retail_price="20.00",
                    is_default_sale=True,
                    barcodes=(catalog_barcode(6),),
                ),
            ),
        ),
    )
    return catalog_package(manufacturers=manufacturers, drugs=drugs)


def _primary_row(
    drug_id: int,
    name: str,
    *,
    price: str = "10.0",
    barcode: str = "",
    barcode_valid: str = "0",
    company: str = "Alpha Pharma",
    arabic: str = "دواء",
) -> dict[str, str]:
    return {
        "id": str(drug_id),
        "name": name,
        "arabic": arabic,
        "company": company,
        "price": price,
        "barcode": barcode,
        "barcode_valid": barcode_valid,
    }


def _fallback_row(
    name: str,
    manufacturer: str,
    price: str,
    *,
    arabic: str = "دواء",
) -> dict[str, str]:
    return {
        "commercial_name_en": name,
        "commercial_name_ar": arabic,
        "manufacturer": manufacturer,
        "price_egp": price,
    }


def _csv_bytes(header: list[str], rows: list[list[str]]) -> bytes:
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, lineterminator="\r\n")
    writer.writerow(header)
    writer.writerows(rows)
    return buffer.getvalue().encode("utf-8-sig")


def _primary_csv(rows: list[dict[str, str]]) -> bytes:
    header = ["id", "name", "arabic", "company", "price", "barcode", "barcode_valid"]
    return _csv_bytes(header, [[row[column] for column in header] for row in rows])


def _fallback_csv(rows: list[dict[str, str]]) -> bytes:
    header = ["commercial_name_en", "commercial_name_ar", "manufacturer", "price_egp"]
    return _csv_bytes(header, [[row[column] for column in header] for row in rows])


def _write_sources(path: Path, document: object) -> Path:
    path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
    return path


def _valid_source(
    source_id: str = "primary",
    role: str = "primary",
    *,
    repository: str = "mahmoudfalous/eg-drugs",
    path: str = "data/eg_drugs.csv",
    fmt: str = "eg_drugs_v1",
) -> dict[str, str]:
    return {
        "id": source_id,
        "role": role,
        "repository": repository,
        "branch": "main",
        "path": path,
        "format": fmt,
    }


def _sources_document(*sources: dict[str, str]) -> dict[str, object]:
    return {"schema": fm.SOURCES_SCHEMA, "sources": list(sources)}


def _write_base(tmp_path: Path) -> tuple[Path, Path, CatalogPackage]:
    package = _base_package()
    packages_dir = tmp_path / "dist" / "packages"
    packages_dir.mkdir(parents=True)
    package_path = packages_dir / "catalog-0001.pdcat"
    data = signed_catalog_package(package)
    package_path.write_bytes(data)
    manifest_path = tmp_path / "dist" / "manifest.json"
    document = {
        "latest_sequence": 1,
        "packages": [
            {
                "sequence": 1,
                "url": (
                    "https://example.github.io/repo/v1/catalog/packages/"
                    "catalog-0001.pdcat"
                ),
                "sha256": hashlib.sha256(data).hexdigest(),
                "size_bytes": len(data),
            }
        ],
    }
    manifest_path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
    return package_path, manifest_path, package


def _make_transport(
    *,
    primary_csv: bytes,
    fallback_csv: bytes = b"",
    primary_date: str = "2026-10-30T14:02:30Z",
    fallback_date: str = "2026-06-20T12:49:51Z",
    primary_unreachable: bool = False,
    fallback_unreachable: bool = False,
    primary_api_status: int = 200,
    fallback_api_status: int = 200,
) -> FakeTransport:
    def is_primary(url: str) -> bool:
        return "mahmoudfalous/eg-drugs" in url

    def handler(
        method: str, url: str, headers: Mapping[str, str] | None
    ) -> fm.HttpResult:
        del headers
        primary = is_primary(url)
        if "api.github.com" in url:
            if primary:
                if primary_unreachable:
                    return fm.HttpResult(status=404)
                if primary_api_status != 200:
                    return fm.HttpResult(status=primary_api_status)
                return _api_ok(primary_date, "primary-sha")
            if fallback_unreachable:
                return fm.HttpResult(status=404)
            if fallback_api_status != 200:
                return fm.HttpResult(status=fallback_api_status)
            return _api_ok(fallback_date, "fallback-sha")
        if method == "HEAD":
            unreachable = primary_unreachable if primary else fallback_unreachable
            if unreachable:
                return fm.HttpResult(status=404)
            return fm.HttpResult(status=200, headers={"Content-Length": "1234"})
        if method == "GET":
            if primary:
                if primary_unreachable:
                    return fm.HttpResult(status=404)
                return fm.HttpResult(status=200, body=primary_csv)
            if fallback_unreachable:
                return fm.HttpResult(status=404)
            return fm.HttpResult(status=200, body=fallback_csv)
        return fm.HttpResult(status=405)

    return FakeTransport(handler)


# ------------------------------------------------------------- source registry
def test_sources_registry_loads_ordered_primary_and_fallback() -> None:
    sources = fm.load_sources(fm.DEFAULT_SOURCES)
    assert [source.id for source in sources] == ["primary", "fallback"]
    assert [source.role for source in sources] == ["primary", "fallback"]
    assert sources[0].repository == "mahmoudfalous/eg-drugs"
    assert sources[0].path == "data/eg_drugs.csv"
    assert sources[0].format == "eg_drugs_v1"
    assert sources[1].repository == "karem505/egyptian-drug-database"
    assert sources[1].path == "data/egyptian-drugs.csv"
    assert sources[1].format == "egyptian_drugs_v1"
    assert sources[0].raw_url.startswith("https://raw.githubusercontent.com/")
    assert "path=data%2Feg_drugs.csv" in sources[0].commits_api_url


@pytest.mark.parametrize(
    ("document", "message"),
    [
        ({"schema": "wrong", "sources": [_valid_source()]}, "Unsupported sources schema"),
        (_sources_document(), "no sources"),
        (_sources_document(_valid_source(role="fallback")), "first source"),
        (
            _sources_document(
                _valid_source(),
                _valid_source("secondary", "primary"),
            ),
            "after the first",
        ),
        (
            _sources_document(
                _valid_source(),
                _valid_source("primary", "fallback"),
            ),
            "Duplicate source id",
        ),
        (
            _sources_document(
                _valid_source(repository="not-a-repo"),
            ),
            "owner/repo",
        ),
        (
            _sources_document(_valid_source(path="../secret.csv")),
            "invalid path",
        ),
        (
            _sources_document(_valid_source(fmt="unknown_format")),
            "unsupported format",
        ),
        (
            _sources_document({"id": "primary", "role": "primary"}),
            "missing fields",
        ),
        (
            _sources_document({**_valid_source(), "extra": "x"}),
            "unknown fields",
        ),
        ({"schema": fm.SOURCES_SCHEMA, "sources": "nope"}, "no sources"),
    ],
)
def test_sources_registry_rejects_invalid_documents(
    tmp_path: Path, document: object, message: str
) -> None:
    path = _write_sources(tmp_path / "sources.json", document)
    with pytest.raises(fm.CatalogMergeError, match=message):
        fm.load_sources(path)


def test_sources_registry_rejects_malformed_json_and_non_object_entries(
    tmp_path: Path,
) -> None:
    malformed = tmp_path / "broken.json"
    malformed.write_text("{not json", encoding="utf-8")
    with pytest.raises(fm.CatalogMergeError, match="Invalid JSON"):
        fm.load_sources(malformed)

    non_object = _write_sources(
        tmp_path / "list.json", {"schema": fm.SOURCES_SCHEMA, "sources": [1]}
    )
    with pytest.raises(fm.CatalogMergeError, match="must be a JSON object"):
        fm.load_sources(non_object)


# ------------------------------------------------------------------ probing
def test_probe_source_uses_github_commits_api_first() -> None:
    source = fm.load_sources(fm.DEFAULT_SOURCES)[0]
    transport = FakeTransport(
        lambda method, url, headers: (
            _api_ok("2026-10-30T14:02:30Z", "deadbeef")
            if "api.github.com" in url
            else fm.HttpResult(status=200)
        )
    )
    probe = fm.probe_source(source, transport=transport)
    assert probe.reachable is True
    assert probe.method == "github-api"
    assert probe.commit_sha == "deadbeef"
    assert probe.last_modified == datetime(2026, 10, 30, 14, 2, 30, tzinfo=UTC)
    assert [call[0] for call in transport.calls] == ["GET"]


def test_probe_source_falls_back_to_last_modified_header() -> None:
    source = fm.load_sources(fm.DEFAULT_SOURCES)[0]

    def handler(method: str, url: str, headers: Mapping[str, str] | None) -> fm.HttpResult:
        del headers
        if "api.github.com" in url:
            return fm.HttpResult(status=403)
        return fm.HttpResult(
            status=200,
            headers={
                "last-modified": "Sat, 20 Jun 2026 12:49:51 GMT",
                "Content-Length": "4321",
            },
        )

    transport = FakeTransport(handler)
    probe = fm.probe_source(source, transport=transport)
    assert probe.reachable is True
    assert probe.method == "last-modified"
    assert probe.last_modified == datetime(2026, 6, 20, 12, 49, 51, tzinfo=UTC)
    assert probe.size_bytes == 4321
    assert probe.error is not None and "HTTP 403" in probe.error
    assert [call[0] for call in transport.calls] == ["GET", "HEAD"]


def test_probe_source_degrades_to_unreachable_after_api_and_head_failures() -> None:
    source = fm.load_sources(fm.DEFAULT_SOURCES)[0]

    def handler(method: str, url: str, headers: Mapping[str, str] | None) -> fm.HttpResult:
        del headers
        if "api.github.com" in url:
            return fm.HttpResult(status=200, body=b"{bad json")
        return fm.HttpResult(status=404)

    probe = fm.probe_source(source, transport=FakeTransport(handler))
    assert probe.reachable is False
    assert "invalid JSON" in (probe.error or "")
    assert "HEAD HTTP 404" in (probe.error or "")


def test_probe_source_handles_network_exceptions() -> None:
    source = fm.load_sources(fm.DEFAULT_SOURCES)[0]

    def handler(method: str, url: str, headers: Mapping[str, str] | None) -> fm.HttpResult:
        del method, url, headers
        raise fm.TransportError("offline")

    probe = fm.probe_source(source, transport=FakeTransport(handler))
    assert probe.reachable is False
    assert "offline" in (probe.error or "")


# ------------------------------------------------------------ source selection
def _probe(
    source_id: str,
    *,
    reachable: bool = True,
    date: datetime | None = None,
) -> fm.SourceProbe:
    return fm.SourceProbe(
        source_id=source_id,
        reachable=reachable,
        last_modified=date,
        method="github-api" if reachable else "none",
    )


def test_select_source_prefers_fresh_primary() -> None:
    sources = fm.load_sources(fm.DEFAULT_SOURCES)
    probes = (
        _probe("primary", date=datetime(2026, 10, 30, tzinfo=UTC)),
        _probe("fallback", date=datetime(2026, 6, 20, tzinfo=UTC)),
    )
    order = fm.select_source_order(sources, probes)
    assert [source.id for source in order] == ["primary", "fallback"]


def test_select_source_prefers_newer_fallback() -> None:
    sources = fm.load_sources(fm.DEFAULT_SOURCES)
    probes = (
        _probe("primary", date=datetime(2026, 6, 20, tzinfo=UTC)),
        _probe("fallback", date=datetime(2026, 10, 30, tzinfo=UTC)),
    )
    order = fm.select_source_order(sources, probes)
    assert [source.id for source in order] == ["fallback", "primary"]


def test_select_source_uses_fallback_when_primary_unreachable() -> None:
    sources = fm.load_sources(fm.DEFAULT_SOURCES)
    probes = (
        _probe("primary", reachable=False),
        _probe("fallback", date=datetime(2026, 6, 20, tzinfo=UTC)),
    )
    order = fm.select_source_order(sources, probes)
    assert [source.id for source in order] == ["fallback", "primary"]


def test_select_source_keeps_primary_first_on_equal_dates_or_unreachable_fallback() -> None:
    sources = fm.load_sources(fm.DEFAULT_SOURCES)
    same = datetime(2026, 10, 30, tzinfo=UTC)
    assert [
        source.id
        for source in fm.select_source_order(
            sources, (_probe("primary", date=same), _probe("fallback", date=same))
        )
    ] == ["primary", "fallback"]
    assert [
        source.id
        for source in fm.select_source_order(
            sources,
            (
                _probe("primary", date=same),
                _probe("fallback", reachable=False),
            ),
        )
    ] == ["primary", "fallback"]


# ---------------------------------------------------------------- base loading
def test_latest_base_package_uses_highest_sequence_and_verifies_checksum(
    tmp_path: Path,
) -> None:
    package_path, manifest_path, _package = _write_base(tmp_path)
    assert fm.latest_base_package_path(manifest_path) == package_path

    document = json.loads(manifest_path.read_text(encoding="utf-8"))
    document["packages"][0]["sha256"] = "0" * 64
    manifest_path.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(fm.CatalogMergeError, match="checksum"):
        fm.latest_base_package_path(manifest_path)


def test_latest_base_package_rejects_missing_manifest_and_package(tmp_path: Path) -> None:
    with pytest.raises(fm.CatalogMergeError, match="missing"):
        fm.latest_base_package_path(tmp_path / "absent.json")

    _package_path, manifest_path, _package = _write_base(tmp_path)
    (_package_path).unlink()
    with pytest.raises(fm.CatalogMergeError, match="is missing"):
        fm.latest_base_package_path(manifest_path)


def test_load_verified_base_accepts_valid_package_and_rejects_wrong_key(
    tmp_path: Path,
) -> None:
    package_path, _manifest_path, package = _write_base(tmp_path)
    loaded = fm.load_verified_base(package_path, keyring=catalog_keyring())
    assert [drug.global_code for drug in loaded.drugs] == [
        drug.global_code for drug in package.drugs
    ]

    wrong_keyring = CatalogKeyring.from_mapping({"catalog-2026": bytes([9]) * 32})
    with pytest.raises(fm.CatalogMergeError, match="verification failed"):
        fm.load_verified_base(package_path, keyring=wrong_keyring)

    untrusted = CatalogKeyring.from_mapping({"other-key": CATALOG_PUBLIC_KEY})
    with pytest.raises(fm.CatalogMergeError, match="No trusted public key"):
        fm.load_verified_base(package_path, keyring=untrusted)

    tampered_path = tmp_path / "tampered.pdcat"
    envelope = json.loads(package_path.read_text(encoding="utf-8"))
    signature = envelope["signature"]
    envelope["signature"] = ("0" if signature[0] != "0" else "1") + signature[1:]
    tampered_path.write_text(json.dumps(envelope), encoding="utf-8")
    with pytest.raises(fm.CatalogMergeError):
        fm.load_verified_base(tampered_path, keyring=catalog_keyring())


# ----------------------------------------------------------- primary conversion
def test_primary_candidate_preserves_base_barcodes_and_keeps_new_barcodes() -> None:
    base = _base_package()
    rows = [
        _primary_row(1, "Paracetamol 500", price="30.0", barcode="", barcode_valid="0"),
        _primary_row(
            2,
            "Primary Extra",
            price="12.5",
            barcode=catalog_barcode(60),
            barcode_valid="1",
        ),
    ]
    candidate = fm.build_primary_candidate(rows, base)
    assert candidate.mode == "primary"
    assert len(candidate.rows) == 2
    first = candidate.rows[0]
    assert first["global_code"] == "EG-00001"
    assert first["barcode"] == f"{catalog_barcode(1)};{catalog_barcode(2)}"
    assert first["retail_price"] == "30.0"
    second = candidate.rows[1]
    assert second["global_code"] == "EG-00002"
    assert second["barcode"] == catalog_barcode(60)
    assert candidate.stats["preserved_base_barcodes"] == 2


def test_primary_candidate_rejects_empty_source() -> None:
    with pytest.raises(fm.SourceError, match="no usable"):
        fm.build_primary_candidate([], _base_package())


# ----------------------------------------------------------------- smart merge
def test_smart_merge_updates_prices_adds_new_drugs_and_preserves_base_barcodes(
    tmp_path: Path,
) -> None:
    base = _base_package()
    fallback = [
        _fallback_row("Paracetamol 500", "Alpha Pharma", "27.5"),
        _fallback_row("Amoxicillin 500", "New Maker", "45.00"),
        _fallback_row("Unique Fallback Drug", "Fallback Labs", "12.00"),
        _fallback_row("Unique Fallback Drug", "fallback labs", "13.00"),
        _fallback_row("Duplicate Name", "Unknown Maker", "5.00"),
        _fallback_row("Bad Price", "Any Maker", "abc"),
        _fallback_row("No Maker Drug", "", "7.5"),
    ]

    merged, stats = fm.smart_merge_fallback(fallback, base)
    assert stats["fallback_rows"] == 7
    assert stats["usable_rows"] == 6
    assert stats["matched_rows"] == 2
    assert stats["matched_by_name_company"] == 1
    assert stats["matched_by_unique_name"] == 1
    assert stats["matched_drugs"] == 2
    assert stats["price_changed_drugs"] == 2
    assert stats["new_drugs_added"] == 2
    assert stats["duplicate_new_rows_skipped"] == 1
    assert stats["ambiguous_rows_skipped"] == 1
    assert stats["invalid_rows_skipped"] == 1
    assert stats["base_barcodes_preserved"] == 7
    # 6 base rows (one drug has two units) + 2 new base rows.
    assert len(merged) == 8

    by_code: dict[str, list[dict[str, str]]] = {}
    for row in merged:
        by_code.setdefault(row["global_code"], []).append(row)

    paracetamol_rows = by_code["EG-00001"]
    assert len(paracetamol_rows) == 2
    base_row = next(row for row in paracetamol_rows if row["is_base"] == "true")
    assert base_row["retail_price"] == "27.5"
    assert base_row["name_en"] == "Paracetamol 500"
    assert base_row["manufacturer"] == "Alpha Pharma"
    assert base_row["barcode"] == f"{catalog_barcode(1)};{catalog_barcode(2)}"
    extra_row = next(row for row in paracetamol_rows if row["is_base"] == "false")
    assert extra_row["unit_name_ar"] == "كرتونة"
    assert extra_row["retail_price"] == "250.0000"
    assert extra_row["barcode"] == catalog_barcode(7)

    amoxicillin = by_code["EG-00002"][0]
    assert amoxicillin["retail_price"] == "45.00"
    assert amoxicillin["manufacturer"] == "Beta Labs"
    assert amoxicillin["barcode"] == catalog_barcode(3)

    new_codes = stats["new_global_codes"]
    assert isinstance(new_codes, list)
    assert len(new_codes) == 2
    for code in new_codes:
        assert isinstance(code, str)
        assert code.startswith("FB-")
        assert len(code) == 15
        assert code[3:] == code[3:].upper()
        int(code[3:], 16)

    new_rows = {
        row["name_en"]: row
        for row in merged
        if row["global_code"].startswith("FB-")
    }
    assert new_rows["Unique Fallback Drug"]["manufacturer"] == "Fallback Labs"
    assert new_rows["Unique Fallback Drug"]["retail_price"] == "12.00"
    assert new_rows["Unique Fallback Drug"]["barcode"] == ""
    assert new_rows["No Maker Drug"]["manufacturer"] == "شركة غير محددة"

    # Deterministic codes and identical output on repeat runs.
    merged_again, stats_again = fm.smart_merge_fallback(fallback, base)
    assert stats_again["new_global_codes"] == new_codes
    assert merged_again == merged

    output = tmp_path / "merged.csv"
    temp_csv = fm._write_temp_builder_csv(output, merged)
    assert temp_csv.suffix == ".csv"
    parsed = fm.validate_builder_csv(temp_csv, source_label="fallback")
    assert len(parsed.drugs) == 7
    manufacturer_names = {manufacturer.name for manufacturer in parsed.manufacturers}
    assert {'Alpha Pharma', 'Beta Labs', 'Quote "Co"'} <= manufacturer_names
    assert len(parsed.manufacturers) == 5
    temp_csv.replace(output)
    assert output.is_file()


def test_smart_merge_rejects_source_with_no_usable_rows() -> None:
    fallback = [_fallback_row("", "Maker", "10"), _fallback_row("Drug", "Maker", "bad")]
    with pytest.raises(fm.SourceError, match="no usable"):
        fm.smart_merge_fallback(fallback, _base_package())


# ---------------------------------------------------------------- Quality Gate
@pytest.mark.parametrize(
    ("candidate", "base", "dropped"),
    [(95, 100, 5), (190, 200, 10), (100, 100, 0), (105, 100, 0), (1, 0, 0)],
)
def test_quality_gate_allows_five_percent_or_growth(
    candidate: int, base: int, dropped: int
) -> None:
    result = fm.enforce_quality_gate(candidate, base)
    assert result.passed is True
    assert result.base_drug_count == base
    assert result.candidate_drug_count == candidate
    assert result.dropped_drug_count == dropped


@pytest.mark.parametrize(("candidate", "base"), [(94, 100), (189, 200), (95, 1000)])
def test_quality_gate_rejects_more_than_five_percent_drop(
    candidate: int, base: int
) -> None:
    with pytest.raises(fm.QualityGateError, match="Quality Gate") as excinfo:
        fm.enforce_quality_gate(candidate, base)
    assert "5%" in str(excinfo.value)


@pytest.mark.parametrize("candidate", [0, -1])
def test_quality_gate_rejects_empty_candidate(candidate: int) -> None:
    with pytest.raises(fm.QualityGateError, match="empty"):
        fm.enforce_quality_gate(candidate, 100)


def test_quality_gate_validate_builder_csv_rejects_empty_and_corrupt(tmp_path: Path) -> None:
    empty = tmp_path / "empty.csv"
    empty.write_bytes(b"")
    with pytest.raises(fm.QualityGateError, match="empty"):
        fm.validate_builder_csv(empty)

    corrupt = tmp_path / "corrupt.csv"
    corrupt.write_text("global_code,unknown\nX-1,Y\n", encoding="utf-8")
    with pytest.raises(fm.QualityGateError, match="corrupt"):
        fm.validate_builder_csv(corrupt)


# ----------------------------------------------------------- payload parsing
def test_read_csv_payload_rejects_empty_corrupt_and_bad_schema() -> None:
    required = fm.PRIMARY_REQUIRED_COLUMNS
    with pytest.raises(fm.SourceError, match="empty"):
        fm.read_csv_payload(b"  \r\n", source_label="primary", required_columns=required)
    with pytest.raises(fm.SourceError, match="NUL"):
        fm.read_csv_payload(
            b"id,name,arabic,company,price,barcode,barcode_valid\n\x00",
            source_label="primary",
            required_columns=required,
        )
    with pytest.raises(fm.SourceError, match="not valid UTF-8"):
        fm.read_csv_payload(b"\xff\xfe", source_label="primary", required_columns=required)
    with pytest.raises(fm.SourceError, match="missing columns"):
        fm.read_csv_payload(
            b"id,name\n1,Drug\n", source_label="primary", required_columns=required
        )
    with pytest.raises(fm.SourceError, match="duplicate CSV header"):
        fm.read_csv_payload(
            b"id,id,name,arabic,company,price,barcode,barcode_valid\n",
            source_label="primary",
            required_columns=required,
        )
    with pytest.raises(fm.SourceError, match="no data rows"):
        fm.read_csv_payload(
            b"id,name,arabic,company,price,barcode,barcode_valid\n",
            source_label="primary",
            required_columns=required,
        )
    extra = (
        b"id,name,arabic,company,price,barcode,barcode_valid\n"
        b"1,Drug,Arabic,Co,10,,0,EXTRA\n"
    )
    with pytest.raises(fm.SourceError, match="extra columns"):
        fm.read_csv_payload(extra, source_label="primary", required_columns=required)


def test_download_source_rejects_http_error_and_empty_body() -> None:
    source = fm.load_sources(fm.DEFAULT_SOURCES)[0]
    missing = FakeTransport(lambda method, url, headers: fm.HttpResult(status=404))
    with pytest.raises(fm.SourceError, match="HTTP 404"):
        fm.download_source(source, transport=missing)

    blank = FakeTransport(lambda method, url, headers: fm.HttpResult(status=200, body=b" "))
    with pytest.raises(fm.SourceError, match="empty"):
        fm.download_source(source, transport=blank)


# ------------------------------------------------------------ orchestration
def _valid_primary_rows() -> list[dict[str, str]]:
    return [
        _primary_row(1, "Paracetamol 500", price="30"),
        _primary_row(2, "Primary Drug 2", price="11"),
        _primary_row(3, "Primary Drug 3", price="12"),
        _primary_row(4, "Primary Drug 4", price="13"),
        _primary_row(5, "Primary Drug 5", price="14"),
        _primary_row(
            6,
            "Primary Extra",
            price="15.5",
            barcode=catalog_barcode(60),
            barcode_valid="1",
        ),
    ]


def test_run_fetch_and_merge_uses_primary_and_writes_validated_output(
    tmp_path: Path,
) -> None:
    _base_path, manifest_path, _package = _write_base(tmp_path)
    output_path = tmp_path / "out" / "catalog.csv"
    transport = _make_transport(primary_csv=_primary_csv(_valid_primary_rows()))

    report = fm.run_fetch_and_merge(
        output_path=output_path,
        manifest_path=manifest_path,
        keyring=catalog_keyring(),
        transport=transport,
    )
    assert report.selected_source_id == "primary"
    assert report.selected_role == "primary"
    assert report.selection_reason == "primary"
    assert report.mode == "primary"
    assert report.base_drug_count == 5
    assert report.output_drug_count == 6
    assert report.gate.passed is True
    assert output_path.is_file()

    parsed = fm.validate_builder_csv(output_path, source_label="primary")
    assert len(parsed.drugs) == 6
    paracetamol = next(drug for drug in parsed.drugs if drug.global_code == "EG-00001")
    assert paracetamol.units[0].barcodes == (catalog_barcode(1), catalog_barcode(2))
    # Primary source does not fetch fallback raw data.
    assert not any(
        method == "GET"
        and "raw.githubusercontent.com" in url
        and "egyptian-drug-database" in url
        for method, url in transport.calls
    )


def test_run_fetch_and_merge_switches_to_newer_fallback_and_smart_merges(
    tmp_path: Path,
) -> None:
    _base_path, manifest_path, _package = _write_base(tmp_path)
    output_path = tmp_path / "out" / "catalog.csv"
    fallback_rows = [
        _fallback_row("Paracetamol 500", "Alpha Pharma", "31"),
        _fallback_row("Fallback Only Drug", "Fallback Labs", "18.5"),
    ]
    transport = _make_transport(
        primary_csv=_primary_csv(_valid_primary_rows()),
        fallback_csv=_fallback_csv(fallback_rows),
        primary_date="2026-06-20T12:49:51Z",
        fallback_date="2026-10-30T14:02:30Z",
    )

    report = fm.run_fetch_and_merge(
        output_path=output_path,
        manifest_path=manifest_path,
        keyring=catalog_keyring(),
        transport=transport,
    )
    assert report.selected_source_id == "fallback"
    assert report.selected_role == "fallback"
    assert report.selection_reason == "fallback_newer"
    assert report.mode == "fallback_smart_merge"
    assert report.output_drug_count == 6
    assert report.stats["price_changed_drugs"] == 1
    assert report.stats["new_drugs_added"] == 1
    assert report.stats["base_barcodes_preserved"] == 7
    assert not any(
        method == "GET"
        and "raw.githubusercontent.com" in url
        and "mahmoudfalous/eg-drugs" in url
        for method, url in transport.calls
    )

    parsed = fm.validate_builder_csv(output_path, source_label="fallback")
    assert len(parsed.drugs) == 6
    by_code = {drug.global_code: drug for drug in parsed.drugs}
    paracetamol = by_code["EG-00001"]
    base_units = [
        unit for unit in paracetamol.units if unit.name_ar == paracetamol.base_unit_name
    ]
    assert len(base_units) == 1
    assert str(base_units[0].retail_price) == "31.0000"
    assert base_units[0].barcodes == (catalog_barcode(1), catalog_barcode(2))
    box_unit = next(unit for unit in paracetamol.units if unit.name_ar == "كرتونة")
    assert str(box_unit.retail_price) == "250.0000"
    assert box_unit.barcodes == (catalog_barcode(7),)
    new_drugs = [drug for drug in parsed.drugs if drug.global_code.startswith("FB-")]
    assert len(new_drugs) == 1
    assert new_drugs[0].name_en == "Fallback Only Drug"


def test_run_fetch_and_merge_falls_back_after_primary_download_failure(
    tmp_path: Path,
) -> None:
    _base_path, manifest_path, _package = _write_base(tmp_path)
    output_path = tmp_path / "out" / "catalog.csv"
    fallback_rows = [_fallback_row("Paracetamol 500", "Alpha Pharma", "31")]
    transport = _make_transport(
        primary_csv=b"not used",
        fallback_csv=_fallback_csv(fallback_rows),
    )
    # Break only the primary GET while keeping its probe reachable.
    original_handler = transport._handler

    def failing_primary(
        method: str, url: str, headers: Mapping[str, str] | None
    ) -> fm.HttpResult:
        if method == "GET" and "mahmoudfalous/eg-drugs" in url:
            return fm.HttpResult(status=500)
        return original_handler(method, url, headers)

    transport._handler = failing_primary
    report = fm.run_fetch_and_merge(
        output_path=output_path,
        manifest_path=manifest_path,
        keyring=catalog_keyring(),
        transport=transport,
    )
    assert report.selected_source_id == "fallback"
    assert report.selection_reason == "fallback_after_failure(primary)"
    assert report.failed_attempts
    assert report.failed_attempts[0][0] == "primary"
    assert report.output_drug_count == 5


def test_run_fetch_and_merge_falls_back_when_primary_unreachable(
    tmp_path: Path,
) -> None:
    _base_path, manifest_path, _package = _write_base(tmp_path)
    output_path = tmp_path / "out" / "catalog.csv"
    fallback_rows = [_fallback_row("Paracetamol 500", "Alpha Pharma", "31")]
    transport = _make_transport(
        primary_csv=_primary_csv(_valid_primary_rows()),
        fallback_csv=_fallback_csv(fallback_rows),
        primary_unreachable=True,
    )
    report = fm.run_fetch_and_merge(
        output_path=output_path,
        manifest_path=manifest_path,
        keyring=catalog_keyring(),
        transport=transport,
    )
    assert report.selected_source_id == "fallback"
    assert report.selection_reason == "primary_unreachable"
    assert report.output_drug_count == 5


def test_run_fetch_and_merge_rejects_all_gate_failures_without_writing(
    tmp_path: Path,
) -> None:
    _base_path, manifest_path, _package = _write_base(tmp_path)
    sources_path = _write_sources(
        tmp_path / "sources.json",
        _sources_document(_valid_source()),
    )
    output_path = tmp_path / "out" / "catalog.csv"
    small_primary = _primary_csv([_primary_row(1, "Only One Drug", price="10")])
    transport = _make_transport(primary_csv=small_primary)

    with pytest.raises(fm.QualityGateError, match="All sources rejected by Quality Gate"):
        fm.run_fetch_and_merge(
            sources_path=sources_path,
            output_path=output_path,
            manifest_path=manifest_path,
            keyring=catalog_keyring(),
            transport=transport,
        )
    assert not output_path.exists()
    assert not list(output_path.parent.glob("*"))


def test_cli_returns_nonzero_when_quality_gate_rejects(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _base_path, manifest_path, _package = _write_base(tmp_path)
    sources_path = _write_sources(
        tmp_path / "sources.json",
        _sources_document(_valid_source()),
    )
    output_path = tmp_path / "out" / "catalog.csv"
    small_primary = _primary_csv([_primary_row(1, "Only One Drug", price="10")])
    transport = _make_transport(primary_csv=small_primary)
    monkeypatch.setattr(fm, "UrllibTransport", lambda: transport)

    code = fm.main(
        [
            "--sources",
            str(sources_path),
            "--manifest",
            str(manifest_path),
            "--output",
            str(output_path),
            "--base-public-key",
            CATALOG_PUBLIC_KEY.hex(),
        ]
    )
    captured = capsys.readouterr()
    assert code == 1
    assert "ERROR:" in captured.err
    assert "Quality Gate" in captured.err
    assert not output_path.exists()


def test_cli_returns_zero_and_prints_report_for_primary_success(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _base_path, manifest_path, _package = _write_base(tmp_path)
    output_path = tmp_path / "out" / "catalog.csv"
    transport = _make_transport(primary_csv=_primary_csv(_valid_primary_rows()))
    monkeypatch.setattr(fm, "UrllibTransport", lambda: transport)

    code = fm.main(
        [
            "--sources",
            str(fm.DEFAULT_SOURCES),
            "--manifest",
            str(manifest_path),
            "--output",
            str(output_path),
            "--base-public-key",
            CATALOG_PUBLIC_KEY.hex(),
        ]
    )
    captured = capsys.readouterr()
    assert code == 0
    assert "Selected source:       primary (primary)" in captured.out
    assert "Quality Gate:          passed" in captured.out
    assert output_path.is_file()


def test_written_builder_csv_headers_match_required_columns(tmp_path: Path) -> None:
    output = tmp_path / "out.csv"
    temp_csv = fm._write_temp_builder_csv(output, [])
    with temp_csv.open("r", encoding="utf-8-sig", newline="") as handle:
        header = next(csv.reader(handle))
    assert header == list(REQUIRED_COLUMNS)
    temp_csv.unlink()
