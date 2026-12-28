"""Convert the Egyptian drugs dataset into the ``catalog_builder`` CSV format.

Reads ``owner-tools/eg_drugs.csv`` as UTF-8/BOM, writes
``owner-tools/catalog_eg_v1.csv`` with the exact columns expected by
``owner-tools/catalog_builder`` and prints a conversion report.

Rules:
* ``global_code`` = ``EG-`` + zero-padded 5-digit source id.
* ``trade_status`` = ``available`` (the builder maps it to canonical ``active``).
* one base unit: ``pack`` / ``علبة`` / factor ``1`` / ``is_base=true``.
* prices stay exact decimal text (never float); a leading-dot price such as
  ``.76`` is written ``0.76``. Rows without a valid price are skipped.
* barcodes are kept only when ``barcode_valid == "1"``, pass domain validation
  and are not duplicates of an earlier kept barcode.
* company names are normalised to one deterministic spelling per folded name
  so the builder's manufacturer registry accepts them; missing names use a
  clear Arabic placeholder.
"""

from __future__ import annotations

import argparse
import collections
import csv
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OWNER_TOOLS = Path(__file__).resolve().parent
for path in (ROOT / "src", OWNER_TOOLS):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from catalog_builder.spreadsheet import REQUIRED_COLUMNS  # noqa: E402

from pharmadesk.domain.barcode import BarcodeError, parse_barcode  # noqa: E402
from pharmadesk.domain.drug import normalize_ingredient  # noqa: E402
from pharmadesk.domain.money import Money  # noqa: E402
from pharmadesk.domain.text import compact_text, normalize_numeric_text  # noqa: E402

DEFAULT_SOURCE = OWNER_TOOLS / "eg_drugs.csv"
DEFAULT_OUTPUT = OWNER_TOOLS / "catalog_eg_v1.csv"

TRADE_STATUS = "available"
UNIT_CODE = "pack"
UNIT_NAME_AR = "علبة"
FACTOR_TO_BASE = "1"
IS_BASE = "true"
UNKNOWN_MANUFACTURER = "شركة غير محددة"

_PRICE_PATTERN = re.compile(r"^\d+(?:\.\d+)?$")


def normalise_price(raw: str) -> tuple[str | None, str]:
    """Return ``(exact_decimal_text_or_None, reason)`` without using float."""
    text = normalize_numeric_text(compact_text(raw))
    if not text:
        return None, "السعر فارغ"
    if text.startswith("."):
        text = "0" + text
    if text.endswith("."):
        text = text[:-1]
    if not _PRICE_PATTERN.fullmatch(text):
        return None, "السعر ليس عددًا عشريًا صالحًا"
    try:
        amount = Money(text)
    except Exception:
        return None, "السعر يتجاوز الدقة العشرية أو غير صالح"
    if amount < Money.zero():
        return None, "السعر سالب"
    return text, ""


def clean_company(raw: str) -> str:
    """Trim whitespace and stray wrapper ``>`` characters around a company."""
    return compact_text(raw).strip(" >").strip()


def choose_company_spellings(
    rows: list[dict[str, str]],
) -> tuple[str, dict[str, str]]:
    """Pick one deterministic display spelling per folded company name."""
    counts: dict[str, collections.Counter[str]] = collections.defaultdict(collections.Counter)
    for row in rows:
        cleaned = clean_company(row.get("company", ""))
        key = normalize_ingredient(cleaned) if cleaned else ""
        if key:
            counts[key][cleaned] += 1

    canonical: dict[str, str] = {}
    for key, spellings in counts.items():
        canonical[key] = sorted(
            spellings.items(), key=lambda item: (-item[1], item[0].lower(), item[0])
        )[0][0]

    placeholder_key = normalize_ingredient(UNKNOWN_MANUFACTURER)
    if placeholder_key in canonical:
        placeholder_display = canonical[placeholder_key]
    else:
        canonical[placeholder_key] = UNKNOWN_MANUFACTURER
        placeholder_display = UNKNOWN_MANUFACTURER
    return placeholder_display, canonical


