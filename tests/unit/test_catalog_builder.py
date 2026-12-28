"""Unit tests for the owner catalogue builder (keygen, spreadsheet, build, manifest)."""

from __future__ import annotations

import csv
import hashlib
from pathlib import Path

import pytest
from catalog_builder.builder import build_catalog
from catalog_builder.catalog_data import parse_catalog_rows
from catalog_builder.cli import main as cli_main
from catalog_builder.errors import CatalogBuilderError
from catalog_builder.keygen import (
    LICENSE_SEED_FILE,
    format_public_key_lines,
    generate_catalog_key,
    load_catalog_seed,
)
from catalog_builder.spreadsheet import REQUIRED_COLUMNS, read_spreadsheet
from openpyxl import Workbook
from tests.support import CATALOG_KEY_ID, CATALOG_SEED, catalog_barcode, catalog_keyring

from pharmadesk.application.catalog_keys import (
    CatalogKeyring,
    parse_catalog_public_keys,
)
from pharmadesk.application.catalog_online import parse_manifest
from pharmadesk.application.catalog_package import verify_package_bytes
from pharmadesk.application.license_key import PUBLIC_KEY_HEX
from pharmadesk.domain import ed25519
from pharmadesk.domain.catalog_package import (
    CATALOG_PACKAGE_SCHEMA_VERSION,
    PACKAGE_FORMAT,
    CatalogPackage,
    canonical_json_bytes,
    load_envelope,
    package_to_payload,
)
from pharmadesk.domain.money import Money

ROOT = Path(__file__).resolve().parents[2]
TEMPLATE_CSV = ROOT / "owner-tools" / "catalog_template.csv"


def _row(global_code: str, *, barcode: str, **overrides: str) -> dict[str, str]:
    row = {
        "global_code": global_code,
        "name_ar": f"دواء {global_code}",
        "name_en": f"Drug {global_code}",
        "trade_status": "active",
        "manufacturer": "شركة الاختبار للأدوية",
        "form": "أقراص",
        "strength": "500 mg",
        "ingredients": "باراسيتامول 500 mg",
        "unit_code": "BOX",
        "unit_name_ar": "علبة",
        "factor_to_base": "1",
        "is_base": "true",
        "retail_price": "25.00",
        "barcode": barcode,
    }
    row.update(overrides)
    return row


def _write_csv(path: Path, rows: list[dict[str, str]], *, header: list[str] | None = None) -> Path:
    columns = header or list(REQUIRED_COLUMNS)
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle, lineterminator="\r\n")
        writer.writerow(columns)
        for row in rows:
            writer.writerow([row.get(column, "") for column in columns])
    return path


def _parse_csv(tmp_path: Path, rows: list[dict[str, str]]):
    path = _write_csv(tmp_path / "catalog.csv", rows)
    return parse_catalog_rows(read_spreadsheet(path))


def _snapshot_rows() -> list[dict[str, str]]:
    return [
        _row(
            "D-001",
            barcode=catalog_barcode(101),
            name_ar="دواء ألف",
            manufacturer="شركة ألف",
            retail_price="10.00",
        ),
        _row(
            "D-002",
            barcode=catalog_barcode(102),
            name_ar="دواء باء",
            manufacturer="شركة باء",
            retail_price="20.00",
        ),
        _row(
            "D-003",
            barcode=catalog_barcode(103),
            name_ar="دواء جيم",
            manufacturer="شركة جيم",
            retail_price="30.00",
        ),
    ]


