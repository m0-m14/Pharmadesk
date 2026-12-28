"""Strict CSV and XLSX table reader for the catalogue spreadsheet.

Values are always returned as text.  XLSX files are read directly from the
OOXML parts (``zipfile`` + ``xml.etree``) so numeric cells never pass through a
binary ``float`` and decimal digits, leading zeros and exact prices are kept
exactly as stored in the workbook.
"""

from __future__ import annotations

import csv
import io
import posixpath
import re
import zipfile
from dataclasses import dataclass
from pathlib import Path
from xml.etree import ElementTree as ET

from pharmadesk.domain.text import compact_text

from .errors import CatalogBuilderError

REQUIRED_COLUMNS: tuple[str, ...] = (
    "global_code",
    "name_ar",
    "name_en",
    "trade_status",
    "manufacturer",
    "form",
    "strength",
    "ingredients",
    "unit_code",
    "unit_name_ar",
    "factor_to_base",
    "is_base",
    "retail_price",
    "barcode",
)

_MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PKG_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
_CELL_REF_RE = re.compile(r"^([A-Z]+)(\d+)$")


@dataclass(frozen=True, slots=True)
class SpreadsheetRow:
    row_number: int
    values: dict[str, str]


@dataclass(frozen=True, slots=True)
class _RawRow:
    row_number: int
    cells: list[str]


def read_spreadsheet(path: Path | str, *, sheet: str | None = None) -> list[SpreadsheetRow]:
    """Read a catalogue spreadsheet into validated header-mapped rows."""
    source = Path(path)
    if not source.is_file():
        raise CatalogBuilderError(f"ملف الإدخال غير موجود: {source}")
    suffix = source.suffix.lower()
    if suffix == ".csv":
        raw_rows = _read_csv(source)
    elif suffix == ".xlsx":
        raw_rows = _read_xlsx(source, sheet=sheet)
    else:
        raise CatalogBuilderError(
            f"صيغة ملف الإدخال غير مدعومة ({source.suffix}). استخدم .xlsx أو .csv"
        )
    return _map_rows(raw_rows, source=source, sheet=sheet)


# --------------------------------------------------------------------- mapping
def _normalise_header(cell: str) -> str:
    return compact_text((cell or "").replace("\ufeff", "")).lower()


def _map_rows(
    raw_rows: list[_RawRow], *, source: Path, sheet: str | None
) -> list[SpreadsheetRow]:
    header_index: int | None = None
    for index, raw in enumerate(raw_rows):
        if any(cell.strip() for cell in raw.cells):
            header_index = index
            break
    if header_index is None:
        raise CatalogBuilderError(f"الملف {source} فارغ ولا يحتوي على صف عناوين")

    header_raw = raw_rows[header_index]
    header = [_normalise_header(cell) for cell in header_raw.cells]
    while header and not header[-1]:
        header.pop()
    if not header:
        raise CatalogBuilderError(f"صف العناوين في {source} فارغ")

    seen: set[str] = set()
    for name in header:
        if not name:
            raise CatalogBuilderError(
                f"يوجد عمود بعنوان فارغ في الصف {header_raw.row_number} من {source}"
            )
        if name in seen:
            raise CatalogBuilderError(f"عنوان العمود مكرر في الملف: {name}")
        seen.add(name)

    missing = [name for name in REQUIRED_COLUMNS if name not in seen]
    if missing:
        raise CatalogBuilderError(
            "أعمدة مطلوبة مفقودة من الملف: " + ", ".join(missing)
        )
    unknown = sorted(seen - set(REQUIRED_COLUMNS))
    if unknown:
        raise CatalogBuilderError(
            "أعمدة غير معروفة في الملف: " + ", ".join(unknown)
        )

    rows: list[SpreadsheetRow] = []
    for raw in raw_rows[header_index + 1 :]:
        cells = raw.cells
        if len(cells) > len(header):
            extra = [cell for cell in cells[len(header) :] if cell.strip()]
            if extra:
                raise CatalogBuilderError(
                    f"الصف {raw.row_number} يحتوي على بيانات خارج الأعمدة المعروفة"
                )
        values = {
            name: (cells[idx].strip() if idx < len(cells) else "")
            for idx, name in enumerate(header)
        }
        if not any(values.values()):
            continue
        rows.append(SpreadsheetRow(row_number=raw.row_number, values=values))
    if not rows:
        where = f" (ورقة {sheet})" if sheet else ""
        raise CatalogBuilderError(f"الملف {source}{where} لا يحتوي على أي صفوف بيانات")
    return rows


