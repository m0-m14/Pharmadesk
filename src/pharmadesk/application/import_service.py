"""Staged Excel/CSV product import following ADR-0012.

Stage first (nothing touches the catalogue), show row-level Arabic errors, then
commit valid rows in batches.  Re-importing the same committed file is rejected;
re-staging the same pending file returns the existing preview instead of
duplicating staging rows.
"""

from __future__ import annotations

import csv
import hashlib
import json
from collections.abc import Iterator, Sequence
from dataclasses import asdict, dataclass
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import cast

from openpyxl import load_workbook
from sqlalchemy import select
from sqlalchemy.orm import Session

from pharmadesk.application.audit import write_audit
from pharmadesk.application.clock_guard import ClockGuard
from pharmadesk.application.dto import ImportPreview, ImportRowResult
from pharmadesk.application.errors import ConflictError, NotFoundError, ValidationError
from pharmadesk.application.ids import new_uid
from pharmadesk.application.permissions import IMPORT_COMMIT, Actor, require
from pharmadesk.application.stock_ops import apply_stock_delta
from pharmadesk.application.unit_inference import (
    STRIP_UNIT,
    TABLET_UNIT,
    suggest_sub_unit_count,
)
from pharmadesk.application.unit_pricing import derive_sub_unit
from pharmadesk.domain.barcode import BarcodeError, parse_barcode
from pharmadesk.domain.clock import Clock, SystemClock
from pharmadesk.domain.drug import (
    DrugDataError,
    ingredient_list_text,
    normalize_ingredient,
    parse_ingredient_list,
)
from pharmadesk.domain.errors import DomainError
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.domain.text import (
    compact_text,
    normalize_digits,
    parse_date_text,
    parse_decimal,
)
from pharmadesk.infrastructure.persistence.models import (
    Barcode,
    Batch,
    Category,
    ImportJob,
    ImportJobRow,
    Manufacturer,
    Product,
    ProductIngredient,
    ProductUnit,
)
from pharmadesk.infrastructure.persistence.session import Database, utc_now_iso

MAX_ROWS = 20_000
BATCH_SIZE = 200
TEMPLATE_VERSION = "products_v1"
CONFLICT_POLICIES = ("skip", "update_safe_fields", "fail")

HEADER_ALIASES: dict[str, frozenset[str]] = {
    "name_ar": frozenset(
        {"الاسم العربي", "الاسم", "اسم الصنف", "اسم الدواء", "name_ar", "arabic_name"}
    ),
    "name_en": frozenset({"الاسم الانجليزي", "الاسم الإنجليزي", "name_en", "english_name"}),
    "scientific_name": frozenset({"الاسم العلمي", "المادة الفعالة", "scientific_name", "generic"}),
    "form": frozenset({"الشكل", "شكل الدواء", "form", "dosage_form"}),
    "strength": frozenset({"التركيز", "strength", "concentration"}),
    "internal_code": frozenset({"الكود الداخلي", "كود الصنف", "internal_code", "code"}),
    "barcode": frozenset({"الباركود", "باركود", "barcode", "ean", "gtin"}),
    "unit_name": frozenset({"الوحدة", "وحدة البيع", "unit", "unit_name"}),
    "retail_price": frozenset({"سعر البيع", "السعر", "سعر الجمهور", "retail_price", "price"}),
    "cost": frozenset({"سعر الشراء", "التكلفة", "cost", "purchase_price"}),
    "min_stock": frozenset({"حد الطلب", "الحد الأدنى", "min_stock", "minimum"}),
    "category": frozenset({"التصنيف", "الفئة", "category", "group"}),
    "manufacturer": frozenset({"الشركة", "المصنع", "manufacturer", "brand"}),
    "opening_qty": frozenset(
        {"الكمية الافتتاحية", "الرصيد الافتتاحي", "opening_qty", "opening_stock"}
    ),
    "batch_no": frozenset({"التشغيلة", "رقم التشغيلة", "batch", "batch_no", "lot"}),
    "expiry_date": frozenset({"تاريخ الصلاحية", "الصلاحية", "expiry", "expiry_date", "exp"}),
    "is_prescription": frozenset({"يستلزم روشتة", "روشتة", "prescription", "is_prescription"}),
    "route": frozenset({"طريق الاستخدام", "الطريق", "route", "administration"}),
    "pack_size": frozenset({"حجم العبوة", "العبوة", "pack_size", "package_size"}),
    "atc_code": frozenset({"atc", "atc_code", "atc code", "رمز atc", "تصنيف atc"}),
    "registration_no": frozenset(
        {"رقم التسجيل", "تسجيل الدواء", "registration_no", "registration"}
    ),
    "storage_conditions": frozenset({"ظروف التخزين", "التخزين", "storage", "storage_conditions"}),
    "ingredients": frozenset(
        {"المواد الفعالة", "المادة الفعالة المهيكلة", "ingredients", "active_ingredients"}
    ),
    "barcodes": frozenset({"باركودات إضافية", "باركودات", "barcodes", "extra_barcodes"}),
    "strips_per_box": frozenset(
        {
            "عدد الشرائط بالعلبة",
            "عدد الشرائط في العلبة",
            "عدد الشرائط للعلبة",
            "عدد شرائط العلبة",
            "الشرائط بالعلبة",
            "شرائط بالعلبة",
            "شرائط العلبة",
            "عدد الشرائط",
            "strips_per_box",
            "strips per box",
            "strips_count",
            "strip_count",
            "strip count",
        }
    ),
    "tablets_per_box": frozenset(
        {
            "عدد الأقراص بالعلبة",
            "عدد الاقراص بالعلبة",
            "عدد الأقراص في العلبة",
            "عدد الاقراص في العلبة",
            "عدد الأقراص للعلبة",
            "عدد الاقراص للعلبة",
            "عدد أقراص العلبة",
            "عدد اقراص العلبة",
            "الأقراص بالعلبة",
            "الاقراص بالعلبة",
            "أقراص بالعلبة",
            "اقراص بالعلبة",
            "أقراص العلبة",
            "اقراص العلبة",
            "عدد الأقراص",
            "عدد الاقراص",
            "tablets_per_box",
            "tablets per box",
            "tablets_count",
            "tablet_count",
            "tablet count",
        }
    ),
}