# ----------------------------------------------------------------------- keygen
def test_keygen_generates_separate_key_and_ready_snippet(tmp_path: Path) -> None:
    key_path = tmp_path / "private" / "catalog_ed25519_private.key"
    generated = generate_catalog_key(key_id="catalog-2026", output_path=key_path)
    assert generated.key_id == "catalog-2026"
    assert len(generated.seed) == 32
    assert generated.public_key_hex == ed25519.public_key_from_seed(generated.seed).hex()
    assert generated.public_key_hex != PUBLIC_KEY_HEX
    saved = key_path.read_text(encoding="utf-8").strip()
    assert saved == generated.seed.hex()
    assert len(saved) == 64

    snippet = format_public_key_lines(generated.key_id, generated.public_key_hex)
    assert f"CATALOG_PUBLIC_KEYS=catalog-2026={generated.public_key_hex}" in snippet
    assert f'CATALOG_PUBLIC_KEYS = {{"catalog-2026": "{generated.public_key_hex}"}}' in snippet

    parsed = parse_catalog_public_keys(f"catalog-2026={generated.public_key_hex}")
    assert parsed == {"catalog-2026": bytes.fromhex(generated.public_key_hex)}
    keyring = CatalogKeyring.from_raw(f"catalog-2026={generated.public_key_hex}")
    assert keyring.public_key("catalog-2026") == bytes.fromhex(generated.public_key_hex)
    assert load_catalog_seed(key_path) == generated.seed


def test_keygen_refuses_to_overwrite_without_force(tmp_path: Path) -> None:
    key_path = tmp_path / "catalog.key"
    first = generate_catalog_key(key_id="catalog-2026", output_path=key_path)
    with pytest.raises(CatalogBuilderError, match="موجود بالفعل"):
        generate_catalog_key(key_id="catalog-2026", output_path=key_path)
    assert load_catalog_seed(key_path) == first.seed
    second = generate_catalog_key(key_id="catalog-2026", output_path=key_path, force=True)
    assert load_catalog_seed(key_path) == second.seed
    assert second.seed != first.seed


def test_keygen_never_overwrites_licence_private_key() -> None:
    with pytest.raises(CatalogBuilderError, match="مفتاح الترخيص"):
        generate_catalog_key(
            key_id="catalog-2026", output_path=LICENSE_SEED_FILE, force=True
        )