# ------------------------------------------------------------------------- CSV
def _decode_csv(raw: bytes, source: Path) -> str:
    for encoding in ("utf-8-sig", "utf-8", "cp1256"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise CatalogBuilderError(
        f"تعذر فك ترميز الملف {source}؛ احفظ ملف CSV بترميز UTF-8"
    )


def _read_csv(path: Path) -> list[_RawRow]:
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise CatalogBuilderError(f"تعذر قراءة الملف {path}: {exc}") from exc
    text = _decode_csv(raw, path)
    if not text.strip():
        raise CatalogBuilderError(f"الملف {path} فارغ")
    sample = text[:16384]
    try:
        sniffed = csv.Sniffer().sniff(sample, delimiters=",;\t")
        delimiter = sniffed.delimiter or ","
        quotechar = sniffed.quotechar or '"'
        skipinitialspace = bool(sniffed.skipinitialspace)
    except csv.Error:
        delimiter = ","
        quotechar = '"'
        skipinitialspace = False
    try:
        reader = csv.reader(
            io.StringIO(text, newline=""),
            delimiter=delimiter,
            quotechar=quotechar,
            doublequote=True,
            skipinitialspace=skipinitialspace,
        )
        rows: list[_RawRow] = []
        for line_number, row in enumerate(reader, start=1):
            if not any(cell.strip() for cell in row):
                continue
            rows.append(_RawRow(row_number=line_number, cells=[cell or "" for cell in row]))
    except csv.Error as exc:
        raise CatalogBuilderError(f"ملف CSV غير صالح ({path}): {exc}") from exc
    return rows


# ------------------------------------------------------------------------ XLSX
def _column_index(cell_ref: str) -> int:
    match = _CELL_REF_RE.match(cell_ref.strip().upper())
    if match is None:
        raise CatalogBuilderError(f"مرجع خلية Excel غير صالح: {cell_ref!r}")
    result = 0
    for character in match.group(1):
        result = result * 26 + (ord(character) - ord("A") + 1)
    return result - 1


def _collect_text(element: ET.Element | None) -> str:
    if element is None:
        return ""
    parts: list[str] = []

    def walk(node: ET.Element) -> None:
        for child in node:
            tag = child.tag.rsplit("}", 1)[-1]
            if tag in ("rPh", "phoneticPr"):
                continue
            if tag == "t":
                parts.append(child.text or "")
            else:
                walk(child)

    walk(element)
    return "".join(parts)


def _read_shared_strings(archive: zipfile.ZipFile) -> list[str]:
    if "xl/sharedStrings.xml" not in archive.namelist():
        return []
    root = _parse_xml(archive, "xl/sharedStrings.xml")
    strings: list[str] = []
    for item in root.findall(f"{{{_MAIN_NS}}}si"):
        strings.append(_collect_text(item))
    return strings


def _parse_xml(archive: zipfile.ZipFile, member: str) -> ET.Element:
    try:
        data = archive.read(member)
    except KeyError as exc:
        raise CatalogBuilderError(f"ملف XLSX لا يحتوي على الجزء المطلوب: {member}") from exc
    try:
        return ET.fromstring(data)
    except ET.ParseError as exc:
        raise CatalogBuilderError(f"ملف XLSX تالف ({member}): {exc}") from exc


def _resolve_target(target: str) -> str:
    cleaned = target.replace("\\", "/")
    if cleaned.startswith("/"):
        resolved = posixpath.normpath(cleaned.lstrip("/"))
    else:
        resolved = posixpath.normpath(posixpath.join("xl", cleaned))
    if resolved.startswith("../") or resolved == ".." or resolved.startswith("/"):
        raise CatalogBuilderError("مسار ورقة داخل ملف XLSX غير صالح")
    return resolved


def _workbook_sheets(archive: zipfile.ZipFile) -> list[tuple[str, str]]:
    workbook = _parse_xml(archive, "xl/workbook.xml")
    rels_root = _parse_xml(archive, "xl/_rels/workbook.xml.rels")
    rel_targets: dict[str, str] = {}
    for rel in rels_root.findall(f"{{{_PKG_REL_NS}}}Relationship"):
        rel_id = rel.attrib.get("Id")
        target = rel.attrib.get("Target")
        if rel_id and target:
            rel_targets[rel_id] = _resolve_target(target)

    sheets: list[tuple[str, str]] = []
    sheets_parent = workbook.find(f"{{{_MAIN_NS}}}sheets")
    if sheets_parent is None:
        raise CatalogBuilderError("ملف XLSX لا يحتوي على أوراق عمل")
    for index, sheet in enumerate(sheets_parent.findall(f"{{{_MAIN_NS}}}sheet"), start=1):
        name = sheet.attrib.get("name") or f"Sheet{index}"
        rel_id = sheet.attrib.get(f"{{{_REL_NS}}}id")
        if not rel_id or rel_id not in rel_targets:
            raise CatalogBuilderError(f"تعذر تحديد مسار ورقة العمل: {name}")
        sheets.append((name, rel_targets[rel_id]))
    if not sheets:
        raise CatalogBuilderError("ملف XLSX لا يحتوي على أوراق عمل")
    return sheets


def _cell_value(
    cell: ET.Element, shared_strings: list[str], *, path: Path, row_number: int
) -> str:
    cell_type = cell.attrib.get("t", "n")
    value_element = cell.find(f"{{{_MAIN_NS}}}v")
    raw_value = value_element.text if value_element is not None and value_element.text else ""
    if cell_type == "inlineStr":
        inline = cell.find(f"{{{_MAIN_NS}}}is")
        return _collect_text(inline)
    if cell_type == "s":
        if not raw_value.strip():
            return ""
        try:
            shared_index = int(raw_value.strip())
        except ValueError as exc:
            raise CatalogBuilderError(
                f"مرجع نص مشترك غير صالح في خلية بالصف {row_number}"
            ) from exc
        if not 0 <= shared_index < len(shared_strings):
            raise CatalogBuilderError(
                f"مرجع نص مشترك خارج النطاق في الصف {row_number}"
            )
        return shared_strings[shared_index]
    if cell_type == "b":
        cleaned = raw_value.strip()
        if cleaned == "1":
            return "true"
        if cleaned == "0":
            return "false"
        return cleaned
    if cell_type == "e":
        raise CatalogBuilderError(
            f"خلية خطأ في الصف {row_number} من الملف {path}: {raw_value!r}"
        )
    if cell_type in ("str", "d", "n"):
        return raw_value
    return raw_value


def _read_xlsx(path: Path, *, sheet: str | None) -> list[_RawRow]:
    try:
        archive = zipfile.ZipFile(path)
    except (OSError, zipfile.BadZipFile) as exc:
        raise CatalogBuilderError(f"تعذر فتح ملف XLSX ({path}): {exc}") from exc
    try:
        with archive:
            sheets = _workbook_sheets(archive)
            if sheet is None:
                sheet_name, sheet_path = sheets[0]
            else:
                matches = [item for item in sheets if item[0] == sheet]
                if not matches:
                    available = ", ".join(name for name, _ in sheets)
                    raise CatalogBuilderError(
                        f"ورقة العمل {sheet!r} غير موجودة؛ المتاح: {available}"
                    )
                sheet_name, sheet_path = matches[0]
            if sheet_path not in archive.namelist():
                raise CatalogBuilderError(
                    f"ورقة العمل {sheet_name!r} غير موجودة داخل ملف XLSX"
                )
            shared_strings = _read_shared_strings(archive)
            root = _parse_xml(archive, sheet_path)
            sheet_data = root.find(f"{{{_MAIN_NS}}}sheetData")
            if sheet_data is None:
                raise CatalogBuilderError(f"ورقة العمل {sheet_name!r} لا تحتوي على بيانات")
            rows: list[_RawRow] = []
            previous_row_number = 0
            for row_element in sheet_data.findall(f"{{{_MAIN_NS}}}row"):
                raw_row_number = row_element.attrib.get("r")
                if raw_row_number:
                    try:
                        row_number = int(raw_row_number)
                    except ValueError as exc:
                        raise CatalogBuilderError(
                            f"رقم صف غير صالح داخل ملف XLSX: {raw_row_number!r}"
                        ) from exc
                else:
                    row_number = previous_row_number + 1
                previous_row_number = row_number
                cells_by_index: dict[int, str] = {}
                next_column = 0
                for cell in row_element.findall(f"{{{_MAIN_NS}}}c"):
                    ref = cell.attrib.get("r")
                    column = _column_index(ref) if ref else next_column
                    next_column = column + 1
                    cells_by_index[column] = _cell_value(
                        cell, shared_strings, path=path, row_number=row_number
                    )
                if not cells_by_index:
                    continue
                max_column = max(cells_by_index)
                cells = [cells_by_index.get(index, "") for index in range(max_column + 1)]
                if any(value.strip() for value in cells):
                    rows.append(_RawRow(row_number=row_number, cells=cells))
            if not rows:
                raise CatalogBuilderError(
                    f"ورقة العمل {sheet_name!r} في {path} فارغة"
                )
            return rows
    except zipfile.BadZipFile as exc:
        raise CatalogBuilderError(f"ملف XLSX تالف ({path}): {exc}") from exc


__all__ = ["REQUIRED_COLUMNS", "SpreadsheetRow", "read_spreadsheet"]
