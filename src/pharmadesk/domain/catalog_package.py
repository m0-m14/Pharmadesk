"""Signed master drug-catalogue package format (``.pdcat`` payload).

The domain model is pure: no database, Qt or filesystem access.  A package is
an immutable, canonical set of manufacturers and drugs whose JSON payload is
signed with a dedicated Ed25519 catalogue key (never the offline licence key).

Envelope format (schema v11)::

    {
      "format": "pharmadesk.catalog.package/1",
      "key_id": "catalog-2026",
      "payload": { ... },
      "signature": "<128 lowercase hex characters>"
    }

The signature covers the canonical UTF-8 JSON of ``{format, key_id, payload}``
with sorted keys, compact separators and non-ASCII text preserved.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from pharmadesk.domain.barcode import BarcodeError, parse_barcode
from pharmadesk.domain.drug import (
    DrugDataError,
    Strength,
    normalize_ingredient,
    parse_strength,
)
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.domain.text import compact_text

PACKAGE_FORMAT = "pharmadesk.catalog.package/1"
CATALOG_PACKAGE_SCHEMA_VERSION = 11
PACKAGE_EXTENSION = ".pdcat"
MAX_PACKAGE_BYTES = 20 * 1024 * 1024
MAX_TEXT_LENGTH = 200
MAX_UNITS_PER_DRUG = 20
MAX_INGREDIENTS_PER_DRUG = 50
MAX_BARCODES_PER_UNIT = 20
# Capacity caps must accommodate national catalogues (the Egyptian dataset has
# ~27.6k drugs and ~5.4k manufacturers) while the 20 MiB envelope cap still
# bounds transport size.
MAX_PACKAGE_DRUGS = 50_000
MAX_PACKAGE_MANUFACTURERS = 10_000


class CatalogPackageError(ValueError):
    """A catalogue package is malformed, unsigned or fails validation."""


class TradeStatus(StrEnum):
    """Commercial availability of a drug in the master catalogue."""

    ACTIVE = "active"
    SUSPENDED = "suspended"
    WITHDRAWN = "withdrawn"


TRADE_STATUS_LABELS: dict[str, str] = {
    TradeStatus.ACTIVE: "متاح للتداول",
    TradeStatus.SUSPENDED: "موقوف مؤقتًا",
    TradeStatus.WITHDRAWN: "مسحوب من التداول",
}


def trade_status_label(value: str) -> str:
    return TRADE_STATUS_LABELS.get(value, value)


@dataclass(frozen=True, slots=True)
class CatalogManufacturer:
    code: str
    name: str
    country: str = ""


@dataclass(frozen=True, slots=True)
class CatalogIngredient:
    name: str
    strength: Strength


@dataclass(frozen=True, slots=True)
class CatalogUnit:
    name_ar: str
    factor_to_base: Quantity
    retail_price: Money
    is_default_sale: bool = False
    is_default_purchase: bool = False
    barcodes: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class CatalogDrug:
    global_code: str
    name_ar: str
    manufacturer_code: str
    trade_status: str = TradeStatus.ACTIVE.value
    name_en: str = ""
    scientific_name: str = ""
    form: str = ""
    strength: str = ""
    route: str = ""
    pack_size: str = ""
    atc_code: str = ""
    registration_no: str = ""
    storage_conditions: str = ""
    is_prescription: bool = False
    base_unit_name: str = ""
    units: tuple[CatalogUnit, ...] = ()
    ingredients: tuple[CatalogIngredient, ...] = ()

    def __post_init__(self) -> None:
        if isinstance(self.trade_status, TradeStatus):
            object.__setattr__(self, "trade_status", self.trade_status.value)
        object.__setattr__(self, "units", tuple(self.units))
        object.__setattr__(self, "ingredients", tuple(self.ingredients))


@dataclass(frozen=True, slots=True)
class CatalogPackage:
    package_id: str
    sequence: int
    created_at: str
    manufacturers: tuple[CatalogManufacturer, ...]
    drugs: tuple[CatalogDrug, ...]
    skipped_global_codes: tuple[str, ...] = ()
    schema_version: int = CATALOG_PACKAGE_SCHEMA_VERSION

    def __post_init__(self) -> None:
        object.__setattr__(self, "manufacturers", tuple(self.manufacturers))
        object.__setattr__(self, "drugs", tuple(self.drugs))
        object.__setattr__(
            self,
            "skipped_global_codes",
            tuple(self.skipped_global_codes),
        )

    @property
    def skipped_codes(self) -> frozenset[str]:
        return frozenset(self.skipped_global_codes)


@dataclass(frozen=True, slots=True)
class SignedCatalogPackage:
    """A verified envelope plus its canonical bytes for deterministic hashing."""

    format: str
    key_id: str
    package: CatalogPackage
    signature: str
    payload_json: str
    signing_message: bytes
    envelope_json: str

    @property
    def envelope_sha256(self) -> str:
        import hashlib

        return hashlib.sha256(self.envelope_json.encode("utf-8")).hexdigest()


# Compatibility aliases used by different layers / tooling.
CatalogPackageManufacturer = CatalogManufacturer
CatalogPackageUnit = CatalogUnit
CatalogPackageIngredient = CatalogIngredient
CatalogPackageDrug = CatalogDrug
PackageManufacturer = CatalogManufacturer
PackageUnit = CatalogUnit
PackageIngredient = CatalogIngredient
PackageDrug = CatalogDrug


def canonical_json_text(value: object) -> str:
    """Return deterministic UTF-8 canonical JSON text."""
    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise CatalogPackageError(f"تعذر ترميز الحزمة بصيغة JSON صالحة: {exc}") from exc


def canonical_json_bytes(value: object) -> bytes:
    return canonical_json_text(value).encode("utf-8")


def package_signing_message(format_name: str, key_id: str, payload: object) -> bytes:
    """Return the exact bytes covered by the Ed25519 signature."""
    return canonical_json_bytes({"format": format_name, "key_id": key_id, "payload": payload})


def _fail(message: str) -> CatalogPackageError:
    return CatalogPackageError(message)


def _require_object(value: object, label: str) -> dict[str, Any]:
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise _fail(f"{label} يجب أن يكون كائن JSON")
    return value


def _check_keys(
    value: Mapping[str, Any],
    *,
    label: str,
    required: Iterable[str],
    optional: Iterable[str] = (),
) -> None:
    allowed = set(required) | set(optional)
    missing = [name for name in required if name not in value]
    if missing:
        raise _fail(f"{label}: حقول مطلوبة مفقودة ({', '.join(missing)})")
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise _fail(f"{label}: حقول غير معروفة ({', '.join(unknown)})")


def _text(
    value: object,
    label: str,
    *,
    required: bool = False,
    max_length: int = MAX_TEXT_LENGTH,
) -> str:
    if value is None:
        if required:
            raise _fail(f"{label} مطلوب")
        return ""
    if not isinstance(value, str):
        raise _fail(f"{label} يجب أن يكون نصًا")
    cleaned = compact_text(value)
    if required and not cleaned:
        raise _fail(f"{label} مطلوب")
    if len(cleaned) > max_length:
        raise _fail(f"{label} أطول من الحد المسموح ({max_length})")
    return cleaned


def _strict_bool(value: object, label: str) -> bool:
    if not isinstance(value, bool):
        raise _fail(f"{label} يجب أن يكون true أو false")
    return value


def _strict_int(value: object, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise _fail(f"{label} يجب أن يكون عددًا صحيحًا")
    return value


def _money(value: object, label: str) -> Money:
    if isinstance(value, Money):
        return value
    if isinstance(value, (bool, float)):
        raise _fail(f"{label} يجب أن يكون رقمًا عشريًا كنص")
    if isinstance(value, int):
        value = str(value)
    if not isinstance(value, str) or not value.strip():
        raise _fail(f"{label} يجب أن يكون رقمًا عشريًا كنص")
    try:
        return Money(value.strip())
    except Exception as exc:
        raise _fail(f"{label} غير صالح: {exc}") from exc


def _quantity(value: object, label: str) -> Quantity:
    if isinstance(value, Quantity):
        return value
    if isinstance(value, (bool, float)):
        raise _fail(f"{label} يجب أن يكون رقمًا عشريًا كنص")
    if isinstance(value, int):
        value = str(value)
    if not isinstance(value, str) or not value.strip():
        raise _fail(f"{label} يجب أن يكون رقمًا عشريًا كنص")
    try:
        return Quantity(value.strip())
    except Exception as exc:
        raise _fail(f"{label} غير صالح: {exc}") from exc


def _trade_status(value: object, label: str) -> str:
    if isinstance(value, TradeStatus):
        return value.value
    if not isinstance(value, str):
        raise _fail(f"{label} يجب أن يكون active أو suspended أو withdrawn")
    cleaned = value.strip().lower()
    if cleaned not in {item.value for item in TradeStatus}:
        raise _fail(f"{label} غير صالح: {value!r} — المسموح active أو suspended أو withdrawn")
    return cleaned


def _parse_barcodes(value: object, label: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        raise _fail(f"{label} يجب أن تكون قائمة")
    if len(value) > MAX_BARCODES_PER_UNIT:
        raise _fail(f"{label} تحتوي على أكثر من الحد المسموح من الباركودات")
    result: list[str] = []
    for raw in value:
        if not isinstance(raw, str):
            raise _fail(f"{label} يجب أن تحتوي على نصوص فقط")
        try:
            parsed = parse_barcode(raw)
        except BarcodeError as exc:
            raise _fail(f"باركود غير صالح في {label}: {exc}") from exc
        result.append(parsed.value)
    return tuple(result)


def package_to_payload(package: CatalogPackage) -> dict[str, Any]:
    """Serialize ``package`` to its canonical dictionary, validating strictly."""
    if not isinstance(package, CatalogPackage):
        raise _fail("الحزمة يجب أن تكون CatalogPackage")
    if isinstance(package.schema_version, bool) or not isinstance(package.schema_version, int):
        raise _fail("إصدار مخطط الحزمة يجب أن يكون عددًا صحيحًا")
    if package.schema_version != CATALOG_PACKAGE_SCHEMA_VERSION:
        raise _fail(
            f"إصدار مخطط الحزمة غير مدعوم: {package.schema_version} "
            f"(المطلوب {CATALOG_PACKAGE_SCHEMA_VERSION})"
        )
    payload: dict[str, Any] = {
        "schema_version": package.schema_version,
        "package_id": _text(package.package_id, "معرّف الحزمة", required=True, max_length=80),
        "sequence": _strict_int(package.sequence, "تسلسل الحزمة"),
        "created_at": _text(package.created_at, "وقت إنشاء الحزمة", required=True, max_length=32),
        "manufacturers": [
            {
                "code": _text(item.code, "كود الشركة", required=True, max_length=80),
                "name": _text(item.name, "اسم الشركة", required=True, max_length=160),
                "country": _text(item.country, "بلد الشركة", max_length=80),
            }
            for item in package.manufacturers
        ],
        "drugs": [_drug_to_payload(drug) for drug in package.drugs],
        "skipped_global_codes": [
            _text(code, "كود دواء مستثنى", required=True, max_length=80)
            for code in package.skipped_global_codes
        ],
    }
    # Re-parse the generated payload so validation invariants have a single
    # implementation for both serializer and parser.
    parse_package_payload(payload)
    return payload


def _drug_to_payload(drug: CatalogDrug) -> dict[str, Any]:
    units = []
    for unit in drug.units:
        units.append(
            {
                "name_ar": _text(unit.name_ar, "اسم الوحدة", required=True, max_length=60),
                "factor_to_base": str(_quantity(unit.factor_to_base, "معامل الوحدة")),
                "retail_price": str(_money(unit.retail_price, "سعر الوحدة")),
                "is_default_sale": _strict_bool(unit.is_default_sale, "وحدة البيع الافتراضية"),
                "is_default_purchase": _strict_bool(
                    unit.is_default_purchase, "وحدة الشراء الافتراضية"
                ),
                "barcodes": list(_parse_barcodes(list(unit.barcodes), "باركودات الوحدة")),
            }
        )
    ingredients = []
    for ingredient in drug.ingredients:
        if not isinstance(ingredient, CatalogIngredient):
            raise _fail("بيانات المادة الفعالة غير صالحة")
        name = _text(ingredient.name, "اسم المادة الفعالة", required=True, max_length=160)
        strength = ingredient.strength
        if not isinstance(strength, Strength):
            raise _fail("تركيز المادة الفعالة غير صالح")
        ingredients.append({"name": name, "strength": strength.text()})
    return {
        "global_code": _text(
            drug.global_code, "الكود العالمي للدواء", required=True, max_length=80
        ),
        "name_ar": _text(drug.name_ar, "الاسم العربي للدواء", required=True),
        "name_en": _text(drug.name_en, "الاسم الإنجليزي للدواء"),
        "scientific_name": _text(drug.scientific_name, "الاسم العلمي للدواء"),
        "form": _text(drug.form, "الشكل الصيدلاني", max_length=80),
        "strength": _text(drug.strength, "التركيز", max_length=80),
        "route": _text(drug.route, "طريق الإعطاء", max_length=40),
        "pack_size": _text(drug.pack_size, "حجم العبوة", max_length=80),
        "atc_code": _text(drug.atc_code, "كود ATC", max_length=16).upper(),
        "registration_no": _text(drug.registration_no, "رقم التسجيل", max_length=80),
        "storage_conditions": _text(drug.storage_conditions, "ظروف التخزين", max_length=120),
        "is_prescription": _strict_bool(drug.is_prescription, "هل الدواء بوصفة طبية"),
        "trade_status": _trade_status(drug.trade_status, "حالة التداول"),
        "manufacturer_code": _text(
            drug.manufacturer_code, "كود الشركة المصنّعة", required=True, max_length=80
        ),
        "base_unit_name": _text(drug.base_unit_name, "اسم الوحدة الأساسية", max_length=40),
        "units": units,
        "ingredients": ingredients,
    }


def parse_package_payload(payload: object) -> CatalogPackage:
    """Validate and parse a canonical payload dictionary strictly."""
    data = _require_object(payload, "حمولة الحزمة")
    _check_keys(
        data,
        label="حمولة الحزمة",
        required=(
            "schema_version",
            "package_id",
            "sequence",
            "created_at",
            "manufacturers",
            "drugs",
        ),
        optional=("skipped_global_codes",),
    )
    schema_version = _strict_int(data["schema_version"], "إصدار مخطط الحزمة")
    if schema_version != CATALOG_PACKAGE_SCHEMA_VERSION:
        raise _fail(
            f"إصدار مخطط الحزمة غير مدعوم: {schema_version} "
            f"(المطلوب {CATALOG_PACKAGE_SCHEMA_VERSION})"
        )
    package_id = _text(data["package_id"], "معرّف الحزمة", required=True, max_length=80)
    sequence = _strict_int(data["sequence"], "تسلسل الحزمة")
    if sequence < 1:
        raise _fail("تسلسل الحزمة يجب أن يكون أكبر من صفر")
    created_at = _text(data["created_at"], "وقت إنشاء الحزمة", required=True, max_length=32)

    manufacturers_raw = data["manufacturers"]
    if not isinstance(manufacturers_raw, list):
        raise _fail("قائمة الشركات يجب أن تكون قائمة")
    if len(manufacturers_raw) > MAX_PACKAGE_MANUFACTURERS:
        raise _fail("قائمة الشركات أكبر من الحد المسموح")
    manufacturers: list[CatalogManufacturer] = []
    seen_manufacturer_codes: set[str] = set()
    seen_manufacturer_names: set[str] = set()
    for index, raw in enumerate(manufacturers_raw, start=1):
        entry = _require_object(raw, f"الشركة رقم {index}")
        _check_keys(
            entry,
            label=f"الشركة رقم {index}",
            required=("code", "name"),
            optional=("country",),
        )
        code = _text(entry["code"], "كود الشركة", required=True, max_length=80)
        if code in seen_manufacturer_codes:
            raise _fail(f"كود الشركة مكرر داخل الحزمة: {code}")
        seen_manufacturer_codes.add(code)
        name = _text(entry["name"], "اسم الشركة", required=True, max_length=160)
        name_key = normalize_ingredient(name)
        if name_key in seen_manufacturer_names:
            raise _fail(f"اسم الشركة مكرر داخل الحزمة: {name}")
        seen_manufacturer_names.add(name_key)
        country = _text(entry.get("country", ""), "بلد الشركة", max_length=80)
        manufacturers.append(CatalogManufacturer(code=code, name=name, country=country))

    drugs_raw = data["drugs"]
    if not isinstance(drugs_raw, list):
        raise _fail("قائمة الأدوية يجب أن تكون قائمة")
    if not drugs_raw:
        raise _fail("الحزمة يجب أن تحتوي على دواء واحد على الأقل")
    if len(drugs_raw) > MAX_PACKAGE_DRUGS:
        raise _fail("قائمة الأدوية أكبر من الحد المسموح")

    drugs: list[CatalogDrug] = []
    seen_global_codes: set[str] = set()
    seen_barcodes: set[str] = set()
    for index, raw in enumerate(drugs_raw, start=1):
        drug = _parse_drug(
            raw,
            index=index,
            manufacturer_codes=seen_manufacturer_codes,
            seen_global_codes=seen_global_codes,
            seen_barcodes=seen_barcodes,
        )
        drugs.append(drug)

    skipped_raw = data.get("skipped_global_codes", [])
    if skipped_raw is None:
        skipped_raw = []
    if not isinstance(skipped_raw, list):
        raise _fail("قائمة الأكواد المستثناة يجب أن تكون قائمة")
    skipped: list[str] = []
    seen_skipped: set[str] = set()
    for raw in skipped_raw:
        code = _text(raw, "كود دواء مستثنى", required=True, max_length=80)
        if code in seen_skipped:
            raise _fail(f"كود الدواء المستثنى مكرر: {code}")
        if code not in seen_global_codes:
            raise _fail(f"الكود المستثنى لا يشير إلى دواء داخل الحزمة: {code}")
        seen_skipped.add(code)
        skipped.append(code)

    return CatalogPackage(
        package_id=package_id,
        sequence=sequence,
        created_at=created_at,
        manufacturers=tuple(manufacturers),
        drugs=tuple(drugs),
        skipped_global_codes=tuple(skipped),
        schema_version=schema_version,
    )


def _parse_drug(
    raw: object,
    *,
    index: int,
    manufacturer_codes: set[str],
    seen_global_codes: set[str],
    seen_barcodes: set[str],
) -> CatalogDrug:
    label = f"الدواء رقم {index}"
    entry = _require_object(raw, label)
    required = (
        "global_code",
        "name_ar",
        "manufacturer_code",
        "trade_status",
        "units",
    )
    optional = (
        "name_en",
        "scientific_name",
        "form",
        "strength",
        "route",
        "pack_size",
        "atc_code",
        "registration_no",
        "storage_conditions",
        "is_prescription",
        "base_unit_name",
        "ingredients",
    )
    _check_keys(entry, label=label, required=required, optional=optional)
    global_code = _text(entry["global_code"], "الكود العالمي للدواء", required=True, max_length=80)
    if global_code in seen_global_codes:
        raise _fail(f"الكود العالمي للدواء مكرر داخل الحزمة: {global_code}")
    seen_global_codes.add(global_code)
    name_ar = _text(entry["name_ar"], "الاسم العربي للدواء", required=True)
    trade_status = _trade_status(entry["trade_status"], f"حالة التداول للدواء {global_code}")
    manufacturer_code = _text(
        entry["manufacturer_code"], "كود الشركة المصنّعة", required=True, max_length=80
    )
    if manufacturer_code not in manufacturer_codes:
        raise _fail(f"الدواء {global_code} يشير إلى شركة غير موجودة في الحزمة: {manufacturer_code}")
    base_unit_name = _text(entry.get("base_unit_name", "قرص"), "اسم الوحدة الأساسية", max_length=40)

    units_raw = entry["units"]
    if not isinstance(units_raw, list):
        raise _fail(f"{label}: الوحدات يجب أن تكون قائمة")
    if not units_raw:
        raise _fail(f"{label}: يجب أن تحتوي على وحدة واحدة على الأقل")
    if len(units_raw) > MAX_UNITS_PER_DRUG:
        raise _fail(f"{label}: عدد الوحدات أكبر من الحد المسموح")
    units: list[CatalogUnit] = []
    seen_unit_names: set[str] = set()
    default_sale_count = 0
    default_purchase_count = 0
    for unit_index, raw_unit in enumerate(units_raw, start=1):
        unit_entry = _require_object(raw_unit, f"{label}: الوحدة رقم {unit_index}")
        _check_keys(
            unit_entry,
            label=f"{label}: الوحدة رقم {unit_index}",
            required=("name_ar", "factor_to_base", "retail_price"),
            optional=("is_default_sale", "is_default_purchase", "barcodes"),
        )
        unit_name = _text(unit_entry["name_ar"], "اسم الوحدة", required=True, max_length=60)
        if unit_name in seen_unit_names:
            raise _fail(f"{label}: اسم الوحدة مكرر: {unit_name}")
        seen_unit_names.add(unit_name)
        factor = _quantity(unit_entry["factor_to_base"], "معامل التحويل")
        if factor <= Quantity.zero():
            raise _fail(f"{label}: معامل التحويل للوحدة {unit_name} يجب أن يكون أكبر من صفر")
        price = _money(unit_entry["retail_price"], "سعر البيع")
        if price < Money.zero():
            raise _fail(f"{label}: سعر الوحدة {unit_name} لا يكون سالبًا")
        is_default_sale = _strict_bool(
            unit_entry.get("is_default_sale", False), "وحدة البيع الافتراضية"
        )
        is_default_purchase = _strict_bool(
            unit_entry.get("is_default_purchase", False), "وحدة الشراء الافتراضية"
        )
        default_sale_count += int(is_default_sale)
        default_purchase_count += int(is_default_purchase)
        barcodes = _parse_barcodes(unit_entry.get("barcodes", []), f"باركودات الوحدة {unit_name}")
        for barcode in barcodes:
            if barcode in seen_barcodes:
                raise _fail(f"الباركود مكرر داخل الحزمة: {barcode}")
            seen_barcodes.add(barcode)
        units.append(
            CatalogUnit(
                name_ar=unit_name,
                factor_to_base=factor,
                retail_price=price,
                is_default_sale=is_default_sale,
                is_default_purchase=is_default_purchase,
                barcodes=barcodes,
            )
        )
    if default_sale_count > 1:
        raise _fail(f"{label}: أكثر من وحدة واحدة محددة كوحدة بيع افتراضية")
    if default_purchase_count > 1:
        raise _fail(f"{label}: أكثر من وحدة واحدة محددة كوحدة شراء افتراضية")
    if default_sale_count == 0:
        first = units[0]
        units[0] = CatalogUnit(
            name_ar=first.name_ar,
            factor_to_base=first.factor_to_base,
            retail_price=first.retail_price,
            is_default_sale=True,
            is_default_purchase=first.is_default_purchase,
            barcodes=first.barcodes,
        )
    if default_purchase_count == 0:
        first = units[0]
        units[0] = CatalogUnit(
            name_ar=first.name_ar,
            factor_to_base=first.factor_to_base,
            retail_price=first.retail_price,
            is_default_sale=first.is_default_sale,
            is_default_purchase=True,
            barcodes=first.barcodes,
        )

    ingredients_raw = entry.get("ingredients", [])
    if ingredients_raw is None:
        ingredients_raw = []
    if not isinstance(ingredients_raw, list):
        raise _fail(f"{label}: المواد الفعالة يجب أن تكون قائمة")
    if len(ingredients_raw) > MAX_INGREDIENTS_PER_DRUG:
        raise _fail(f"{label}: عدد المواد الفعالة أكبر من الحد المسموح")
    ingredients: list[CatalogIngredient] = []
    seen_ingredients: set[tuple[str, str]] = set()
    for ingredient_index, raw_ingredient in enumerate(ingredients_raw, start=1):
        ingredient_entry = _require_object(
            raw_ingredient, f"{label}: المادة الفعالة رقم {ingredient_index}"
        )
        _check_keys(
            ingredient_entry,
            label=f"{label}: المادة الفعالة رقم {ingredient_index}",
            required=("name", "strength"),
        )
        name = _text(ingredient_entry["name"], "اسم المادة الفعالة", required=True, max_length=160)
        strength_text = ingredient_entry["strength"]
        if not isinstance(strength_text, str) or not strength_text.strip():
            raise _fail(f"{label}: تركيز المادة الفعالة {name} يجب أن يكون نصًا")
        try:
            strength = parse_strength(strength_text)
        except DrugDataError as exc:
            raise _fail(f"{label}: تركيز المادة الفعالة {name} غير صالح: {exc}") from exc
        key = (normalize_ingredient(name), strength.text())
        if key in seen_ingredients:
            raise _fail(f"{label}: المادة الفعالة مكررة بنفس التركيز: {name}")
        seen_ingredients.add(key)
        ingredients.append(CatalogIngredient(name=name, strength=strength))

    return CatalogDrug(
        global_code=global_code,
        name_ar=name_ar,
        name_en=_text(entry.get("name_en", ""), "الاسم الإنجليزي للدواء"),
        scientific_name=_text(entry.get("scientific_name", ""), "الاسم العلمي للدواء"),
        form=_text(entry.get("form", ""), "الشكل الصيدلاني", max_length=80),
        strength=_text(entry.get("strength", ""), "التركيز", max_length=80),
        route=_text(entry.get("route", ""), "طريق الإعطاء", max_length=40),
        pack_size=_text(entry.get("pack_size", ""), "حجم العبوة", max_length=80),
        atc_code=_text(entry.get("atc_code", ""), "كود ATC", max_length=16).upper(),
        registration_no=_text(entry.get("registration_no", ""), "رقم التسجيل", max_length=80),
        storage_conditions=_text(
            entry.get("storage_conditions", ""), "ظروف التخزين", max_length=120
        ),
        is_prescription=_strict_bool(entry.get("is_prescription", False), "هل الدواء بوصفة طبية"),
        trade_status=trade_status,
        manufacturer_code=manufacturer_code,
        base_unit_name=base_unit_name,
        units=tuple(units),
        ingredients=tuple(ingredients),
    )


def build_envelope(
    package: CatalogPackage,
    *,
    key_id: str,
    signature_hex: str,
) -> dict[str, str | dict[str, Any]]:
    """Assemble the canonical envelope dictionary for a signed package."""
    if not isinstance(key_id, str) or not key_id.strip():
        raise _fail("معرّف مفتاح التوقيع مطلوب")
    signature = signature_hex.strip().lower()
    if len(signature) != 128 or any(ch not in "0123456789abcdef" for ch in signature):
        raise _fail("توقيع الحزمة يجب أن يكون 64 بايت بصيغة hex")
    payload = package_to_payload(package)
    return {
        "format": PACKAGE_FORMAT,
        "key_id": key_id.strip(),
        "payload": payload,
        "signature": signature,
    }


def load_envelope(data: bytes | str) -> dict[str, Any]:
    """Decode an envelope JSON document, rejecting duplicate keys and non-UTF-8."""
    if isinstance(data, bytes):
        if len(data) > MAX_PACKAGE_BYTES:
            raise _fail("حجم ملف الحزمة أكبر من الحد المسموح")
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise _fail("ملف الحزمة ليس UTF-8 صالحًا") from exc
    elif isinstance(data, str):
        text = data
    else:
        raise _fail("بيانات الحزمة يجب أن تكون نصًا أو بايتات")
    try:
        parsed = json.loads(text, object_pairs_hook=_no_duplicate_keys)
    except CatalogPackageError:
        raise
    except json.JSONDecodeError as exc:
        raise _fail(f"ملف الحزمة ليس JSON صالحًا: {exc.msg}") from exc
    raw = _require_object(parsed, "غلاف الحزمة")
    _check_keys(
        raw,
        label="غلاف الحزمة",
        required=("format", "key_id", "payload", "signature"),
    )
    if raw["format"] != PACKAGE_FORMAT:
        raise _fail(f"صيغة الحزمة غير مدعومة: {raw['format']!r}")
    key_id = raw["key_id"]
    if not isinstance(key_id, str) or not key_id.strip():
        raise _fail("معرّف مفتاح التوقيع في الحزمة غير صالح")
    signature = raw["signature"]
    if not isinstance(signature, str):
        raise _fail("توقيع الحزمة يجب أن يكون نصًا")
    signature = signature.strip().lower()
    if len(signature) != 128 or any(ch not in "0123456789abcdef" for ch in signature):
        raise _fail("توقيع الحزمة يجب أن يكون 64 بايت بصيغة hex")
    if not isinstance(raw["payload"], dict):
        raise _fail("حمولة الحزمة يجب أن تكون كائن JSON")
    raw["key_id"] = key_id.strip()
    raw["signature"] = signature
    return raw


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise _fail(f"مفتاح JSON مكرر: {key}")
        result[key] = value
    return result


__all__ = [
    "CATALOG_PACKAGE_SCHEMA_VERSION",
    "MAX_PACKAGE_BYTES",
    "PACKAGE_EXTENSION",
    "PACKAGE_FORMAT",
    "TRADE_STATUS_LABELS",
    "CatalogDrug",
    "CatalogIngredient",
    "CatalogManufacturer",
    "CatalogPackage",
    "CatalogPackageDrug",
    "CatalogPackageError",
    "CatalogPackageIngredient",
    "CatalogPackageManufacturer",
    "CatalogPackageUnit",
    "CatalogUnit",
    "PackageDrug",
    "PackageIngredient",
    "PackageManufacturer",
    "PackageUnit",
    "SignedCatalogPackage",
    "TradeStatus",
    "build_envelope",
    "canonical_json_bytes",
    "canonical_json_text",
    "load_envelope",
    "package_signing_message",
    "package_to_payload",
    "parse_package_payload",
    "trade_status_label",
]