def test_keygen_cli_prints_public_key_snippet(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    key_path = tmp_path / "cli-catalog.key"
    result = cli_main(["keygen", "--key-id", "catalog-cli", "--output", str(key_path)])
    assert result == 0
    output = capsys.readouterr().out
    seed = load_catalog_seed(key_path)
    public_hex = ed25519.public_key_from_seed(seed).hex()
    assert f"CATALOG_PUBLIC_KEYS=catalog-cli={public_hex}" in output
    assert '"catalog-cli"' in output


def test_load_catalog_seed_rejects_malformed_files(tmp_path: Path) -> None:
    bad = tmp_path / "bad.key"
    bad.write_text("not-hex", encoding="utf-8")
    with pytest.raises(CatalogBuilderError, match="64"):
        load_catalog_seed(bad)
    bad.write_text("zz" * 32, encoding="utf-8")
    with pytest.raises(CatalogBuilderError, match="hex"):
        load_catalog_seed(bad)
    with pytest.raises(CatalogBuilderError, match="تعذر قراءة"):
        load_catalog_seed(tmp_path / "missing.key")


# ------------------------------------------------------------------ spreadsheets
def test_template_csv_is_valid_and_groups_multiple_units() -> None:
    rows = read_spreadsheet(TEMPLATE_CSV)
    assert len(rows) == 3
    parsed = parse_catalog_rows(rows)
    assert [drug.global_code for drug in parsed.drugs] == ["PC-0001", "PC-0002"]
    first = parsed.drugs[0]
    assert first.base_unit_name == "علبة"
    assert [unit.name_ar for unit in first.units] == ["علبة", "شريط"]
    assert first.units[0].factor_to_base.to_storage() == 1000
    assert first.units[1].factor_to_base.to_storage() == 10000
    assert first.units[0].is_default_sale is True
    assert first.units[0].is_default_purchase is True
    assert first.units[1].is_default_sale is False
    assert str(first.units[1].retail_price) == "5.0000"
    assert len(parsed.manufacturers) == 2
    for manufacturer in parsed.manufacturers:
        assert manufacturer.code.startswith("MFR-")
        assert len(manufacturer.code) == 16


def test_csv_exact_decimals_ingredients_and_inherited_multidrug_rows(tmp_path: Path) -> None:
    rows = [
        _row(
            "X-1",
            barcode=f"{catalog_barcode(1)}; {catalog_barcode(2)}",
            manufacturer="شركة دقيقة",
            ingredients="باراسيتامول 500 mg | كافيين 65 mg",
            retail_price="0.1",
            factor_to_base="1",
        ),
        _row(
            "X-1",
            barcode=catalog_barcode(3),
            manufacturer="",
            ingredients="",
            name_ar="",
            trade_status="",
            unit_code="STRIP",
            unit_name_ar="شريط",
            factor_to_base="10.125",
            is_base="false",
            retail_price="12.3456",
        ),
    ]
    parsed = _parse_csv(tmp_path, rows)
    assert len(parsed.drugs) == 1
    drug = parsed.drugs[0]
    assert drug.name_ar == "دواء X-1"
    assert drug.manufacturer_code.startswith("MFR-")
    assert [ingredient.name for ingredient in drug.ingredients] == [
        "باراسيتامول",
        "كافيين",
    ]
    assert [unit.name_ar for unit in drug.units] == ["علبة", "شريط"]
    box, strip = drug.units
    assert str(box.retail_price) == "0.1000"
    assert box.retail_price == Money("0.1")
    assert str(strip.retail_price) == "12.3456"
    assert str(strip.factor_to_base) == "10.125"
    assert box.barcodes == (catalog_barcode(1), catalog_barcode(2))
    assert strip.barcodes == (catalog_barcode(3),)

    package = CatalogPackage(
        package_id="pkg-test",
        sequence=1,
        created_at="2026-12-28T12:00:00Z",
        manufacturers=parsed.manufacturers,
        drugs=parsed.drugs,
    )
    payload = package_to_payload(package)
    units_payload = payload["drugs"][0]["units"]
    assert units_payload[0]["retail_price"] == "0.1000"
    assert units_payload[1]["factor_to_base"] == "10.125"


def test_csv_reader_round_trips_quoted_manufacturer_with_embedded_quotes(
    tmp_path: Path,
) -> None:
    manufacturer = 'green nutrition "agza pharma"""'
    rows = [_row("Q-1", barcode=catalog_barcode(9), manufacturer=manufacturer)]
    path = _write_csv(tmp_path / "quoted.csv", rows)
    raw_rows = read_spreadsheet(path)
    assert len(raw_rows) == 1
    assert raw_rows[0].values["manufacturer"] == manufacturer
    parsed = parse_catalog_rows(raw_rows)
    assert len(parsed.manufacturers) == 1
    assert parsed.manufacturers[0].name == manufacturer


def test_xlsx_reader_preserves_exact_numeric_text_without_float(tmp_path: Path) -> None:
    workbook = Workbook()
    sheet = workbook.active
    assert sheet is not None
    sheet.title = "Catalog"
    sheet.append(list(REQUIRED_COLUMNS))
    sheet.append(
        [
            "XL-1",
            "دواء إكسل",
            "Excel Drug",
            "active",
            "شركة إكسل",
            "أقراص",
            "500 mg",
            "باراسيتامول 500 mg",
            "BOX",
            "علبة",
            1,
            "true",
            0.1,
            catalog_barcode(50),
        ]
    )
    second = workbook.create_sheet("Other")
    second.append(["ignored"])
    path = tmp_path / "catalog.xlsx"
    workbook.save(path)

    rows = read_spreadsheet(path)
    assert len(rows) == 1
    assert rows[0].values["retail_price"] == "0.1"
    assert rows[0].values["factor_to_base"] == "1"
    assert rows[0].values["barcode"] == catalog_barcode(50)
    parsed = parse_catalog_rows(rows)
    assert str(parsed.drugs[0].units[0].retail_price) == "0.1000"
    assert str(parsed.drugs[0].units[0].factor_to_base) == "1.000"
    assert parsed.drugs[0].name_ar == "دواء إكسل"

    # The "Other" sheet has no catalogue headers and must be rejected clearly.
    with pytest.raises(CatalogBuilderError, match="أعمدة مطلوبة مفقودة"):
        read_spreadsheet(path, sheet="Other")
    with pytest.raises(CatalogBuilderError, match="غير موجودة"):
        read_spreadsheet(path, sheet="Missing")


def test_spreadsheet_rejects_bad_headers_and_empty_input(tmp_path: Path) -> None:
    good = _row("H-1", barcode=catalog_barcode(60))
    path = _write_csv(tmp_path / "extra.csv", [good], header=[*REQUIRED_COLUMNS, "notes"])
    with pytest.raises(CatalogBuilderError, match="أعمدة غير معروفة"):
        read_spreadsheet(path)

    path = _write_csv(
        tmp_path / "missing.csv", [good], header=[c for c in REQUIRED_COLUMNS if c != "name_ar"]
    )
    with pytest.raises(CatalogBuilderError, match="name_ar"):
        read_spreadsheet(path)

    path = _write_csv(
        tmp_path / "dup-header.csv", [good], header=[*REQUIRED_COLUMNS, "global_code"]
    )
    with pytest.raises(CatalogBuilderError, match="مكرر"):
        read_spreadsheet(path)

    empty = tmp_path / "empty.csv"
    empty.write_text("", encoding="utf-8")
    with pytest.raises(CatalogBuilderError, match="فارغ"):
        read_spreadsheet(empty)

    header_only = _write_csv(tmp_path / "header-only.csv", [])
    with pytest.raises(CatalogBuilderError, match="صفوف بيانات"):
        read_spreadsheet(header_only)


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"retail_price": "25,50"}, "النقطة"),
        ({"retail_price": "1.23456"}, "عشرية"),
        ({"retail_price": "-5"}, "عشرية غير صالحة"),
        ({"retail_price": "abc"}, "عشرية غير صالحة"),
        ({"factor_to_base": "1.2345"}, "عشرية"),
        ({"factor_to_base": "0"}, "أكبر من صفر"),
        ({"barcode": "6280000000018"}, "باركود غير صالح"),
        ({"trade_status": "unknown"}, "حالة تداول غير صالحة"),
        ({"trade_status": ""}, "حالة التداول"),
        ({"is_base": "maybe"}, "is_base"),
        ({"name_ar": ""}, "name_ar"),
        ({"unit_name_ar": ""}, "unit_name_ar"),
        ({"ingredients": "باراسيتامول"}, "المواد الفعالة غير صالحة"),
    ],
)
def test_invalid_row_values_are_rejected(
    tmp_path: Path, overrides: dict[str, str], message: str
) -> None:
    row = _row("E-1", barcode=catalog_barcode(70))
    row.update(overrides)
    with pytest.raises(CatalogBuilderError, match=message):
        _parse_csv(tmp_path, [row])


