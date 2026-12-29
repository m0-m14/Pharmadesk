"""Parse and validate opening-balance CSV/XLSX files before posting stock.

The file identifies an existing catalogue product by its barcode or internal
code and supplies the batch number, expiry date, quantity in base units and
unit cost.  Validation is pure with respect to stock: nothing is posted here,
so a preview and the final import use exactly the same row rules.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass, replace
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from openpyxl import load_workbook
from sqlalchemy import select
from sqlalchemy.orm import Session

from pharmadesk.application.errors import ValidationError
from pharmadesk.domain.errors import DomainError
from pharmadesk.domain.formatting import money_text, qty_text
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.domain.text import compact_text, normalize_digits, parse_date_text, parse_decimal
from pharmadesk.infrastructure.persistence.models import Barcode, Batch, Product

MAX_OPENING_ROWS = 20_000

HEADER_ALIASES: dict[str, frozenset[str]] = {
    "identifier": frozenset(
        {
            "المعرف",
            "الكود أو الباركود",
            "الكود / الباركود",
            "الكود/الباركود",
            "كود أو باركود",
            "كود / باركود",
            "كود/باركود",
            "identifier",
            "code_or_barcode",
            "product",
        }
    ),
    "product_code": frozenset(
        {
            "الكود الداخلي",
            "كود الصنف",
            "كود المنتج",
            "الكود",
            "internal_code",
            "product_code",
            "sku",
            "code",
        }
    ),
    "barcode": frozenset({"الباركود", "باركود", "barcode", "ean", "gtin"}),
    "quantity": frozenset(
        {
            "الكمية",
            "الكمية الافتتاحية",
            "الرصيد الافتتاحي",
            "رصيد أول المدة",
            "رصيد اول المدة",
            "opening_qty",
            "opening_stock",
            "quantity",
            "qty",
        }
    ),
    "expiry_date": frozenset(
        {
            "تاريخ الصلاحية",
            "الصلاحية",
            "تاريخ الانتهاء",
            "expiry",
            "expiry_date",
            "expiration",
            "expiration_date",
            "exp",
        }
    ),
    "batch_no": frozenset(
        {"التشغيلة", "رقم التشغيلة", "اللوط", "رقم اللوط", "batch", "batch_no", "lot"}
    ),
    "cost": frozenset(
        {
            "التكلفة",
            "سعر التكلفة",
            "تكلفة الوحدة",
            "سعر الشراء",
            "تكلفة الشراء",
            "cost",
            "unit_cost",
            "cost_price",
            "purchase_price",
        }
    ),
    "note": frozenset({"ملاحظات", "ملاحظة", "السبب", "note", "notes", "reason"}),
}


@dataclass(frozen=True, slots=True)
class OpeningEntry:
    """One validated (or rejected) opening-balance file row."""

    row_no: int
    identifier: str
    product_id: int | None
    product_name: str
    batch_no: str
    expiry_date: str
    quantity: Quantity | None
    unit_cost: Money | None
    qty_text: str
    cost_text: str
    note: str = ""
    error: str = ""


@dataclass(frozen=True, slots=True)
class _RawRow:
    row_no: int
    identifier: str
    product_code: str
    barcode: str
    batch_no: str
    expiry_text: str
    qty_text: str
    cost_text: str
    note: str

    @property
    def tokens(self) -> tuple[str, ...]:
        values: list[str] = []
        for value in (self.barcode, self.product_code, self.identifier):
            if value and value not in values:
                values.append(value)
        return tuple(values)

    @property
    def display_identifier(self) -> str:
        tokens = self.tokens
        return " / ".join(tokens) if tokens else "—"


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


def _normalize_key(value: object) -> str:
    text = compact_text(normalize_digits(_cell_text(value))).strip().lower()
    return text.replace(" / ", "/").replace("/ ", "/").replace(" /", "/")


def _normalize_header(value: object) -> str:
    return _normalize_key(value)


def _clean_identifier(value: object) -> str:
    return normalize_digits(compact_text(_cell_text(value))).strip()


def _map_headers(headers: list[object]) -> dict[str, int]:
    mapping: dict[str, int] = {}
    for index, header in enumerate(headers):
        normalized = _normalize_header(header)
        if not normalized:
            continue
        for key, aliases in HEADER_ALIASES.items():
            if normalized in {_normalize_key(alias) for alias in aliases} and key not in mapping:
                mapping[key] = index
                break
    if not any(key in mapping for key in ("identifier", "product_code", "barcode")):
        raise ValidationError(
            "الملف يجب أن يحتوي على عمود للباركود أو كود الصنف "
            "(الباركود / كود الصنف / الكود)"
        )
    required = (
        ("quantity", "الكمية"),
        ("expiry_date", "تاريخ الصلاحية"),
        ("batch_no", "رقم التشغيلة"),
        ("cost", "التكلفة"),
    )
    for key, label in required:
        if key not in mapping:
            raise ValidationError(f"الملف لا يحتوي على عمود {label} المطلوب")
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


def _raw_value(values: list[object], mapping: dict[str, int], key: str) -> object:
    index = mapping.get(key)
    if index is None or index >= len(values):
        return None
    return values[index]


def parse_opening_rows(path: Path) -> list[_RawRow]:
    """Read the file and return raw rows without touching the database."""
    headers, rows = _read_table(path)
    if not rows:
        raise ValidationError("الملف لا يحتوي على صفوف بيانات")
    if len(rows) > MAX_OPENING_ROWS:
        raise ValidationError(f"عدد الصفوف أكبر من الحد المسموح ({MAX_OPENING_ROWS})")
    mapping = _map_headers(headers)
    result: list[_RawRow] = []
    for row_no, values in rows:
        result.append(
            _RawRow(
                row_no=row_no,
                identifier=_clean_identifier(_raw_value(values, mapping, "identifier")),
                product_code=_clean_identifier(_raw_value(values, mapping, "product_code")),
                barcode=_clean_identifier(_raw_value(values, mapping, "barcode")),
                batch_no=compact_text(_cell_text(_raw_value(values, mapping, "batch_no"))),
                expiry_text=_cell_text(_raw_value(values, mapping, "expiry_date")).strip(),
                qty_text=_cell_text(_raw_value(values, mapping, "quantity")).strip(),
                cost_text=_cell_text(_raw_value(values, mapping, "cost")).strip(),
                note=compact_text(_cell_text(_raw_value(values, mapping, "note"))),
            )
        )
    return result


def _resolve_product(
    raw: _RawRow,
    code_map: dict[str, int],
    barcode_map: dict[str, int],
) -> tuple[int | None, str]:
    tokens = raw.tokens
    if not tokens:
        return None, "كود الصنف أو الباركود مطلوب"
    matched: list[int] = []
    for token in tokens:
        for candidate in (code_map.get(token), barcode_map.get(token)):
            if candidate is not None and candidate not in matched:
                matched.append(candidate)
    if not matched:
        return None, f"لم يُعثر على صنف بالكود أو الباركود: {tokens[0]}"
    if len(matched) > 1:
        return None, f"الكود أو الباركود يطابق أكثر من صنف: {'، '.join(tokens)}"
    return matched[0], ""


def _entry_for_raw(
    raw: _RawRow,
    *,
    code_map: dict[str, int],
    barcode_map: dict[str, int],
    product_info: dict[int, tuple[str, bool]],
    today: date,
) -> OpeningEntry:
    product_id, product_error = _resolve_product(raw, code_map, barcode_map)
    product_name = ""
    if product_id is not None:
        info = product_info.get(product_id)
        if info is None:
            product_id = None
            product_error = "الصنف غير موجود"
        else:
            product_name, active = info
            if not active:
                product_error = f"الصنف «{product_name}» غير نشط"

    field_errors: list[str] = []

    quantity: Quantity | None = None
    qty_display = raw.qty_text or "—"
    if not raw.qty_text:
        field_errors.append("الكمية مطلوبة")
    else:
        try:
            quantity = Quantity(parse_decimal(raw.qty_text))
            qty_display = qty_text(quantity)
            if quantity <= Quantity.zero():
                field_errors.append("الكمية يجب أن تكون أكبر من صفر")
        except (DomainError, ValueError) as exc:
            field_errors.append(f"الكمية غير صالحة: {exc}")

    expiry_iso = ""
    if not raw.expiry_text:
        field_errors.append("تاريخ الصلاحية مطلوب")
    else:
        try:
            parsed_expiry = parse_date_text(raw.expiry_text)
            expiry_iso = parsed_expiry.isoformat()
            if parsed_expiry < today:
                field_errors.append(f"تاريخ الصلاحية {expiry_iso} منتهٍ")
        except ValueError as exc:
            field_errors.append(f"تاريخ الصلاحية غير صالح: {exc}")

    batch_no = compact_text(raw.batch_no)
    if not batch_no:
        field_errors.append("رقم التشغيلة مطلوب")
    elif len(batch_no) > 80:
        field_errors.append("رقم التشغيلة أطول من 80 حرفًا")

    unit_cost: Money | None = None
    cost_display = raw.cost_text or "—"
    if not raw.cost_text:
        field_errors.append("التكلفة مطلوبة")
    else:
        try:
            unit_cost = Money(parse_decimal(raw.cost_text))
            cost_display = money_text(unit_cost)
            if unit_cost < Money.zero():
                field_errors.append("التكلفة لا تكون سالبة")
        except (DomainError, ValueError) as exc:
            field_errors.append(f"التكلفة غير صالحة: {exc}")

    error = product_error or (field_errors[0] if field_errors else "")
    return OpeningEntry(
        row_no=raw.row_no,
        identifier=raw.display_identifier,
        product_id=product_id,
        product_name=product_name,
        batch_no=batch_no,
        expiry_date=expiry_iso,
        quantity=quantity,
        unit_cost=unit_cost,
        qty_text=qty_display,
        cost_text=cost_display,
        note=compact_text(raw.note)[:500],
        error=error,
    )


def validate_opening_file(
    session: Session,
    path: Path,
    *,
    today: date,
) -> list[OpeningEntry]:
    """Return one entry per data row with Arabic validation errors attached."""
    raw_rows = parse_opening_rows(path)
    all_tokens: set[str] = set()
    for raw in raw_rows:
        all_tokens.update(raw.tokens)

    code_map: dict[str, int] = {}
    barcode_map: dict[str, int] = {}
    sorted_tokens = sorted(all_tokens)
    for start in range(0, len(sorted_tokens), 400):
        chunk = sorted_tokens[start : start + 400]
        code_rows = session.execute(
            select(Product.id, Product.internal_code).where(Product.internal_code.in_(chunk))
        ).all()
        for product_id, code in code_rows:
            if code:
                code_map[str(code)] = int(product_id)
        barcode_rows = session.execute(
            select(Barcode.barcode, Barcode.product_id).where(Barcode.barcode.in_(chunk))
        ).all()
        for barcode, product_id in barcode_rows:
            barcode_map[str(barcode)] = int(product_id)

    product_info: dict[int, tuple[str, bool]] = {}
    matched_ids = sorted(set(code_map.values()) | set(barcode_map.values()))
    for start in range(0, len(matched_ids), 400):
        chunk_ids = matched_ids[start : start + 400]
        product_rows = session.execute(
            select(Product.id, Product.name_ar, Product.is_active).where(
                Product.id.in_(chunk_ids)
            )
        ).all()
        for product_id, name_ar, is_active in product_rows:
            product_info[int(product_id)] = (str(name_ar), bool(is_active))

    entries = [
        _entry_for_raw(
            raw,
            code_map=code_map,
            barcode_map=barcode_map,
            product_info=product_info,
            today=today,
        )
        for raw in raw_rows
    ]

    key_counts: dict[tuple[int, str, str], int] = {}
    for entry in entries:
        if entry.error or entry.product_id is None or entry.quantity is None:
            continue
        if entry.unit_cost is None:
            continue
        key = (entry.product_id, entry.batch_no, entry.expiry_date)
        key_counts[key] = key_counts.get(key, 0) + 1

    deduplicated: list[OpeningEntry] = []
    for entry in entries:
        if entry.error or entry.product_id is None:
            deduplicated.append(entry)
            continue
        key = (entry.product_id, entry.batch_no, entry.expiry_date)
        count = key_counts.get(key, 0)
        if count > 1:
            deduplicated.append(
                replace(
                    entry,
                    error=(
                        f"التشغيلة {entry.batch_no} بتاريخ {entry.expiry_date} "
                        f"مكررة داخل الملف ({count} مرات)"
                    ),
                )
            )
        else:
            deduplicated.append(entry)

    product_ids = sorted(
        {
            entry.product_id
            for entry in deduplicated
            if not entry.error and entry.product_id is not None
        }
    )
    existing_keys: set[tuple[int, str, str]] = set()
    for start in range(0, len(product_ids), 200):
        chunk_product_ids = product_ids[start : start + 200]
        batch_rows = session.execute(
            select(Batch.product_id, Batch.batch_no, Batch.expiry_date).where(
                Batch.product_id.in_(chunk_product_ids)
            )
        ).all()
        for product_id, batch_no, expiry_date in batch_rows:
            existing_keys.add((int(product_id), str(batch_no), str(expiry_date or "")))

    final: list[OpeningEntry] = []
    for entry in deduplicated:
        if not entry.error and entry.product_id is not None:
            key = (entry.product_id, entry.batch_no, entry.expiry_date)
            if key in existing_keys:
                entry = replace(
                    entry,
                    error=(
                        "توجد تشغيلة بنفس الرقم وتاريخ الصلاحية "
                        f"للصنف «{entry.product_name}» بالفعل"
                    ),
                )
        final.append(entry)
    return final


__all__ = [
    "HEADER_ALIASES",
    "MAX_OPENING_ROWS",
    "OpeningEntry",
    "parse_opening_rows",
    "validate_opening_file",
]
