"""Pure catalogue package grammar plus signing, verification and file helpers."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest
from tests.support import (
    CATALOG_KEY_ID,
    CATALOG_SEED,
    catalog_barcode,
    catalog_drug,
    catalog_ingredient,
    catalog_keyring,
    catalog_manufacturer,
    catalog_package,
    catalog_unit,
    signed_catalog_package,
)

from pharmadesk.application.catalog_keys import CatalogKeyring
from pharmadesk.application.catalog_package import (
    CatalogPackageVerificationError,
    read_package_file,
    sign_package,
    verify_package_bytes,
    write_package_file,
)
from pharmadesk.application.errors import ValidationError
from pharmadesk.domain import ed25519
from pharmadesk.domain.catalog_package import (
    CATALOG_PACKAGE_SCHEMA_VERSION,
    MAX_PACKAGE_BYTES,
    PACKAGE_EXTENSION,
    PACKAGE_FORMAT,
    CatalogDrug,
    CatalogPackage,
    CatalogPackageError,
    TradeStatus,
    build_envelope,
    canonical_json_bytes,
    canonical_json_text,
    load_envelope,
    package_signing_message,
    package_to_payload,
    parse_package_payload,
    trade_status_label,
)
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity


def _payload() -> dict[str, Any]:
    return package_to_payload(catalog_package())


def _assert_invalid(payload: object, fragment: str = "") -> None:
    with pytest.raises(CatalogPackageError) as excinfo:
        parse_package_payload(payload)
    if fragment:
        assert fragment in str(excinfo.value)


# --------------------------------------------------------------- payload shape
def test_payload_round_trip_keeps_every_catalogue_field() -> None:
    package = catalog_package(
        sequence=3,
        package_id="pkg-2026-003",
        skipped_global_codes=("PC-001",),
        manufacturers=(
            catalog_manufacturer("MFR-001", name="الشركة المتحدة للأدوية", country="مصر"),
            catalog_manufacturer("MFR-002", name="شركة النيل", country=""),
        ),
        drugs=(
            catalog_drug("PC-001", atc_code="N02BE01"),
            catalog_drug(
                "PC-002",
                name_ar="أموكسيسيلين 500 مجم",
                name_en="Amoxicillin",
                strength="500 mg",
                form="كبسولات",
                route="فموي",
                pack_size="10 كبسولات",
                is_prescription=True,
                trade_status="suspended",
                base_unit_name="قرص",
                units=(
                    catalog_unit(
                        "شريط",
                        factor_to_base="10",
                        retail_price="120.00",
                        is_default_sale=False,
                        is_default_purchase=True,
                        barcodes=(catalog_barcode(2),),
                    ),
                    catalog_unit(
                        "علبة",
                        factor_to_base="1",
                        retail_price="12.00",
                        is_default_sale=True,
                        barcodes=(catalog_barcode(3),),
                    ),
                ),
                ingredients=(
                    catalog_ingredient("أموكسيسيلين", "500 mg"),
                    catalog_ingredient("حمض الكلافولانيك", "125 mg"),
                ),
            ),
        ),
    )
    payload = package_to_payload(package)
    assert payload["schema_version"] == CATALOG_PACKAGE_SCHEMA_VERSION == 11
    assert payload["package_id"] == "pkg-2026-003"
    assert payload["sequence"] == 3
    assert payload["skipped_global_codes"] == ["PC-001"]
    assert [item["code"] for item in payload["manufacturers"]] == ["MFR-001", "MFR-002"]
    assert payload["drugs"][0]["atc_code"] == "N02BE01"

    restored = parse_package_payload(payload)
    assert restored == package
    assert restored.skipped_codes == frozenset({"PC-001"})
    assert restored.drugs[1].trade_status == "suspended"
    assert restored.drugs[1].is_prescription is True
    assert restored.drugs[1].units[0].barcodes == (catalog_barcode(2),)
    assert restored.drugs[1].ingredients[0].strength.text() == "500 mg"


def test_missing_default_units_normalise_to_first_unit() -> None:
    drug = catalog_drug(
        units=(
            catalog_unit("شريط", factor_to_base="10", retail_price="100.00"),
            catalog_unit("علبة", factor_to_base="1", retail_price="12.00"),
        ),
    )
    payload = package_to_payload(catalog_package(drugs=(drug,)))
    for unit in payload["drugs"][0]["units"]:
        unit.pop("is_default_sale")
        unit.pop("is_default_purchase")

    parsed = parse_package_payload(payload).drugs[0]
    assert parsed.units[0].is_default_sale is True
    assert parsed.units[0].is_default_purchase is True
    assert parsed.units[1].is_default_sale is False
    assert parsed.units[1].is_default_purchase is False


def test_purchase_default_is_normalised_independently_of_sale_default() -> None:
    drug = catalog_drug(
        units=(
            catalog_unit(
                "شريط",
                factor_to_base="10",
                retail_price="100.00",
                is_default_sale=True,
            ),
            catalog_unit("علبة", factor_to_base="1", retail_price="12.00"),
        ),
    )
    parsed = parse_package_payload(package_to_payload(catalog_package(drugs=(drug,)))).drugs[0]
    assert parsed.units[0].is_default_sale is True
    assert parsed.units[0].is_default_purchase is True
    assert parsed.units[1].is_default_sale is False


def test_optional_fields_may_be_omitted_from_payload() -> None:
    minimal = {
        "schema_version": 11,
        "package_id": "pkg-min",
        "sequence": 1,
        "created_at": "2026-12-26T10:00:00Z",
        "manufacturers": [{"code": "MFR-001", "name": "الشركة المتحدة للأدوية"}],
        "drugs": [
            {
                "global_code": "PC-001",
                "name_ar": "باراسيتامول 500 مجم",
                "manufacturer_code": "MFR-001",
                "trade_status": "active",
                "units": [
                    {
                        "name_ar": "علبة",
                        "factor_to_base": "1",
                        "retail_price": "25.00",
                    }
                ],
            }
        ],
    }
    parsed = parse_package_payload(minimal)
    drug = parsed.drugs[0]
    assert drug.base_unit_name == "قرص"
    assert drug.units[0].barcodes == ()
    assert drug.units[0].is_default_sale is True
    assert drug.units[0].is_default_purchase is True
    assert drug.ingredients == ()
    assert parsed.skipped_global_codes == ()
    assert drug.name_en == ""
    assert drug.is_prescription is False


def test_catalog_drug_accepts_trade_status_enum() -> None:
    drug = CatalogDrug(
        global_code="PC-010",
        name_ar="دواء",
        manufacturer_code="MFR-001",
        trade_status=TradeStatus.WITHDRAWN,
        units=(catalog_unit(),),
    )
    assert drug.trade_status == "withdrawn"
    assert trade_status_label("withdrawn") == "مسحوب من التداول"
    assert trade_status_label("unknown-status") == "unknown-status"


# ----------------------------------------------------------- payload rejections
@pytest.mark.parametrize("payload", [None, [], "text", 12])
def test_payload_must_be_an_object(payload: object) -> None:
    _assert_invalid(payload, "كائن JSON")


@pytest.mark.parametrize("schema", [10, 12, 0, "11", True, None])
def test_schema_version_must_be_integer_11(schema: object) -> None:
    data = _payload()
    data["schema_version"] = schema
    _assert_invalid(data, "إصدار مخطط الحزمة")


def test_unknown_or_missing_top_level_fields_are_rejected() -> None:
    extra = _payload()
    extra["extra"] = 1
    _assert_invalid(extra, "حقول غير معروفة")

    missing = _payload()
    del missing["drugs"]
    _assert_invalid(missing, "حقول مطلوبة مفقودة")

    missing_package_id = _payload()
    missing_package_id["package_id"] = "   "
    _assert_invalid(missing_package_id, "معرّف الحزمة مطلوب")


@pytest.mark.parametrize("sequence", [0, -1, True, 1.5, "1", None])
def test_sequence_must_be_positive_integer(sequence: object) -> None:
    data = _payload()
    data["sequence"] = sequence
    _assert_invalid(data, "تسلسل الحزمة")


@pytest.mark.parametrize("created_at", ["", "   ", 12, None])
def test_created_at_must_be_non_empty_text(created_at: object) -> None:
    data = _payload()
    data["created_at"] = created_at
    _assert_invalid(data, "وقت إنشاء الحزمة")


def test_manufacturers_must_be_a_list_of_valid_unique_entries() -> None:
    data = _payload()
    data["manufacturers"] = "bad"
    _assert_invalid(data, "قائمة الشركات")

    data = _payload()
    data["manufacturers"] = ["bad"]
    _assert_invalid(data, "كائن JSON")

    data = _payload()
    data["manufacturers"][0]["unknown"] = 1
    _assert_invalid(data, "حقول غير معروفة")

    data = _payload()
    del data["manufacturers"][0]["name"]
    _assert_invalid(data, "حقول مطلوبة مفقودة")

    data = _payload()
    data["manufacturers"].append({"code": "MFR-001", "name": "شركة أخرى"})
    _assert_invalid(data, "كود الشركة مكرر")

    data = _payload()
    data["manufacturers"].append({"code": "MFR-002", "name": "الشركة المتحدة للأدوية"})
    _assert_invalid(data, "اسم الشركة مكرر")

    data = _payload()
    data["manufacturers"][0]["country"] = 5
    _assert_invalid(data, "بلد الشركة")


def test_drugs_list_validation() -> None:
    data = _payload()
    data["drugs"] = "bad"
    _assert_invalid(data, "قائمة الأدوية")

    data = _payload()
    data["drugs"] = []
    _assert_invalid(data, "على الأقل")

    data = _payload()
    data["drugs"][0]["extra"] = 1
    _assert_invalid(data, "حقول غير معروفة")

    data = _payload()
    del data["drugs"][0]["global_code"]
    _assert_invalid(data, "حقول مطلوبة مفقودة")

    data = _payload()
    data["drugs"][0]["global_code"] = ""
    _assert_invalid(data, "الكود العالمي للدواء")


def test_duplicate_global_code_is_rejected() -> None:
    data = _payload()
    second = copy.deepcopy(data["drugs"][0])
    data["drugs"].append(second)
    _assert_invalid(data, "الكود العالمي للدواء مكرر")


def test_drug_manufacturer_reference_must_exist() -> None:
    data = _payload()
    data["drugs"][0]["manufacturer_code"] = "MFR-404"
    _assert_invalid(data, "شركة غير موجودة")


@pytest.mark.parametrize("status", ["active", "suspended", "withdrawn", "ACTIVE", " Suspended "])
def test_valid_trade_statuses_are_accepted_and_normalised(status: str) -> None:
    data = _payload()
    data["drugs"][0]["trade_status"] = status
    assert parse_package_payload(data).drugs[0].trade_status == status.strip().lower()


@pytest.mark.parametrize("status", ["", "banned", "discontinued", "1", 1, None, True])
def test_invalid_trade_statuses_are_rejected(status: object) -> None:
    data = _payload()
    data["drugs"][0]["trade_status"] = status
    _assert_invalid(data, "حالة التداول")


def test_atc_code_is_uppercased_and_trimmed() -> None:
    data = _payload()
    data["drugs"][0]["atc_code"] = " n02be01 "
    assert parse_package_payload(data).drugs[0].atc_code == "N02BE01"


def test_drug_text_fields_reject_wrong_types_and_excessive_lengths() -> None:
    data = _payload()
    data["drugs"][0]["name_ar"] = 5
    _assert_invalid(data, "الاسم العربي للدواء")

    data = _payload()
    data["drugs"][0]["name_en"] = "x" * 201
    _assert_invalid(data, "أطول من الحد")

    data = _payload()
    data["drugs"][0]["atc_code"] = "A" * 17
    _assert_invalid(data, "كود ATC")

    data = _payload()
    data["drugs"][0]["is_prescription"] = "true"
    _assert_invalid(data, "هل الدواء بوصفة طبية")


def test_units_validation_requires_at_least_one_unit() -> None:
    data = _payload()
    data["drugs"][0]["units"] = []
    _assert_invalid(data, "وحدة واحدة على الأقل")

    data = _payload()
    data["drugs"][0]["units"] = "bad"
    _assert_invalid(data, "يجب أن تكون قائمة")

    data = _payload()
    data["drugs"][0]["units"][0]["extra"] = 1
    _assert_invalid(data, "حقول غير معروفة")

    data = _payload()
    del data["drugs"][0]["units"][0]["retail_price"]
    _assert_invalid(data, "حقول مطلوبة مفقودة")


def test_unit_names_must_be_unique() -> None:
    data = _payload()
    data["drugs"][0]["units"].append(
        {"name_ar": "علبة", "factor_to_base": "1", "retail_price": "25.00"}
    )
    _assert_invalid(data, "اسم الوحدة مكرر")


@pytest.mark.parametrize("factor", ["0", "-1", "abc", "", 1.5, True, None])
def test_unit_factor_must_be_positive_decimal(factor: object) -> None:
    data = _payload()
    data["drugs"][0]["units"][0]["factor_to_base"] = factor
    _assert_invalid(data, "معامل")


def test_negative_unit_price_is_rejected() -> None:
    data = _payload()
    data["drugs"][0]["units"][0]["retail_price"] = "-1.00"
    _assert_invalid(data, "لا يكون سالبًا")


@pytest.mark.parametrize("price", ["", "abc", 25.5, True, None, []])
def test_unit_price_must_be_decimal_text(price: object) -> None:
    data = _payload()
    data["drugs"][0]["units"][0]["retail_price"] = price
    _assert_invalid(data, "سعر")


def test_default_flags_must_be_booleans_and_at_most_one_each() -> None:
    data = _payload()
    data["drugs"][0]["units"][0]["is_default_sale"] = "yes"
    _assert_invalid(data, "وحدة البيع الافتراضية")

    data = _payload()
    data["drugs"][0]["units"] = [
        {
            "name_ar": "علبة",
            "factor_to_base": "1",
            "retail_price": "25.00",
            "is_default_sale": True,
        },
        {
            "name_ar": "شريط",
            "factor_to_base": "1",
            "retail_price": "5.00",
            "is_default_sale": True,
        },
    ]
    _assert_invalid(data, "أكثر من وحدة واحدة")

    data = _payload()
    data["drugs"][0]["units"] = [
        {
            "name_ar": "علبة",
            "factor_to_base": "1",
            "retail_price": "25.00",
            "is_default_purchase": True,
        },
        {
            "name_ar": "شريط",
            "factor_to_base": "1",
            "retail_price": "5.00",
            "is_default_purchase": True,
        },
    ]
    _assert_invalid(data, "أكثر من وحدة واحدة")


def test_barcodes_must_be_valid_unique_strings_inside_package() -> None:
    data = _payload()
    data["drugs"][0]["units"][0]["barcodes"] = [catalog_barcode(1), catalog_barcode(1)]
    _assert_invalid(data, "الباركود مكرر")

    data = _payload()
    data["drugs"][0]["units"][0]["barcodes"] = ["123"]
    _assert_invalid(data, "باركود غير صالح")

    data = _payload()
    data["drugs"][0]["units"][0]["barcodes"] = [123]
    _assert_invalid(data, "نصوص فقط")

    data = _payload()
    data["drugs"][0]["units"][0]["barcodes"] = "123456"
    _assert_invalid(data, "يجب أن تكون قائمة")

    data = _payload()
    second = copy.deepcopy(data["drugs"][0])
    second["global_code"] = "PC-002"
    second["name_ar"] = "دواء ثانٍ"
    data["drugs"].append(second)
    _assert_invalid(data, "الباركود مكرر")


def test_barcode_is_normalised_before_deduplication() -> None:
    barcode = catalog_barcode(1)
    drug = catalog_drug(
        units=(catalog_unit(barcodes=(f"  {barcode}  ",)),),
    )
    parsed = parse_package_payload(package_to_payload(catalog_package(drugs=(drug,))))
    assert parsed.drugs[0].units[0].barcodes == (barcode,)


def test_ingredients_validation() -> None:
    data = _payload()
    data["drugs"][0]["ingredients"] = "bad"
    _assert_invalid(data, "المواد الفعالة")

    data = _payload()
    data["drugs"][0]["ingredients"] = [{"name": "باراسيتامول"}]
    _assert_invalid(data, "حقول مطلوبة مفقودة")

    data = _payload()
    data["drugs"][0]["ingredients"] = [{"name": "باراسيتامول", "strength": "bad"}]
    _assert_invalid(data, "تركيز المادة الفعالة")

    data = _payload()
    data["drugs"][0]["ingredients"] = [
        {"name": "باراسيتامول", "strength": "500 mg"},
        {"name": "باراسيتامول", "strength": "500 mg"},
    ]
    _assert_invalid(data, "المادة الفعالة مكررة")

    data = _payload()
    data["drugs"][0]["ingredients"] = [{"name": "  ", "strength": "500 mg"}]
    _assert_invalid(data, "اسم المادة الفعالة")

    data = _payload()
    data["drugs"][0]["ingredients"] = [{"name": "باراسيتامول", "strength": 500}]
    _assert_invalid(data, "يجب أن يكون نصًا")


def test_skipped_global_codes_must_reference_package_drugs_without_duplicates() -> None:
    data = _payload()
    data["skipped_global_codes"] = ["PC-404"]
    _assert_invalid(data, "لا يشير إلى دواء")

    data = _payload()
    data["skipped_global_codes"] = ["PC-001", "PC-001"]
    _assert_invalid(data, "مستثنى مكرر")

    data = _payload()
    data["skipped_global_codes"] = "PC-001"
    _assert_invalid(data, "قائمة الأكواد")

    data = _payload()
    data["skipped_global_codes"] = ["PC-001"]
    assert parse_package_payload(data).skipped_global_codes == ("PC-001",)


def test_payload_json_types_are_strict() -> None:
    data = _payload()
    data["drugs"][0]["name_en"] = 5
    _assert_invalid(data, "الاسم الإنجليزي للدواء")

    data = _payload()
    data["sequence"] = 1.0
    _assert_invalid(data, "تسلسل الحزمة")


# --------------------------------------------------------- canonical JSON/envelope
def test_canonical_json_is_sorted_compact_and_preserves_unicode() -> None:
    value = {"b": 1, "a": "باراسيتامول", "nested": {"z": True, "y": None}}
    text = canonical_json_text(value)
    assert text == '{"a":"باراسيتامول","b":1,"nested":{"y":null,"z":true}}'
    assert canonical_json_bytes(value) == text.encode("utf-8")
    assert "\\u" not in text


def test_canonical_json_rejects_unserializable_values() -> None:
    with pytest.raises(CatalogPackageError):
        canonical_json_text({"bad": object()})
    with pytest.raises(CatalogPackageError):
        canonical_json_text({"bad": float("nan")})


def test_signing_message_covers_format_key_and_payload_only() -> None:
    payload = _payload()
    message = package_signing_message(PACKAGE_FORMAT, CATALOG_KEY_ID, payload)
    assert message == canonical_json_bytes(
        {"format": PACKAGE_FORMAT, "key_id": CATALOG_KEY_ID, "payload": payload}
    )
    assert b"signature" not in message
    assert "باراسيتامول".encode() in message


def test_build_envelope_validates_key_id_and_signature_hex() -> None:
    package = catalog_package()
    signature = "ab" * 64
    envelope = build_envelope(package, key_id=" catalog-2026 ", signature_hex=signature.upper())
    assert envelope["format"] == PACKAGE_FORMAT
    assert envelope["key_id"] == "catalog-2026"
    assert envelope["signature"] == signature

    with pytest.raises(CatalogPackageError):
        build_envelope(package, key_id="  ", signature_hex=signature)
    with pytest.raises(CatalogPackageError):
        build_envelope(package, key_id="catalog-2026", signature_hex="00")
    with pytest.raises(CatalogPackageError):
        build_envelope(package, key_id="catalog-2026", signature_hex="zz" * 64)


def test_load_envelope_parses_and_normalises_valid_document() -> None:
    raw = signed_catalog_package().decode("utf-8")
    envelope = load_envelope(raw)
    assert envelope["format"] == PACKAGE_FORMAT
    assert envelope["key_id"] == CATALOG_KEY_ID
    assert len(envelope["signature"]) == 128
    assert envelope["signature"] == envelope["signature"].lower()
    # bytes and str inputs are equivalent
    assert load_envelope(raw.encode("utf-8")) == envelope


def test_load_envelope_accepts_uppercase_signature_and_key_id_whitespace() -> None:
    document = json.loads(signed_catalog_package().decode("utf-8"))
    document["signature"] = document["signature"].upper()
    document["key_id"] = f"  {CATALOG_KEY_ID}  "
    envelope = load_envelope(json.dumps(document))
    assert envelope["signature"] == document["signature"].lower()
    assert envelope["key_id"] == CATALOG_KEY_ID


@pytest.mark.parametrize(
    ("mutate", "fragment"),
    [
        (lambda d: d.update(format="other/1"), "صيغة الحزمة غير مدعومة"),
        (lambda d: d.update(key_id=" "), "معرّف مفتاح التوقيع"),
        (lambda d: d.update(key_id=5), "معرّف مفتاح التوقيع"),
        (lambda d: d.update(signature=5), "توقيع الحزمة"),
        (lambda d: d.update(signature="00"), "64 بايت"),
        (lambda d: d.update(signature="zz" * 64), "64 بايت"),
        (lambda d: d.update(payload=[]), "حمولة الحزمة"),
        (lambda d: d.pop("payload"), "حقول مطلوبة مفقودة"),
        (lambda d: d.update(extra=1), "حقول غير معروفة"),
    ],
)
def test_load_envelope_rejects_invalid_structure(mutate: Any, fragment: str) -> None:
    document = json.loads(signed_catalog_package().decode("utf-8"))
    mutate(document)
    with pytest.raises(CatalogPackageError) as excinfo:
        load_envelope(json.dumps(document, ensure_ascii=False))
    assert fragment in str(excinfo.value)


def test_load_envelope_rejects_duplicate_keys_bad_encoding_and_non_json() -> None:
    raw = signed_catalog_package().decode("utf-8")
    duplicate = raw[:-1] + ',"format":"duplicate"}'
    with pytest.raises(CatalogPackageError) as excinfo:
        load_envelope(duplicate)
    assert "مكرر" in str(excinfo.value)

    with pytest.raises(CatalogPackageError) as excinfo:
        load_envelope(b"\xff\xfe")
    assert "UTF-8" in str(excinfo.value)

    with pytest.raises(CatalogPackageError) as excinfo:
        load_envelope("{not json")
    assert "JSON" in str(excinfo.value)

    with pytest.raises(CatalogPackageError):
        load_envelope(json.dumps([1, 2]))
    with pytest.raises(CatalogPackageError):
        load_envelope(123)  # type: ignore[arg-type]


# ------------------------------------------------------------------ signing I/O
def test_sign_package_produces_verifiable_canonical_envelope() -> None:
    package = catalog_package(sequence=2)
    data = sign_package(package, key_id=CATALOG_KEY_ID, seed=CATALOG_SEED)
    assert isinstance(data, bytes)
    text = data.decode("utf-8")
    assert text == canonical_json_text(json.loads(text))

    document = json.loads(text)
    payload = document["payload"]
    expected_message = package_signing_message(PACKAGE_FORMAT, CATALOG_KEY_ID, payload)
    expected_signature = ed25519.sign(CATALOG_SEED, expected_message).hex()
    assert document["signature"] == expected_signature
    assert document["format"] == PACKAGE_FORMAT
    assert document["key_id"] == CATALOG_KEY_ID

    verified = verify_package_bytes(data, catalog_keyring())
    assert verified.format == PACKAGE_FORMAT
    assert verified.key_id == CATALOG_KEY_ID
    assert verified.package == package
    assert verified.signature == expected_signature
    assert verified.signing_message == expected_message
    assert verified.payload_json == canonical_json_text(payload)
    assert verified.envelope_json == text


def test_sign_package_rejects_invalid_seed_and_invalid_package() -> None:
    with pytest.raises(CatalogPackageVerificationError):
        sign_package(catalog_package(), key_id=CATALOG_KEY_ID, seed=b"short")
    with pytest.raises(CatalogPackageVerificationError):
        sign_package(
            catalog_package(drugs=()),
            key_id=CATALOG_KEY_ID,
            seed=CATALOG_SEED,
        )


def test_sign_package_does_not_require_keyring_and_can_use_rotated_key() -> None:
    other_seed = bytes([7]) * 32
    other_public = ed25519.public_key_from_seed(other_seed)
    package = catalog_package()
    data = sign_package(package, key_id="catalog-2027", seed=other_seed)

    with pytest.raises(CatalogPackageVerificationError) as excinfo:
        verify_package_bytes(data, catalog_keyring())
    assert "غير معروف" in str(excinfo.value)

    rotated = catalog_keyring({"catalog-2027": other_public})
    assert verify_package_bytes(data, rotated).key_id == "catalog-2027"

    wrong_key_for_rotated_id = CatalogKeyring.from_mapping(
        {"catalog-2027": ed25519.public_key_from_seed(CATALOG_SEED)}
    )
    with pytest.raises(CatalogPackageVerificationError) as excinfo:
        verify_package_bytes(data, wrong_key_for_rotated_id)
    assert "غير صالح" in str(excinfo.value)


def test_verify_rejects_unknown_key_and_wrong_signature() -> None:
    data = sign_package(catalog_package(), key_id=CATALOG_KEY_ID, seed=CATALOG_SEED)
    empty = CatalogKeyring.empty()
    with pytest.raises(CatalogPackageVerificationError) as excinfo:
        verify_package_bytes(data, empty)
    assert "غير معروف" in str(excinfo.value)
    assert isinstance(excinfo.value, ValidationError)
    assert isinstance(excinfo.value, ValueError)

    other_public = ed25519.public_key_from_seed(bytes([9]) * 32)
    with pytest.raises(CatalogPackageVerificationError) as excinfo:
        verify_package_bytes(data, CatalogKeyring.from_mapping({CATALOG_KEY_ID: other_public}))
    assert "غير صالح" in str(excinfo.value)


def test_verify_rejects_tampered_payload_key_id_or_signature() -> None:
    original = sign_package(catalog_package(), key_id=CATALOG_KEY_ID, seed=CATALOG_SEED)
    document = json.loads(original.decode("utf-8"))
    keyring = catalog_keyring()

    tampered_payload = copy.deepcopy(document)
    tampered_payload["payload"]["drugs"][0]["name_ar"] = "دواء معدّل"
    with pytest.raises(CatalogPackageVerificationError) as excinfo:
        verify_package_bytes(canonical_json_bytes(tampered_payload), keyring)
    assert "غير صالح" in str(excinfo.value)

    tampered_signature = copy.deepcopy(document)
    sig = tampered_signature["signature"]
    tampered_signature["signature"] = ("0" if sig[0] != "0" else "1") + sig[1:]
    with pytest.raises(CatalogPackageVerificationError):
        verify_package_bytes(canonical_json_bytes(tampered_signature), keyring)

    tampered_key = copy.deepcopy(document)
    tampered_key["key_id"] = "catalog-other"
    # signed with a non-whitelisted key id: unknown before signature check
    with pytest.raises(CatalogPackageVerificationError):
        verify_package_bytes(
            canonical_json_bytes(tampered_key),
            catalog_keyring({"catalog-other": ed25519.public_key_from_seed(CATALOG_SEED)}),
        )


def test_verify_checks_signature_before_payload_validation() -> None:
    # A structurally invalid payload signed by a trusted key reports the
    # payload validation error, while an unsigned bad payload reports signature.
    keyring = catalog_keyring()
    bad_payload = _payload()
    bad_payload["drugs"] = []
    message = package_signing_message(PACKAGE_FORMAT, CATALOG_KEY_ID, bad_payload)
    signature = ed25519.sign(CATALOG_SEED, message).hex()
    document = {
        "format": PACKAGE_FORMAT,
        "key_id": CATALOG_KEY_ID,
        "payload": bad_payload,
        "signature": signature,
    }
    with pytest.raises(CatalogPackageVerificationError) as excinfo:
        verify_package_bytes(canonical_json_bytes(document), keyring)
    assert "على الأقل" in str(excinfo.value)

    document["signature"] = "00" * 64
    with pytest.raises(CatalogPackageVerificationError) as excinfo:
        verify_package_bytes(canonical_json_bytes(document), keyring)
    assert "غير صالح" in str(excinfo.value)


def test_verify_rejects_oversized_and_malformed_bytes() -> None:
    keyring = catalog_keyring()
    with pytest.raises(CatalogPackageVerificationError) as excinfo:
        verify_package_bytes(b" " * (MAX_PACKAGE_BYTES + 1), keyring)
    assert "الحد المسموح" in str(excinfo.value)

    with pytest.raises(CatalogPackageVerificationError):
        verify_package_bytes(b"not json", keyring)
    with pytest.raises(CatalogPackageVerificationError):
        verify_package_bytes(b"\xff", keyring)


def test_verify_accepts_str_envelope() -> None:
    data = signed_catalog_package()
    assert (
        verify_package_bytes(data.decode("utf-8"), catalog_keyring()).package == catalog_package()
    )


def test_file_helpers_round_trip_and_enforce_extension(tmp_path: Path) -> None:
    data = signed_catalog_package()
    target = tmp_path / f"pkg-001{PACKAGE_EXTENSION}"
    write_package_file(target, data)
    assert target.read_bytes() == data
    verified = read_package_file(target, catalog_keyring())
    assert verified.package == catalog_package()

    verified_str = read_package_file(str(target), catalog_keyring())
    assert verified_str.package == catalog_package()

    wrong = tmp_path / "pkg-001.json"
    with pytest.raises(CatalogPackageVerificationError) as excinfo:
        write_package_file(wrong, data)
    assert PACKAGE_EXTENSION in str(excinfo.value)
    with pytest.raises(CatalogPackageVerificationError):
        read_package_file(wrong, catalog_keyring())
    assert not wrong.exists()

    missing = tmp_path / "missing.pdcat"
    with pytest.raises(CatalogPackageVerificationError) as excinfo:
        read_package_file(missing, catalog_keyring())
    assert "تعذر قراءة" in str(excinfo.value)

    upper = tmp_path / "PKG.PDCAT"
    write_package_file(upper, data)
    assert read_package_file(upper, catalog_keyring()).package == catalog_package()


def test_file_helpers_reject_oversized_package_on_read_and_write(tmp_path: Path) -> None:
    target = tmp_path / "large.pdcat"
    with pytest.raises(CatalogPackageVerificationError):
        write_package_file(target, b"x" * (MAX_PACKAGE_BYTES + 1))
    assert not target.exists()

    target.write_bytes(b"x" * (MAX_PACKAGE_BYTES + 1))
    with pytest.raises(CatalogPackageVerificationError) as excinfo:
        read_package_file(target, catalog_keyring())
    assert "الحد المسموح" in str(excinfo.value)


def test_package_helpers_validate_types() -> None:
    with pytest.raises(CatalogPackageError):
        package_to_payload("not a package")  # type: ignore[arg-type]
    with pytest.raises(CatalogPackageError):
        package_to_payload(
            CatalogPackage(
                package_id="pkg",
                sequence=1,
                created_at="2026-12-26T10:00:00Z",
                manufacturers=(),
                drugs=(),
                schema_version=10,
            )
        )


def test_unit_money_and_quantity_types_are_serialised_as_text() -> None:
    package = catalog_package(
        drugs=(
            catalog_drug(
                units=(
                    catalog_unit(
                        "علبة",
                        factor_to_base="1.5",
                        retail_price="25.00",
                        barcodes=(catalog_barcode(1),),
                    ),
                )
            ),
        )
    )
    payload = package_to_payload(package)
    unit = payload["drugs"][0]["units"][0]
    assert unit["factor_to_base"] == str(Quantity("1.5"))
    assert unit["retail_price"] == str(Money("25.00"))
    assert isinstance(unit["factor_to_base"], str)
    assert isinstance(unit["retail_price"], str)