def test_available_trade_status_maps_to_active(tmp_path: Path) -> None:
    parsed = _parse_csv(
        tmp_path,
        [_row("AVAIL-1", barcode=catalog_barcode(75), trade_status="available")],
    )
    assert parsed.drugs[0].trade_status == "active"


def test_duplicate_and_multi_unit_rule_violations_are_rejected(tmp_path: Path) -> None:
    first = _row("DUP-1", barcode=catalog_barcode(80))
    second = _row("DUP-2", barcode=catalog_barcode(81))

    with pytest.raises(CatalogBuilderError, match=r"الباركود .* مكرر"):
        _parse_csv(tmp_path, [first, {**second, "barcode": first["barcode"]}])

    with pytest.raises(CatalogBuilderError, match="كود الوحدة"):
        _parse_csv(
            tmp_path,
            [first, {**first, "barcode": catalog_barcode(82)}],
        )

    with pytest.raises(CatalogBuilderError, match="اسم الوحدة"):
        _parse_csv(
            tmp_path,
            [
                first,
                {
                    **first,
                    "unit_code": "SECOND",
                    "barcode": catalog_barcode(83),
                },
            ],
        )

    with pytest.raises(CatalogBuilderError, match="تختلف عن الصف الأول"):
        _parse_csv(
            tmp_path,
            [
                first,
                {
                    **first,
                    "unit_code": "STRIP",
                    "unit_name_ar": "شريط",
                    "factor_to_base": "10",
                    "is_base": "false",
                    "barcode": catalog_barcode(84),
                    "name_ar": "اسم مختلف",
                },
            ],
        )

    with pytest.raises(CatalogBuilderError, match="أكثر من وحدة أساسية"):
        _parse_csv(
            tmp_path,
            [
                first,
                {
                    **first,
                    "unit_code": "SECOND",
                    "unit_name_ar": "عبوة",
                    "factor_to_base": "5",
                    "barcode": catalog_barcode(85),
                },
            ],
        )

    with pytest.raises(CatalogBuilderError, match="يجب تحديد وحدة أساسية"):
        _parse_csv(
            tmp_path,
            [_row("NOBASE", barcode=catalog_barcode(86), is_base="false")],
        )

    with pytest.raises(CatalogBuilderError, match="معامل التحويل لها 1"):
        _parse_csv(
            tmp_path,
            [_row("BADBASE", barcode=catalog_barcode(87), factor_to_base="2")],
        )