MAX_SUB_UNIT_COUNT = 999

_REQUIRED_HEADERS = ("name_ar",)


@dataclass(frozen=True, slots=True)
class ParsedProduct:
    name_ar: str
    name_en: str = ""
    scientific_name: str = ""
    form: str = ""
    strength: str = ""
    internal_code: str = ""
    barcode: str = ""
    symbology: str = ""
    unit_name: str = "وحدة"
    retail_price: str = "0"
    cost: str = "0"
    min_stock: str = "0"
    category: str = ""
    manufacturer: str = ""
    opening_qty: str = "0"
    batch_no: str = ""
    expiry_date: str = ""
    is_prescription: bool = False
    route: str = ""
    pack_size: str = ""
    atc_code: str = ""
    registration_no: str = ""
    storage_conditions: str = ""
    ingredients: str = ""
    barcodes: tuple[str, ...] = ()
    strips_per_box: int | None = None
    tablets_per_box: int | None = None

    def barcode_values(self) -> tuple[str, ...]:
        """Every barcode in the row, primary first, without duplicates."""
        values: list[str] = []
        for value in (self.barcode, *self.barcodes):
            if value and value not in values:
                values.append(value)
        return tuple(values)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _cell_text(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, (int, float, Decimal)):
        text = str(value)
        return text[:-2] if text.endswith(".0") else text
    return compact_text(str(value))


def _normalize_header(value: object) -> str:
    return compact_text(normalize_digits(_cell_text(value))).strip().lower()


def _scaled_strength(value: Decimal) -> int:
    scaled = value.scaleb(3)
    if scaled != scaled.to_integral_value():
        raise DrugDataError("التركيز يسمح بثلاث منازل عشرية على الأكثر")
    return int(scaled)


def _map_headers(headers: Sequence[object]) -> dict[str, int]:
    mapping: dict[str, int] = {}
    for index, header in enumerate(headers):
        normalized = _normalize_header(header)
        if not normalized:
            continue
        for key, aliases in HEADER_ALIASES.items():
            if normalized in aliases and key not in mapping:
                mapping[key] = index
                break
    if any(key not in mapping for key in _REQUIRED_HEADERS):
        raise ValidationError(
            "الملف لا يحتوي على عمود الاسم العربي المطلوب (الاسم العربي / name_ar)"
        )
    return mapping


def _read_table(path: Path) -> tuple[list[object], list[tuple[int, list[object]]]]:
    suffix = path.suffix.lower()
    if suffix == ".xlsx":
        workbook = load_workbook(filename=path, read_only=True, data_only=True)
        try:
            sheet = workbook.active
            if sheet is None:
                raise ValidationError("ملف Excel لا يحتوي على ورقة عمل")
            rows = sheet.iter_rows(values_only=True)
            try:
                headers = list(next(rows))
            except StopIteration as exc:
                raise ValidationError("ملف Excel فارغ") from exc
            data = [
                (index, list(row))
                for index, row in enumerate(rows, start=2)
                if any(cell not in (None, "") for cell in row)
            ]
            return headers, data
        finally:
            workbook.close()
    if suffix == ".csv":
        for encoding in ("utf-8-sig", "cp1256", "utf-8"):
            try:
                with path.open("r", encoding=encoding, newline="") as handle:
                    reader = csv.reader(handle)
                    try:
                        headers = list(next(reader))
                    except StopIteration as exc:
                        raise ValidationError("ملف CSV فارغ") from exc
                    data = [
                        (index, list(row))
                        for index, row in enumerate(reader, start=2)
                        if any(str(cell).strip() for cell in row)
                    ]
                return headers, data
            except UnicodeDecodeError:
                continue
        raise ValidationError("تعذر قراءة ملف CSV؛ استخدم ترميز UTF-8")
    raise ValidationError("صيغة الملف غير مدعومة؛ المسموح .xlsx أو .csv")