def convert_rows(
    rows: list[dict[str, str]],
) -> tuple[list[dict[str, str]], dict[str, object]]:
    """Convert already-read source rows into builder rows plus statistics."""
    placeholder_display, canonical_companies = choose_company_spellings(rows)

    output_rows: list[dict[str, str]] = []
    skipped_rows: list[tuple[str, str, str]] = []
    seen_barcodes: set[str] = set()
    stats = {
        "source_rows": len(rows),
        "converted_rows": 0,
        "skipped_rows": 0,
        "empty_arabic_fallbacks": 0,
        "missing_company_fallbacks": 0,
        "price_leading_dot_fixed": 0,
        "barcode_valid_flag": 0,
        "barcode_kept": 0,
        "barcode_duplicate_excluded": 0,
        "barcode_invalid_excluded": 0,
        "barcode_flag_false_rows": 0,
        "barcode_flag_false_empty": 0,
        "barcode_flag_false_nonempty": 0,
        "barcode_total_excluded": 0,
    }

    for row in rows:
        raw_id = compact_text(row.get("id", ""))
        try:
            drug_id = int(raw_id)
        except ValueError:
            skipped_rows.append((raw_id, "id غير رقمي", "id غير رقمي"))
            stats["skipped_rows"] += 1
            continue
        global_code = f"EG-{drug_id:05d}"

        name_en = compact_text(row.get("name", ""))
        if not name_en:
            skipped_rows.append((raw_id, "الاسم الإنجليزي فارغ", "name فارغ"))
            stats["skipped_rows"] += 1
            continue

        barcode_flag = compact_text(row.get("barcode_valid", ""))
        if barcode_flag != "1":
            stats["barcode_flag_false_rows"] += 1
            if compact_text(row.get("barcode", "")):
                stats["barcode_flag_false_nonempty"] += 1
            else:
                stats["barcode_flag_false_empty"] += 1

        price, price_reason = normalise_price(row.get("price", ""))
        if price is None:
            skipped_rows.append((raw_id, name_en, price_reason))
            stats["skipped_rows"] += 1
            continue
        if compact_text(row.get("price", "")).startswith("."):
            stats["price_leading_dot_fixed"] += 1

        name_ar = compact_text(row.get("arabic", ""))
        if not name_ar:
            name_ar = name_en
            stats["empty_arabic_fallbacks"] += 1

        cleaned_company = clean_company(row.get("company", ""))
        company_key = normalize_ingredient(cleaned_company) if cleaned_company else ""
        if not company_key:
            company = placeholder_display
            stats["missing_company_fallbacks"] += 1
        else:
            company = canonical_companies[company_key]

        barcode = ""
        if barcode_flag == "1":
            stats["barcode_valid_flag"] += 1
            raw_barcode = compact_text(row.get("barcode", ""))
            try:
                parsed = parse_barcode(raw_barcode)
            except BarcodeError:
                stats["barcode_invalid_excluded"] += 1
            else:
                code = parsed.value
                if code in seen_barcodes:
                    stats["barcode_duplicate_excluded"] += 1
                else:
                    seen_barcodes.add(code)
                    barcode = code
                    stats["barcode_kept"] += 1

        output_rows.append(
            {
                "global_code": global_code,
                "name_ar": name_ar,
                "name_en": name_en,
                "trade_status": TRADE_STATUS,
                "manufacturer": company,
                "form": "",
                "strength": "",
                "ingredients": "",
                "unit_code": UNIT_CODE,
                "unit_name_ar": UNIT_NAME_AR,
                "factor_to_base": FACTOR_TO_BASE,
                "is_base": IS_BASE,
                "retail_price": price,
                "barcode": barcode,
            }
        )

    stats["converted_rows"] = len(output_rows)
    stats["barcode_total_excluded"] = (
        stats["barcode_flag_false_rows"]
        + stats["barcode_invalid_excluded"]
        + stats["barcode_duplicate_excluded"]
    )
    stats["manufacturers"] = len({row["manufacturer"] for row in output_rows})
    stats["barcodes"] = stats["barcode_kept"]
    stats["skipped_details"] = skipped_rows
    return output_rows, stats