# ------------------------------------------------------------ build and manifest
def test_snapshot_build_signs_canonical_contract_and_writes_manifest(tmp_path: Path) -> None:
    source = _write_csv(tmp_path / "catalog.csv", _snapshot_rows())
    output = tmp_path / "dist" / "packages" / "catalog-0001.pdcat"
    manifest = tmp_path / "dist" / "manifest.json"
    result = build_catalog(
        source,
        kind="snapshot",
        key_id=CATALOG_KEY_ID,
        seed=CATALOG_SEED,
        output_path=output,
        manifest_path=manifest,
        created_at="2026-12-28T12:00:00Z",
    )
    assert result.written is True
    assert result.sequence == 1
    assert result.package_id == "catalog-0001"
    assert [drug.global_code for drug in result.package.drugs] == ["D-001", "D-002", "D-003"]
    data = output.read_bytes()
    assert result.package_bytes == data
    assert result.sha256 == hashlib.sha256(data).hexdigest()

    signed = verify_package_bytes(data, catalog_keyring())
    assert signed.key_id == CATALOG_KEY_ID
    assert signed.package.sequence == 1
    envelope = load_envelope(data)
    assert set(envelope) == {"format", "key_id", "payload", "signature"}
    assert envelope["format"] == PACKAGE_FORMAT
    signature = envelope["signature"]
    assert isinstance(signature, str)
    assert len(signature) == 128
    assert signature == signature.lower()
    assert envelope["payload"]["schema_version"] == CATALOG_PACKAGE_SCHEMA_VERSION
    assert data == canonical_json_bytes(envelope)

    parsed_manifest = parse_manifest(manifest.read_bytes())
    assert parsed_manifest.latest_sequence == 1
    assert len(parsed_manifest.packages) == 1
    entry = parsed_manifest.packages[0]
    assert entry.package_id == "catalog-0001"
    assert entry.sequence == 1
    assert entry.key_id == CATALOG_KEY_ID
    assert entry.sha256 == hashlib.sha256(data).hexdigest()
    assert entry.size_bytes == len(data)
    assert entry.url == "/v1/catalog/packages/catalog-0001.pdcat"
    assert result.manifest_latest_sequence == 1


