"""Convert catalogue spreadsheet rows into validated domain catalogue objects."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Any

from pharmadesk.domain.barcode import BarcodeError, parse_barcode
from pharmadesk.domain.catalog_package import (
    CatalogDrug,
    CatalogIngredient,
    CatalogManufacturer,
    CatalogPackage,
    CatalogPackageError,
    CatalogUnit,
    package_to_payload,
)
from pharmadesk.domain.drug import (
    DrugDataError,
    normalize_ingredient,
    parse_ingredient_list,
)
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.domain.text import compact_text, normalize_numeric_text

from .errors import CatalogBuilderError
from .spreadsheet import SpreadsheetRow

_DECIMAL_RE = re.compile(r"^\d+(?:\.\d+)?$")
_BARCODE_SPLIT_RE = re.compile(r"[;,\n\r|]+")
_INGREDIENT_PIPE_RE = re.compile(r"[|]+")

_TRADE_STATUS_MAP: dict[str, str] = {
    "active": "active",
    "available": "active",
    "نشط": "active",
    "متاح": "active",
    "متاح للتداول": "active",
    "suspended": "suspended",
    "موقوف": "suspended",
    "موقوف مؤقتا": "suspended",
    "موقوف مؤقتًا": "suspended",
    "withdrawn": "withdrawn",
    "مسحوب": "withdrawn",
    "مسحوب من التداول": "withdrawn",
}
_TRUE_VALUES = {"true", "1", "yes", "y", "نعم", "صح"}
_FALSE_VALUES = {"false", "0", "no", "n", "لا", "خطأ"}


@dataclass(frozen=True, slots=True)
class ParsedCatalog:
    manufacturers: tuple[CatalogManufacturer, ...]
    drugs: tuple[CatalogDrug, ...]


@dataclass(frozen=True, slots=True)
class _RawUnit:
    row_number: int
    name_ar: str
    factor_to_base: Quantity
    retail_price: Money
    is_base: bool
    barcodes: tuple[str, ...]


@dataclass
class _DrugBuilder:
    global_code: str
    first_row: int
    name_ar: str = ""
    name_en: str = ""
    trade_status: str = ""
    manufacturer_name: str = ""
    form: str = ""
    strength: str = ""
    ingredients: tuple[CatalogIngredient, ...] | None = None
    units: list[_RawUnit] = field(default_factory=list)
    unit_codes: dict[str, int] = field(default_factory=dict)
    unit_names: dict[str, int] = field(default_factory=dict)


def _row_label(row: SpreadsheetRow, global_code: str) -> str:
    if global_code:
        return f"الصف {row.row_number} (الدواء {global_code})"
    return f"الصف {row.row_number}"


def _parse_trade_status(raw: str, label: str) -> str:
    cleaned = compact_text(raw).lower()
    if not cleaned:
        raise CatalogBuilderError(f"{label}: حالة التداول (trade_status) مطلوبة")
    mapped = _TRADE_STATUS_MAP.get(cleaned)
    if mapped is None:
        raise CatalogBuilderError(
            f"{label}: حالة تداول غير صالحة {raw!r}؛ "
            "استخدم active أو suspended أو withdrawn"
        )
    return mapped


def _parse_bool(raw: str, label: str) -> bool:
    cleaned = normalize_numeric_text(raw).strip().lower()
    if cleaned in _TRUE_VALUES:
        return True
    if cleaned in _FALSE_VALUES:
        return False
    raise CatalogBuilderError(
        f"{label}: قيمة is_base غير صالحة {raw!r}؛ استخدم true أو false"
    )


def _parse_decimal(raw: str, label: str, decimal_type: type[Money] | type[Quantity]) -> Any:
    cleaned = normalize_numeric_text(raw).strip()
    if not cleaned:
        raise CatalogBuilderError(f"{label}: قيمة عشرية مطلوبة")
    if "," in cleaned:
        raise CatalogBuilderError(
            f"{label}: استخدم النقطة كفاصل عشري بدون فواصل آلاف: {raw!r}"
        )
    if not _DECIMAL_RE.match(cleaned):
        raise CatalogBuilderError(
            f"{label}: قيمة عشرية غير صالحة {raw!r}؛ استخدم أرقامًا ونقطة عشرية فقط"
        )
    try:
        return decimal_type(cleaned)
    except Exception as exc:
        raise CatalogBuilderError(f"{label}: قيمة عشرية غير صالحة {raw!r}: {exc}") from exc


def _parse_ingredients(raw: str, label: str) -> tuple[CatalogIngredient, ...]:
    if not raw.strip():
        return ()
    text = _INGREDIENT_PIPE_RE.sub(";", raw)
    try:
        specs = parse_ingredient_list(text)
    except DrugDataError as exc:
        raise CatalogBuilderError(f"{label}: المواد الفعالة غير صالحة: {exc}") from exc
    return tuple(
        CatalogIngredient(name=spec.name, strength=spec.strength) for spec in specs
    )


def _parse_unit_barcodes(
    raw: str,
    *,
    label: str,
    seen_barcodes: dict[str, str],
    unit_name: str,
) -> tuple[str, ...]:
    result: list[str] = []
    for piece in _BARCODE_SPLIT_RE.split(raw or ""):
        cleaned = compact_text(piece)
        if not cleaned:
            continue
        try:
            parsed = parse_barcode(cleaned)
        except BarcodeError as exc:
            raise CatalogBuilderError(f"{label}: باركود غير صالح {cleaned!r}: {exc}") from exc
        value = parsed.value
        previous = seen_barcodes.get(value)
        if previous is not None:
            raise CatalogBuilderError(
                f"{label}: الباركود {value} مكرر؛ سبق استخدامه في {previous}"
            )
        seen_barcodes[value] = f"وحدة «{unit_name}» ({label})"
        result.append(value)
    return tuple(result)


def _merge_required_text(acc: _DrugBuilder, attr: str, raw: str, label: str) -> None:
    cleaned = compact_text(raw)
    current = getattr(acc, attr)
    if not cleaned:
        if not current:
            raise CatalogBuilderError(f"{label}: الحقل {attr} مطلوب")
        return
    if current and current != cleaned:
        raise CatalogBuilderError(
            f"{label}: قيمة {attr} تختلف عن الصف الأول ({acc.first_row}) "
            f"لنفس الكود {acc.global_code}: {cleaned!r} بدلًا من {current!r}"
        )
    if not current:
        setattr(acc, attr, cleaned)


def _merge_optional_text(acc: _DrugBuilder, attr: str, raw: str, label: str) -> None:
    cleaned = compact_text(raw)
    if not cleaned:
        return
    current = getattr(acc, attr)
    if current and current != cleaned:
        raise CatalogBuilderError(
            f"{label}: قيمة {attr} تختلف عن الصف الأول ({acc.first_row}) "
            f"لنفس الكود {acc.global_code}: {cleaned!r} بدلًا من {current!r}"
        )
    if not current:
        setattr(acc, attr, cleaned)


def _merge_trade_status(acc: _DrugBuilder, raw: str, label: str) -> None:
    if not raw.strip():
        if not acc.trade_status:
            raise CatalogBuilderError(f"{label}: حالة التداول (trade_status) مطلوبة")
        return
    parsed = _parse_trade_status(raw, label)
    if acc.trade_status and acc.trade_status != parsed:
        raise CatalogBuilderError(
            f"{label}: حالة التداول تختلف عن الصف الأول ({acc.first_row}) "
            f"لنفس الكود {acc.global_code}: {parsed!r} بدلًا من {acc.trade_status!r}"
        )
    acc.trade_status = parsed


def _merge_ingredients(acc: _DrugBuilder, raw: str, label: str) -> None:
    if not raw.strip():
        return
    parsed = _parse_ingredients(raw, label)
    if acc.ingredients is not None and acc.ingredients != parsed:
        raise CatalogBuilderError(
            f"{label}: المواد الفعالة تختلف عن الصف الأول ({acc.first_row}) "
            f"لنفس الكود {acc.global_code}"
        )
    acc.ingredients = parsed


class _ManufacturerRegistry:
    def __init__(self) -> None:
        self._by_ingredient_key: dict[str, CatalogManufacturer] = {}
        self._code_to_key: dict[str, str] = {}

    def get_or_create(self, name: str, label: str) -> CatalogManufacturer:
        cleaned = compact_text(name)
        key = normalize_ingredient(cleaned)
        if not cleaned or not key:
            raise CatalogBuilderError(f"{label}: اسم الشركة المصنعة مطلوب")
        existing = self._by_ingredient_key.get(key)
        if existing is not None:
            if existing.name != cleaned:
                raise CatalogBuilderError(
                    f"{label}: اسم الشركة «{cleaned}» يطابق اسمًا آخر بكتابة مختلفة "
                    f"«{existing.name}»؛ وحّد كتابة اسم الشركة"
                )
            return existing
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
        code = f"MFR-{digest[:12].upper()}"
        other_key = self._code_to_key.get(code)
        if other_key is not None and other_key != key:
            raise CatalogBuilderError(
                f"{label}: تعذر توليد كود فريد للشركة «{cleaned}» (تعارض نادر في البصمة)"
            )
        manufacturer = CatalogManufacturer(code=code, name=cleaned, country="")
        self._by_ingredient_key[key] = manufacturer
        self._code_to_key[code] = key
        return manufacturer

    def all(self) -> tuple[CatalogManufacturer, ...]:
        return tuple(
            sorted(self._by_ingredient_key.values(), key=lambda item: item.code)
        )


def parse_catalog_rows(rows: list[SpreadsheetRow]) -> ParsedCatalog:
    """Validate spreadsheet rows and build canonical catalogue drugs."""
    if not rows:
        raise CatalogBuilderError("لا توجد صفوف بيانات لتحويلها إلى كتالوج")

    builders: dict[str, _DrugBuilder] = {}
    seen_barcodes: dict[str, str] = {}

    for row in rows:
        values = row.values
        global_code = compact_text(values.get("global_code", ""))
        label = _row_label(row, global_code)
        if not global_code:
            raise CatalogBuilderError(f"الصف {row.row_number}: الكود العالمي (global_code) مطلوب")

        acc = builders.get(global_code)
        if acc is None:
            acc = _DrugBuilder(global_code=global_code, first_row=row.row_number)
            builders[global_code] = acc

        _merge_required_text(acc, "name_ar", values.get("name_ar", ""), label)
        _merge_optional_text(acc, "name_en", values.get("name_en", ""), label)
        _merge_trade_status(acc, values.get("trade_status", ""), label)
        _merge_required_text(acc, "manufacturer_name", values.get("manufacturer", ""), label)
        _merge_optional_text(acc, "form", values.get("form", ""), label)
        _merge_optional_text(acc, "strength", values.get("strength", ""), label)
        _merge_ingredients(acc, values.get("ingredients", ""), label)

        unit_code = compact_text(values.get("unit_code", ""))
        if not unit_code:
            raise CatalogBuilderError(f"{label}: كود الوحدة (unit_code) مطلوب")
        unit_name = compact_text(values.get("unit_name_ar", ""))
        if not unit_name:
            raise CatalogBuilderError(f"{label}: اسم الوحدة (unit_name_ar) مطلوب")

        if unit_code in acc.unit_codes:
            raise CatalogBuilderError(
                f"{label}: كود الوحدة {unit_code!r} مكرر لنفس الدواء "
                f"(سبق في الصف {acc.unit_codes[unit_code]})"
            )
        if unit_name in acc.unit_names:
            raise CatalogBuilderError(
                f"{label}: اسم الوحدة «{unit_name}» مكرر لنفس الدواء "
                f"(سبق في الصف {acc.unit_names[unit_name]})"
            )

        factor = _parse_decimal(
            values.get("factor_to_base", ""),
            f"{label}: معامل التحويل (factor_to_base) للوحدة «{unit_name}»",
            Quantity,
        )
        if factor <= Quantity.zero():
            raise CatalogBuilderError(
                f"{label}: معامل التحويل للوحدة «{unit_name}» يجب أن يكون أكبر من صفر"
            )

        is_base = _parse_bool(
            values.get("is_base", ""),
            f"{label}: الوحدة «{unit_name}»",
        )
        price = _parse_decimal(
            values.get("retail_price", ""),
            f"{label}: سعر البيع (retail_price) للوحدة «{unit_name}»",
            Money,
        )
        if price < Money.zero():
            raise CatalogBuilderError(
                f"{label}: سعر البيع للوحدة «{unit_name}» لا يكون سالبًا"
            )

        barcodes = _parse_unit_barcodes(
            values.get("barcode", ""),
            label=label,
            seen_barcodes=seen_barcodes,
            unit_name=unit_name,
        )

        acc.unit_codes[unit_code] = row.row_number
        acc.unit_names[unit_name] = row.row_number
        acc.units.append(
            _RawUnit(
                row_number=row.row_number,
                name_ar=unit_name,
                factor_to_base=factor,
                retail_price=price,
                is_base=is_base,
                barcodes=barcodes,
            )
        )

    registry = _ManufacturerRegistry()
    drugs: list[CatalogDrug] = []
    for global_code in sorted(builders):
        acc = builders[global_code]
        label = f"الدواء {global_code}"
        base_units = [unit for unit in acc.units if unit.is_base]
        if not base_units:
            raise CatalogBuilderError(
                f"{label}: يجب تحديد وحدة أساسية واحدة بقيمة is_base=true"
            )
        if len(base_units) > 1:
            rows_text = "، ".join(str(unit.row_number) for unit in base_units)
            raise CatalogBuilderError(
                f"{label}: يوجد أكثر من وحدة أساسية (is_base=true) في الصفوف: {rows_text}"
            )
        base_unit = base_units[0]
        if base_unit.factor_to_base != Quantity("1"):
            raise CatalogBuilderError(
                f"{label}: الوحدة الأساسية «{base_unit.name_ar}» يجب أن يكون "
                "معامل التحويل لها 1"
            )

        manufacturer = registry.get_or_create(
            acc.manufacturer_name, f"الدواء {global_code} (الصف {acc.first_row})"
        )

        ordered_units = [
            base_unit,
            *sorted(
                (unit for unit in acc.units if not unit.is_base),
                key=lambda unit: (unit.factor_to_base.to_storage(), unit.name_ar),
            ),
        ]
        units = tuple(
            CatalogUnit(
                name_ar=unit.name_ar,
                factor_to_base=unit.factor_to_base,
                retail_price=unit.retail_price,
                is_default_sale=unit.is_base,
                is_default_purchase=unit.is_base,
                barcodes=unit.barcodes,
            )
            for unit in ordered_units
        )
        drugs.append(
            CatalogDrug(
                global_code=global_code,
                name_ar=acc.name_ar,
                manufacturer_code=manufacturer.code,
                trade_status=acc.trade_status,
                name_en=acc.name_en,
                scientific_name="",
                form=acc.form,
                strength=acc.strength,
                route="",
                pack_size="",
                atc_code="",
                registration_no="",
                storage_conditions="",
                is_prescription=False,
                base_unit_name=base_unit.name_ar,
                units=units,
                ingredients=acc.ingredients or (),
            )
        )

    parsed = ParsedCatalog(manufacturers=registry.all(), drugs=tuple(drugs))
    try:
        package_to_payload(
            CatalogPackage(
                package_id="catalog-validation",
                sequence=1,
                created_at="catalog-validation",
                manufacturers=parsed.manufacturers,
                drugs=parsed.drugs,
            )
        )
    except CatalogPackageError as exc:
        raise CatalogBuilderError(f"بيانات الكتالوج غير صالحة: {exc}") from exc
    return parsed


__all__ = ["ParsedCatalog", "parse_catalog_rows"]