def _parse_sub_unit_count(raw: object, label: str) -> tuple[int | None, str]:
    text = normalize_digits(_cell_text(raw)).strip()
    if not text:
        return None, ""
    try:
        value = parse_decimal(text)
    except DomainError:
        return None, f"{label} غير صالح"
    if value != value.to_integral_value():
        return None, f"{label} يجب أن يكون عددًا صحيحًا"
    count = int(value)
    if count < 2:
        return None, f"{label} يجب أن يكون 2 على الأقل"
    if count > MAX_SUB_UNIT_COUNT:
        return None, f"{label} أكبر من الحد المسموح ({MAX_SUB_UNIT_COUNT})"
    return count, ""


def _parse_row(
    values: list[object], mapping: dict[str, int]
) -> tuple[ParsedProduct | None, str, str]:
    def raw(key: str) -> object:
        index = mapping.get(key)
        if index is None or index >= len(values):
            return None
        return values[index]

    name_ar = compact_text(_cell_text(raw("name_ar")))
    if not name_ar:
        return None, "missing_name", "اسم الصنف العربي مطلوب"

    barcode_text = _cell_text(raw("barcode")).strip()
    symbology = ""
    if barcode_text:
        try:
            parsed_barcode = parse_barcode(barcode_text)
        except BarcodeError as exc:
            return None, "bad_barcode", str(exc)
        barcode_text = parsed_barcode.value
        symbology = parsed_barcode.symbology.value

    extra_barcodes: list[str] = []
    for piece in _cell_text(raw("barcodes")).replace("\u060c", ";").replace(",", ";").split(";"):
        candidate = piece.strip()
        if not candidate:
            continue
        try:
            parsed_extra = parse_barcode(candidate)
        except BarcodeError as exc:
            return None, "bad_barcode", f"باركود إضافي غير صالح: {exc}"
        if parsed_extra.value != barcode_text and parsed_extra.value not in extra_barcodes:
            extra_barcodes.append(parsed_extra.value)

    ingredients_text = compact_text(_cell_text(raw("ingredients")))
    if ingredients_text:
        try:
            ingredient_specs = parse_ingredient_list(ingredients_text)
        except DrugDataError as exc:
            return None, "bad_ingredients", f"المواد الفعالة غير صالحة: {exc}"
        ingredients_text = ingredient_list_text(ingredient_specs)

    try:
        retail_price = Money(parse_decimal(_cell_text(raw("retail_price")) or "0"))
    except DomainError as exc:
        return None, "bad_price", f"سعر البيع غير صالح: {exc}"
    if retail_price < Money.zero():
        return None, "bad_price", "سعر البيع لا يكون سالبًا"
    try:
        cost = Money(parse_decimal(_cell_text(raw("cost")) or "0"))
    except DomainError as exc:
        return None, "bad_cost", f"سعر الشراء غير صالح: {exc}"
    if cost < Money.zero():
        return None, "bad_cost", "سعر الشراء لا يكون سالبًا"
    try:
        min_stock = Quantity(parse_decimal(_cell_text(raw("min_stock")) or "0"))
    except DomainError as exc:
        return None, "bad_min_stock", f"حد الطلب غير صالح: {exc}"
    if min_stock < Quantity.zero():
        return None, "bad_min_stock", "حد الطلب لا يكون سالبًا"
    try:
        opening_qty = Quantity(parse_decimal(_cell_text(raw("opening_qty")) or "0"))
    except DomainError as exc:
        return None, "bad_opening_qty", f"الكمية الافتتاحية غير صالحة: {exc}"
    if opening_qty < Quantity.zero():
        return None, "bad_opening_qty", "الكمية الافتتاحية لا تكون سالبة"

    batch_no = compact_text(_cell_text(raw("batch_no")))
    expiry_text = _cell_text(raw("expiry_date")).strip()
    expiry_iso = ""
    if expiry_text:
        try:
            expiry_iso = parse_date_text(expiry_text).isoformat()
        except ValueError as exc:
            return None, "bad_expiry", str(exc)
    if opening_qty > Quantity.zero():
        if not batch_no:
            return None, "missing_batch", "الكمية الافتتاحية تتطلب رقم تشغيلة"
        if not expiry_iso:
            return None, "missing_expiry", "الكمية الافتتاحية تتطلب تاريخ صلاحية"

    strips_per_box, strips_error = _parse_sub_unit_count(
        raw("strips_per_box"), "عدد الشرائط بالعلبة"
    )
    if strips_error:
        return None, "bad_sub_unit_count", strips_error
    tablets_per_box, tablets_error = _parse_sub_unit_count(
        raw("tablets_per_box"), "عدد الأقراص بالعلبة"
    )
    if tablets_error:
        return None, "bad_sub_unit_count", tablets_error
    pack_size_text = compact_text(_cell_text(raw("pack_size")))
    # An explicit package size such as "3 شرائط" or "20 قرصًا" is structured
    # data from the sheet, unlike a product name, and may be saved directly.
    if pack_size_text:
        if strips_per_box is None:
            pack_hint = suggest_sub_unit_count(STRIP_UNIT, pack_size_text)
            if pack_hint is not None and pack_hint <= MAX_SUB_UNIT_COUNT:
                strips_per_box = pack_hint
        if tablets_per_box is None:
            pack_hint = suggest_sub_unit_count(TABLET_UNIT, pack_size_text)
            if pack_hint is not None and pack_hint <= MAX_SUB_UNIT_COUNT:
                tablets_per_box = pack_hint

    flag_text = _normalize_header(raw("is_prescription"))
    return (
        ParsedProduct(
            name_ar=name_ar,
            name_en=compact_text(_cell_text(raw("name_en"))),
            scientific_name=compact_text(_cell_text(raw("scientific_name"))),
            form=compact_text(_cell_text(raw("form"))),
            strength=compact_text(_cell_text(raw("strength"))),
            internal_code=compact_text(_cell_text(raw("internal_code"))),
            barcode=barcode_text,
            symbology=symbology,
            unit_name=compact_text(_cell_text(raw("unit_name"))) or "وحدة",
            retail_price=str(retail_price),
            cost=str(cost),
            min_stock=str(min_stock),
            category=compact_text(_cell_text(raw("category"))),
            manufacturer=compact_text(_cell_text(raw("manufacturer"))),
            opening_qty=str(opening_qty),
            batch_no=batch_no,
            expiry_date=expiry_iso,
            is_prescription=flag_text in {"1", "true", "نعم", "yes", "y", "on"},
            route=compact_text(_cell_text(raw("route"))),
            pack_size=pack_size_text,
            atc_code=compact_text(_cell_text(raw("atc_code"))).upper(),
            registration_no=compact_text(_cell_text(raw("registration_no"))),
            storage_conditions=compact_text(_cell_text(raw("storage_conditions"))),
            ingredients=ingredients_text,
            barcodes=tuple(extra_barcodes),
            strips_per_box=strips_per_box,
            tablets_per_box=tablets_per_box,
        ),
        "",
        "",
    )