def test_delta_build_contains_only_new_and_changed_drugs_and_updates_manifest(
    tmp_path: Path,
) -> None:
    base_rows = _snapshot_rows()
    snapshot_csv = _write_csv(tmp_path / "snapshot.csv", base_rows)
    snapshot_path = tmp_path / "dist" / "packages" / "catalog-0001.pdcat"
    manifest_path = tmp_path / "dist" / "manifest.json"
    base = build_catalog(
        snapshot_csv,
        kind="snapshot",
        key_id=CATALOG_KEY_ID,
        seed=CATALOG_SEED,
        output_path=snapshot_path,
        manifest_path=manifest_path,
        created_at="2026-12-28T12:00:00Z",
    )
    assert base.written

    changed_rows = [
        {**base_rows[0], "retail_price": "12.50"},
        {**base_rows[1], "trade_status": "suspended"},
        base_rows[2],
        _row(
            "D-004",
            barcode=catalog_barcode(104),
            name_ar="دواء دال",
            manufacturer="شركة دال",
            retail_price="40.00",
        ),
    ]
    delta_csv = _write_csv(tmp_path / "delta.csv", changed_rows)
    delta_path = tmp_path / "dist" / "packages" / "catalog-0002.pdcat"
    delta = build_catalog(
        delta_csv,
        kind="delta",
        base_path=snapshot_path,
        key_id=CATALOG_KEY_ID,
        seed=CATALOG_SEED,
        output_path=delta_path,
        manifest_path=manifest_path,
        created_at="2026-12-29T12:00:00Z",
    )
    assert delta.written is True
    assert delta.sequence == 2
    assert delta.updated_global_codes == ("D-001", "D-002")
    assert delta.added_global_codes == ("D-004",)
    assert delta.changed_global_codes == ("D-001", "D-002", "D-004")
    assert [drug.global_code for drug in delta.package.drugs] == [
        "D-001",
        "D-002",
        "D-004",
    ]
    assert sorted(m.name for m in delta.package.manufacturers) == [
        "شركة ألف",
        "شركة باء",
        "شركة دال",
    ]
    assert "شركة جيم" not in [m.name for m in delta.package.manufacturers]

    signed_delta = verify_package_bytes(delta_path.read_bytes(), catalog_keyring())
    assert signed_delta.package.sequence == 2
    assert signed_delta.package.package_id == "catalog-0002"
    d1 = signed_delta.package.drugs[0]
    assert str(d1.units[0].retail_price) == "12.5000"
    d2 = signed_delta.package.drugs[1]
    assert d2.trade_status == "suspended"

    parsed_manifest = parse_manifest(manifest_path.read_bytes())
    assert parsed_manifest.latest_sequence == 2
    assert [item.sequence for item in parsed_manifest.packages] == [1, 2]
    assert parsed_manifest.packages[1].sha256 == hashlib.sha256(delta_path.read_bytes()).hexdigest()
    assert parsed_manifest.packages[1].size_bytes == delta_path.stat().st_size
    assert parsed_manifest.packages[1].url == "/v1/catalog/packages/catalog-0002.pdcat"


def test_delta_with_no_changes_writes_nothing(tmp_path: Path) -> None:
    rows = _snapshot_rows()
    base_csv = _write_csv(tmp_path / "base.csv", rows)
    base_path = tmp_path / "out" / "catalog-0001.pdcat"
    manifest_path = tmp_path / "out" / "manifest.json"
    build_catalog(
        base_csv,
        kind="snapshot",
        key_id=CATALOG_KEY_ID,
        seed=CATALOG_SEED,
        output_path=base_path,
        manifest_path=manifest_path,
    )
    manifest_before = manifest_path.read_bytes()
    next_csv = _write_csv(tmp_path / "same.csv", rows)
    next_path = tmp_path / "out" / "catalog-0002.pdcat"
    result = build_catalog(
        next_csv,
        kind="delta",
        base_path=base_path,
        key_id=CATALOG_KEY_ID,
        seed=CATALOG_SEED,
        output_path=next_path,
        manifest_path=manifest_path,
    )
    assert result.written is False
    assert result.package is None
    assert result.package_bytes is None
    assert result.changed_global_codes == ()
    assert not next_path.exists()
    assert manifest_path.read_bytes() == manifest_before


def test_delta_rejects_wrong_base_key_and_wrong_sequence(tmp_path: Path) -> None:
    csv_path = _write_csv(tmp_path / "catalog.csv", _snapshot_rows())
    base_path = tmp_path / "out" / "catalog-0001.pdcat"
    build_catalog(
        csv_path,
        kind="snapshot",
        key_id=CATALOG_KEY_ID,
        seed=CATALOG_SEED,
        output_path=base_path,
    )
    with pytest.raises(CatalogBuilderError, match="تعذر التحقق من الحزمة الأساسية"):
        build_catalog(
            csv_path,
            kind="delta",
            base_path=base_path,
            key_id=CATALOG_KEY_ID,
            seed=bytes([7]) * 32,
            output_path=tmp_path / "out" / "catalog-0002.pdcat",
        )
    changed = _write_csv(
        tmp_path / "changed.csv",
        [{**_snapshot_rows()[0], "retail_price": "11.00"}],
    )
    with pytest.raises(CatalogBuilderError, match="تسلسل الحزمة"):
        build_catalog(
            changed,
            kind="delta",
            base_path=base_path,
            key_id=CATALOG_KEY_ID,
            seed=CATALOG_SEED,
            output_path=tmp_path / "out" / "catalog-0002.pdcat",
            sequence=5,
        )
    with pytest.raises(CatalogBuilderError, match="--base"):
        build_catalog(
            csv_path,
            kind="delta",
            key_id=CATALOG_KEY_ID,
            seed=CATALOG_SEED,
            output_path=tmp_path / "out" / "missing-base.pdcat",
        )