def convert(source: Path = DEFAULT_SOURCE, output: Path = DEFAULT_OUTPUT) -> dict[str, object]:
    """Convert ``source`` to ``output`` and return conversion statistics."""
    try:
        handle = source.open("r", encoding="utf-8-sig", newline="")
    except OSError as exc:
        raise SystemExit(f"تعذر قراءة الملف {source}: {exc}") from exc

    with handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames is None:
            raise SystemExit(f"الملف {source} فارغ أو بلا صف عناوين")
        required_source = {"id", "name", "arabic", "company", "price", "barcode", "barcode_valid"}
        missing = sorted(required_source - set(reader.fieldnames))
        if missing:
            raise SystemExit("أعمدة مفقودة في المصدر: " + ", ".join(missing))
        rows = list(reader)

    output_rows, stats = convert_rows(rows)

    try:
        output.parent.mkdir(parents=True, exist_ok=True)
        with output.open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.DictWriter(
                handle,
                fieldnames=list(REQUIRED_COLUMNS),
                extrasaction="raise",
                lineterminator="\r\n",
            )
            writer.writeheader()
            writer.writerows(output_rows)
    except OSError as exc:
        raise SystemExit(f"تعذر كتابة الملف {output}: {exc}") from exc

    return {
        **stats,
        "source": str(source),
        "output": str(output),
    }


def _print_report(result: dict[str, object]) -> None:
    print(f"المصدر:                 {result['source']}")
    print(f"المخرج:                 {result['output']}")
    print(f"إجمالي صفوف المصدر:     {result['source_rows']}")
    print(f"الأدوية المحوّلة:        {result['converted_rows']}")
    print(f"الصفوف المستبعدة:       {result['skipped_rows']}")
    for row_id, name, reason in result["skipped_details"]:  # type: ignore[union-attr]
        print(f"  - id={row_id} ({name}): {reason}")
    print()
    print("تدقيقات التحويل:")
    print(f"  أسعار أضيف لها صفر بادئ (.76 ← 0.76): {result['price_leading_dot_fixed']}")
    print(f"  أسماء عربية فارغة استُبدلت بالاسم الإنجليزي: {result['empty_arabic_fallbacks']}")
    print(f"  شركات فارغة/بلا اسم استُبدلت بالبديل: {result['missing_company_fallbacks']}")
    print(f"  عدد الشركات الموحّدة: {result['manufacturers']}")
    print()
    print("تقرير الباركود:")
    print(f"  باركودات barcode_valid == 1:        {result['barcode_valid_flag']}")
    print(f"  باركودات صالحة ومحفوظة:             {result['barcode_kept']}")
    print(f"  باركودات مكررة مستبعدة:             {result['barcode_duplicate_excluded']}")
    print(f"  باركودات غير صالحة (تحت العلم=1):   {result['barcode_invalid_excluded']}")
    print(
        f"  صفوف barcode_valid != 1 مستبعدة:    {result['barcode_flag_false_rows']} "
        f"(فارغ: {result['barcode_flag_false_empty']}، "
        f"غير فارغ: {result['barcode_flag_false_nonempty']})"
    )
    print(f"  إجمالي سجلات الباركود المستبعدة:    {result['barcode_total_excluded']}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="تحويل owner-tools/eg_drugs.csv إلى صيغة catalog_builder"
    )
    parser.add_argument("--input", default=str(DEFAULT_SOURCE), help="ملف eg_drugs.csv")
    parser.add_argument("--output", default=str(DEFAULT_OUTPUT), help="ملف CSV الناتج")
    args = parser.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    result = convert(Path(args.input), Path(args.output))
    _print_report(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