def _parsed_from_dict(data: dict[str, object]) -> ParsedProduct:
    def text(key: str) -> str:
        return str(data.get(key, "") or "")

    return ParsedProduct(
        name_ar=text("name_ar"),
        name_en=text("name_en"),
        scientific_name=text("scientific_name"),
        form=text("form"),
        strength=text("strength"),
        internal_code=text("internal_code"),
        barcode=text("barcode"),
        symbology=text("symbology"),
        unit_name=text("unit_name") or "وحدة",
        retail_price=text("retail_price") or "0",
        cost=text("cost") or "0",
        min_stock=text("min_stock") or "0",
        category=text("category"),
        manufacturer=text("manufacturer"),
        opening_qty=text("opening_qty") or "0",
        batch_no=text("batch_no"),
        expiry_date=text("expiry_date"),
        is_prescription=bool(data.get("is_prescription", False)),
        route=text("route"),
        pack_size=text("pack_size"),
        atc_code=text("atc_code"),
        registration_no=text("registration_no"),
        storage_conditions=text("storage_conditions"),
        ingredients=text("ingredients"),
        barcodes=tuple(
            str(item) for item in cast(list[object], data.get("barcodes") or []) if str(item)
        ),
        strips_per_box=_optional_positive_int(data.get("strips_per_box")),
        tablets_per_box=_optional_positive_int(data.get("tablets_per_box")),
    )


def _optional_positive_int(value: object) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    text = str(value).strip()
    if not text:
        return None
    try:
        return int(text)
    except ValueError:
        return None


def _chunks[T](items: Sequence[T], size: int) -> Iterator[Sequence[T]]:
    for start in range(0, len(items), size):
        yield items[start : start + size]