def test_manifest_duplicate_sequence_requires_explicit_replace_and_url_options(
    tmp_path: Path,
) -> None:
    csv_path = _write_csv(tmp_path / "catalog.csv", _snapshot_rows())
    manifest_path = tmp_path / "out" / "manifest.json"
    first_output = tmp_path / "out" / "catalog-0001.pdcat"
    build_catalog(
        csv_path,
        kind="snapshot",
        key_id=CATALOG_KEY_ID,
        seed=CATALOG_SEED,
        output_path=first_output,
        manifest_path=manifest_path,
        created_at="2026-12-28T12:00:00Z",
        package_url="https://cdn.example.com/catalog/catalog-0001.pdcat",
    )
    entry = parse_manifest(manifest_path.read_bytes()).packages[0]
    assert entry.url == "https://cdn.example.com/catalog/catalog-0001.pdcat"

    second_output = tmp_path / "out" / "rebuilt-0001.pdcat"
    with pytest.raises(CatalogBuilderError, match="موجود بالفعل في البيان"):
        build_catalog(
            csv_path,
            kind="snapshot",
            key_id=CATALOG_KEY_ID,
            seed=CATALOG_SEED,
            output_path=second_output,
            manifest_path=manifest_path,
            created_at="2026-12-28T13:00:00Z",
        )
    assert not second_output.exists()

    rebuilt = build_catalog(
        csv_path,
        kind="snapshot",
        key_id=CATALOG_KEY_ID,
        seed=CATALOG_SEED,
        output_path=second_output,
        manifest_path=manifest_path,
        created_at="2026-12-28T13:00:00Z",
        url_prefix="/catalog/packages/",
        replace_manifest_entry=True,
    )
    assert rebuilt.written
    parsed = parse_manifest(manifest_path.read_bytes())
    assert parsed.latest_sequence == 1
    assert len(parsed.packages) == 1
    assert parsed.packages[0].url == "/catalog/packages/rebuilt-0001.pdcat"

    next_csv = _write_csv(
        tmp_path / "next.csv", [{**_snapshot_rows()[0], "retail_price": "11.00"}]
    )
    next_output = tmp_path / "out" / "catalog-0002.pdcat"
    next_manifest = tmp_path / "out" / "other-manifest.json"
    result = build_catalog(
        next_csv,
        kind="delta",
        base_path=second_output,
        key_id=CATALOG_KEY_ID,
        seed=CATALOG_SEED,
        output_path=next_output,
        manifest_path=next_manifest,
        package_url="https://cdn.example.com/catalog/catalog-0002.pdcat",
    )
    assert result.manifest_latest_sequence == 2
    other = parse_manifest(next_manifest.read_bytes())
    assert [item.sequence for item in other.packages] == [2]
    assert other.packages[0].url == "https://cdn.example.com/catalog/catalog-0002.pdcat"


def test_build_rejects_bad_output_extension(tmp_path: Path) -> None:
    csv_path = _write_csv(tmp_path / "catalog.csv", _snapshot_rows())
    with pytest.raises(CatalogBuilderError, match="pdcat"):
        build_catalog(
            csv_path,
            kind="snapshot",
            key_id=CATALOG_KEY_ID,
            seed=CATALOG_SEED,
            output_path=tmp_path / "out" / "catalog.zip",
        )