class ImportService:
    def __init__(
        self,
        db: Database,
        clock: Clock | None = None,
        *,
        clock_guard: ClockGuard | None = None,
    ) -> None:
        self._db = db
        self._clock = clock or SystemClock()
        self._clock_guard = clock_guard

    def _check_clock(self, session: Session, actor: Actor, operation: str) -> None:
        if self._clock_guard is not None:
            self._clock_guard.check(session, actor=actor, operation=operation)

    # ------------------------------------------------------------------ stage
    def stage(
        self,
        actor: Actor,
        file_path: Path | str,
        *,
        conflict_policy: str = "skip",
    ) -> ImportPreview:
        require(actor, IMPORT_COMMIT)
        if conflict_policy not in CONFLICT_POLICIES:
            raise ValidationError("سياسة التعارض غير معروفة")
        path = Path(file_path)
        if not path.exists() or not path.is_file():
            raise ValidationError("الملف المحدد غير موجود")
        checksum = _sha256(path)
        with self._db.read() as session:
            existing_job = session.scalar(
                select(ImportJob).where(ImportJob.file_sha256 == checksum)
            )
            if existing_job is not None:
                if existing_job.status == "committed":
                    raise ConflictError(
                        "هذا الملف سبق استيراده واعتماده. "
                        "لإعادة الاستيراد عدّل الملف أو استخدم ملفًا مختلفًا."
                    )
                return self._preview(session, existing_job)

        headers, rows = _read_table(path)
        if not rows:
            raise ValidationError("الملف لا يحتوي على صفوف بيانات")
        if len(rows) > MAX_ROWS:
            raise ValidationError(f"عدد الصفوف أكبر من الحد المسموح ({MAX_ROWS})")
        mapping = _map_headers(headers)

        parsed_rows: list[tuple[int, ParsedProduct | None, str, str]] = []
        barcode_counts: dict[str, int] = {}
        code_counts: dict[str, int] = {}
        for row_no, values in rows:
            parsed, error_code, message = _parse_row(values, mapping)
            parsed_rows.append((row_no, parsed, error_code, message))
            if parsed is not None:
                for code in parsed.barcode_values():
                    barcode_counts[code] = barcode_counts.get(code, 0) + 1
                if parsed.internal_code:
                    code_counts[parsed.internal_code] = code_counts.get(parsed.internal_code, 0) + 1

        existing_barcodes = self._existing_barcodes(
            [
                code
                for _, item, _, _ in parsed_rows
                if item is not None
                for code in item.barcode_values()
            ]
        )
        existing_codes = self._existing_codes(
            [item.internal_code for _, item, _, _ in parsed_rows if item and item.internal_code]
        )
        existing_names = self._existing_names(
            [item.name_ar for _, item, _, _ in parsed_rows if item]
        )

        results: list[ImportRowResult] = []
        staged: list[tuple[int, ParsedProduct | None, str, str]] = []
        for row_no, parsed, error_code, message in parsed_rows:
            status = "valid"
            if parsed is None:
                status = "error"
            elif any(barcode_counts.get(code, 0) > 1 for code in parsed.barcode_values()):
                status = "error"
                error_code = "duplicate_barcode_in_file"
                repeated = next(
                    code for code in parsed.barcode_values() if barcode_counts.get(code, 0) > 1
                )
                message = f"الباركود {repeated} مكرر داخل الملف ({barcode_counts[repeated]} مرات)"
            elif parsed.internal_code and code_counts.get(parsed.internal_code, 0) > 1:
                status = "error"
                error_code = "duplicate_code_in_file"
                message = f"الكود الداخلي {parsed.internal_code} مكرر داخل الملف"
            elif any(code in existing_barcodes for code in parsed.barcode_values()):
                status = "duplicate"
                repeated = next(
                    code for code in parsed.barcode_values() if code in existing_barcodes
                )
                message = f"الباركود مسجل بالفعل للصنف: {existing_barcodes[repeated]}"
            elif parsed.internal_code and parsed.internal_code in existing_codes:
                status = "duplicate"
                message = f"الكود الداخلي مسجل بالفعل للصنف: {existing_codes[parsed.internal_code]}"
            elif parsed.name_ar in existing_names:
                status = "duplicate"
                message = f"يوجد صنف بنفس الاسم: {existing_names[parsed.name_ar]}"
            if status == "duplicate" and conflict_policy == "fail":
                status = "error"
                error_code = "conflict"
                message = message + " (سياسة التعارض: رفض)"

            display_name = (
                parsed.name_ar
                if parsed is not None
                else self._raw_value(rows, row_no, mapping.get("name_ar"))
            )
            results.append(
                ImportRowResult(
                    row_no=row_no,
                    status=status,
                    name_ar=display_name,
                    barcode=parsed.barcode if parsed is not None else "",
                    message=message,
                )
            )
            staged.append((row_no, parsed, error_code, message))

        counts = {
            "valid": sum(1 for item in results if item.status == "valid"),
            "error": sum(1 for item in results if item.status == "error"),
            "duplicate": sum(1 for item in results if item.status == "duplicate"),
        }
        with self._db.transaction() as session:
            job = ImportJob(
                uid=new_uid(),
                file_name=path.name,
                file_sha256=checksum,
                template_version=TEMPLATE_VERSION,
                mode="dry_run",
                status="staged",
                conflict_policy=conflict_policy,
                totals_json=json.dumps(counts, ensure_ascii=False),
                created_by=actor.user_id,
                started_at=utc_now_iso(),
                summary_json=json.dumps(counts, ensure_ascii=False),
            )
            session.add(job)
            session.flush()
            for index, (row_no, parsed, error_code, message) in enumerate(staged):
                payload = {
                    "parsed": asdict(parsed) if parsed is not None else {},
                    "error_code": error_code,
                }
                session.add(
                    ImportJobRow(
                        job_id=job.id,
                        row_no=row_no,
                        raw_json=json.dumps(payload, ensure_ascii=False),
                        status=results[index].status,
                        error_code=error_code,
                        error_message_ar=message,
                    )
                )
            write_audit(
                session,
                actor=actor,
                action="import.stage",
                entity_type="import_job",
                entity_uid=job.uid,
                after={"file": path.name, **counts},
                reason="مرحلة معاينة استيراد",
            )
            return self._preview(session, job)

    # ---------------------------------------------------------------- preview
    def preview(self, job_id: int, *, actor: Actor) -> ImportPreview:
        require(actor, IMPORT_COMMIT)
        with self._db.read() as session:
            job = session.get(ImportJob, job_id)
            if job is None:
                raise NotFoundError("مهمة الاستيراد غير موجودة")
            return self._preview(session, job)

    def list_jobs(self, *, actor: Actor, limit: int = 50) -> list[tuple[int, str, str, str, str]]:
        require(actor, IMPORT_COMMIT)
        with self._db.read() as session:
            jobs = session.scalars(
                select(ImportJob).order_by(ImportJob.id.desc()).limit(limit)
            ).all()
            return [
                (job.id, job.file_name, job.status, job.started_at, job.totals_json) for job in jobs
            ]

    # ----------------------------------------------------------------- commit
    def commit(self, actor: Actor, job_id: int) -> ImportPreview:
        require(actor, IMPORT_COMMIT)
        with self._db.read() as session:
            job = session.get(ImportJob, job_id)
            if job is None:
                raise NotFoundError("مهمة الاستيراد غير موجودة")
            if job.status == "committed":
                return self._preview(session, job)
            policy = job.conflict_policy
            row_ids = list(
                session.scalars(
                    select(ImportJobRow.id)
                    .where(
                        ImportJobRow.job_id == job_id,
                        ImportJobRow.action_taken == "",
                    )
                    .order_by(ImportJobRow.row_no)
                ).all()
            )
        created = updated = skipped = failed = 0
        for chunk in _chunks(row_ids, BATCH_SIZE):
            with self._db.transaction() as session:
                self._check_clock(session, actor, "import.commit")
                for row_id in chunk:
                    row = session.get(ImportJobRow, row_id)
                    if row is None or row.action_taken:
                        continue
                    parsed = self._parsed_payload(json.loads(row.raw_json))
                    if parsed is None:
                        row.action_taken = "error"
                        failed += 1
                        continue
                    if row.status == "duplicate":
                        if policy == "skip":
                            row.action_taken = "skipped"
                            skipped += 1
                            continue
                        if policy == "update_safe_fields":
                            existing = self._find_existing(session, parsed)
                            if existing is None:
                                row.action_taken = "error"
                                row.error_message_ar = "تعذر العثور على السجل الموجود للتحديث"
                                failed += 1
                                continue
                            self._update_safe_fields(session, actor, existing, parsed)
                            row.action_taken = "updated"
                            row.created_product_id = existing.id
                            updated += 1
                            continue
                        row.action_taken = "error"
                        failed += 1
                        continue
                    if row.status != "valid":
                        row.action_taken = "error" if row.status == "error" else "skipped"
                        failed += 1 if row.status == "error" else 0
                        skipped += 1 if row.status != "error" else 0
                        continue
                    existing = self._find_existing(session, parsed)
                    if existing is not None:
                        if policy == "skip":
                            row.action_taken = "skipped"
                            skipped += 1
                            continue
                        if policy == "update_safe_fields":
                            self._update_safe_fields(session, actor, existing, parsed)
                            row.action_taken = "updated"
                            row.created_product_id = existing.id
                            updated += 1
                            continue
                        row.action_taken = "error"
                        row.error_message_ar = "الصنف موجود بالفعل (سياسة التعارض: رفض)"
                        failed += 1
                        continue
                    product_id = self._create_product(session, actor, job, parsed)
                    row.action_taken = "created"
                    row.created_product_id = product_id
                    created += 1
        summary = {"created": created, "updated": updated, "skipped": skipped, "failed": failed}
        with self._db.transaction() as session:
            job = session.get(ImportJob, job_id)
            if job is None:
                raise NotFoundError("مهمة الاستيراد غير موجودة")
            job.status = "committed"
            job.finished_at = utc_now_iso()
            job.summary_json = json.dumps(summary, ensure_ascii=False)
            write_audit(
                session,
                actor=actor,
                action="import.commit",
                entity_type="import_job",
                entity_uid=job.uid,
                after=summary,
                reason=f"اعتماد استيراد الملف {job.file_name}",
            )
            result = self._preview(session, job)
        return ImportPreview(
            job_id=result.job_id,
            file_name=result.file_name,
            rows=result.rows,
            valid_count=result.valid_count,
            error_count=result.error_count,
            duplicate_count=result.duplicate_count,
            created_count=created,
        )

    # ---------------------------------------------------------- error export
    def export_error_report(self, actor: Actor, job_id: int, target: Path | str) -> Path:
        require(actor, IMPORT_COMMIT)
        path = Path(target)
        if path.suffix.lower() != ".csv":
            raise ValidationError("تقرير الأخطاء يُصدَّر بصيغة CSV")
        preview = self.preview(job_id, actor=actor)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(["رقم الصف", "الحالة", "الاسم", "الباركود", "الرسالة"])
            for row in preview.rows:
                if row.status != "valid":
                    writer.writerow([row.row_no, row.status, row.name_ar, row.barcode, row.message])
        return path

    # --------------------------------------------------------------- internal
    @staticmethod
    def _parsed_payload(payload: object) -> ParsedProduct | None:
        if not isinstance(payload, dict):
            return None
        data = payload.get("parsed")
        if not isinstance(data, dict) or not data.get("name_ar"):
            return None
        return _parsed_from_dict(cast(dict[str, object], data))

    def _preview(self, session: Session, job: ImportJob) -> ImportPreview:
        rows = session.scalars(
            select(ImportJobRow).where(ImportJobRow.job_id == job.id).order_by(ImportJobRow.row_no)
        ).all()
        results: list[ImportRowResult] = []
        for row in rows:
            payload = json.loads(row.raw_json)
            parsed = payload.get("parsed") if isinstance(payload, dict) else None
            name_ar = ""
            barcode = ""
            if isinstance(parsed, dict):
                name_ar = str(parsed.get("name_ar", ""))
                barcode = str(parsed.get("barcode", ""))
            results.append(
                ImportRowResult(
                    row_no=row.row_no,
                    status=row.status,
                    name_ar=name_ar,
                    barcode=barcode,
                    message=row.error_message_ar,
                    action=row.action_taken,
                )
            )
        return ImportPreview(
            job_id=job.id,
            file_name=job.file_name,
            rows=tuple(results),
            valid_count=sum(1 for row in results if row.status == "valid"),
            error_count=sum(1 for row in results if row.status == "error"),
            duplicate_count=sum(1 for row in results if row.status == "duplicate"),
        )

    @staticmethod
    def _raw_value(rows: Sequence[tuple[int, list[object]]], row_no: int, index: int | None) -> str:
        if index is None:
            return ""
        for candidate_no, values in rows:
            if candidate_no == row_no:
                return _cell_text(values[index]) if index < len(values) else ""
        return ""

    def _existing_barcodes(self, values: list[str]) -> dict[str, str]:
        result: dict[str, str] = {}
        for chunk in _chunks(sorted(set(values)), 400):
            with self._db.read() as session:
                rows = session.execute(
                    select(Barcode.barcode, Product.name_ar)
                    .join(Product, Product.id == Barcode.product_id)
                    .where(Barcode.barcode.in_(list(chunk)))
                ).all()
                result.update({barcode: name for barcode, name in rows})
        return result

    def _existing_codes(self, values: list[str]) -> dict[str, str]:
        result: dict[str, str] = {}
        for chunk in _chunks(sorted(set(values)), 400):
            with self._db.read() as session:
                rows = session.execute(
                    select(Product.internal_code, Product.name_ar).where(
                        Product.internal_code.in_(list(chunk))
                    )
                ).all()
                result.update({str(code): name for code, name in rows if code})
        return result

    def _existing_names(self, values: list[str]) -> dict[str, str]:
        result: dict[str, str] = {}
        for chunk in _chunks(sorted(set(values)), 400):
            with self._db.read() as session:
                rows = session.execute(
                    select(Product.name_ar).where(Product.name_ar.in_(list(chunk)))
                ).all()
                result.update({name: name for (name,) in rows})
        return result

    @staticmethod
    def _find_existing(session: Session, parsed: ParsedProduct) -> Product | None:
        if parsed.barcode:
            product = session.scalar(
                select(Product)
                .join(Barcode, Barcode.product_id == Product.id)
                .where(Barcode.barcode == parsed.barcode)
            )
            if product is not None:
                return product
        if parsed.internal_code:
            product = session.scalar(
                select(Product).where(Product.internal_code == parsed.internal_code)
            )
            if product is not None:
                return product
        return session.scalar(select(Product).where(Product.name_ar == parsed.name_ar))

    @staticmethod
    def _update_safe_fields(
        session: Session, actor: Actor, product: Product, parsed: ParsedProduct
    ) -> None:
        fields = (
            "name_en",
            "scientific_name",
            "route",
            "pack_size",
            "atc_code",
            "registration_no",
            "storage_conditions",
        )
        before = {field: getattr(product, field) for field in fields}
        if parsed.name_en:
            product.name_en = parsed.name_en
        if parsed.scientific_name:
            product.scientific_name = parsed.scientific_name
        if parsed.form:
            product.form = parsed.form
        if parsed.strength:
            product.strength = parsed.strength
        if parsed.route:
            product.route = parsed.route
        if parsed.pack_size:
            product.pack_size = parsed.pack_size
        if parsed.atc_code:
            product.atc_code = parsed.atc_code
        if parsed.registration_no:
            product.registration_no = parsed.registration_no
        if parsed.storage_conditions:
            product.storage_conditions = parsed.storage_conditions
        if parsed.strips_per_box is not None or parsed.tablets_per_box is not None:
            units = list(
                session.scalars(
                    select(ProductUnit).where(ProductUnit.product_id == product.id)
                ).all()
            )
            reference = next((unit for unit in units if unit.is_default_sale), None)
            if reference is None and units:
                reference = max(
                    units, key=lambda unit: (unit.factor_to_base.amount, -unit.id)
                )
            if reference is not None:
                ImportService._add_explicit_sub_units(session, reference, parsed)
        product.updated_at = utc_now_iso()
        write_audit(
            session,
            actor=actor,
            action="product.import_update",
            entity_type="product",
            entity_uid=product.uid,
            before=before,
            after={field: getattr(product, field) for field in fields},
            reason="تحديث حقول آمنة أثناء استيراد Excel",
        )

    @staticmethod
    def _category_id(session: Session, name: str) -> int | None:
        if not name:
            return None
        category = session.scalar(select(Category).where(Category.name_ar == name))
        if category is None:
            category = Category(name_ar=name, is_active=True)
            session.add(category)
            session.flush()
        return category.id

    @staticmethod
    def _manufacturer_id(session: Session, name: str) -> int | None:
        if not name:
            return None
        manufacturer = session.scalar(select(Manufacturer).where(Manufacturer.name == name))
        if manufacturer is None:
            manufacturer = Manufacturer(name=name, country="", is_active=True)
            session.add(manufacturer)
            session.flush()
        return manufacturer.id

    @staticmethod
    def _add_explicit_sub_units(
        session: Session, reference: ProductUnit, parsed: ParsedProduct
    ) -> None:
        """Create derived strip/tablet units from explicit import columns only."""
        existing_names = set(
            session.scalars(
                select(ProductUnit.name_ar).where(
                    ProductUnit.product_id == reference.product_id
                )
            ).all()
        )
        for unit_name, count in (
            (STRIP_UNIT, parsed.strips_per_box),
            (TABLET_UNIT, parsed.tablets_per_box),
        ):
            if count is None or count < 2:
                continue
            if unit_name in existing_names or unit_name == reference.name_ar:
                continue
            factor, retail_price = derive_sub_unit(
                reference.factor_to_base,
                reference.retail_price,
                count,
            )
            if factor <= Quantity.zero():
                continue
            session.add(
                ProductUnit(
                    product_id=reference.product_id,
                    name_ar=unit_name,
                    factor_to_base=factor,
                    retail_price=retail_price,
                    is_default_sale=False,
                    is_default_purchase=False,
                    catalog_source="local",
                )
            )
            existing_names.add(unit_name)
        session.flush()

    def _create_product(
        self, session: Session, actor: Actor, job: ImportJob, parsed: ParsedProduct
    ) -> int:
        retail_price = Money(parsed.retail_price)
        cost = Money(parsed.cost)
        opening_qty = Quantity(parsed.opening_qty)
        product = Product(
            uid=new_uid(),
            internal_code=parsed.internal_code or None,
            name_ar=parsed.name_ar,
            name_en=parsed.name_en,
            scientific_name=parsed.scientific_name,
            form=parsed.form,
            strength=parsed.strength,
            route=parsed.route,
            pack_size=parsed.pack_size,
            atc_code=parsed.atc_code,
            registration_no=parsed.registration_no,
            storage_conditions=parsed.storage_conditions,
            manufacturer_id=self._manufacturer_id(session, parsed.manufacturer),
            category_id=self._category_id(session, parsed.category),
            base_unit_name=parsed.unit_name,
            is_prescription=parsed.is_prescription,
            min_stock_base=Quantity(parsed.min_stock),
            is_active=True,
            cost_wac=cost,
            retail_price=retail_price,
            on_hand_base=Quantity.zero(),
            import_job_id=job.id,
            created_at=utc_now_iso(),
            updated_at=utc_now_iso(),
        )
        session.add(product)
        session.flush()
        unit = ProductUnit(
            product_id=product.id,
            name_ar=parsed.unit_name,
            factor_to_base=Quantity("1"),
            retail_price=retail_price,
            is_default_sale=True,
            is_default_purchase=True,
        )
        session.add(unit)
        session.flush()
        self._add_explicit_sub_units(session, unit, parsed)
        if parsed.barcode_values():
            for index, code in enumerate(parsed.barcode_values()):
                parsed_code = parse_barcode(code)
                session.add(
                    Barcode(
                        barcode=parsed_code.value,
                        product_id=product.id,
                        unit_id=unit.id,
                        symbology=parsed_code.symbology.value,
                        is_primary=index == 0,
                        created_at=utc_now_iso(),
                    )
                )
        if parsed.ingredients:
            for position, spec in enumerate(parse_ingredient_list(parsed.ingredients)):
                session.add(
                    ProductIngredient(
                        product_id=product.id,
                        name=spec.name,
                        normalized_name=normalize_ingredient(spec.name),
                        strength_value=_scaled_strength(spec.strength.value),
                        strength_unit=spec.strength.unit,
                        per_quantity=(
                            None
                            if spec.strength.per_quantity is None
                            else _scaled_strength(spec.strength.per_quantity)
                        ),
                        per_unit=spec.strength.per_unit,
                        sort_order=position,
                        created_at=utc_now_iso(),
                    )
                )
        if opening_qty > Quantity.zero():
            batch = Batch(
                uid=new_uid(),
                product_id=product.id,
                batch_no=parsed.batch_no,
                expiry_date=parsed.expiry_date or None,
                received_at=utc_now_iso(),
                supplier_id=None,
                unit_cost_base=cost,
                qty_received_base=Quantity.zero(),
                qty_on_hand_base=Quantity.zero(),
                status="active",
                location="",
                created_at=utc_now_iso(),
            )
            session.add(batch)
            session.flush()
            apply_stock_delta(
                session,
                product=product,
                batch=batch,
                delta=opening_qty,
                movement_type="import_opening",
                actor_id=actor.user_id,
                business_date=self._clock.today().isoformat(),
                ref_type="import_job",
                ref_id=job.id,
                reason=f"رصيد افتتاحي من ملف {job.file_name}",
                unit_cost=cost,
            )
        write_audit(
            session,
            actor=actor,
            action="product.import_create",
            entity_type="product",
            entity_uid=product.uid,
            after={"name_ar": product.name_ar, "import_job": job.id},
        )
        return product.id
