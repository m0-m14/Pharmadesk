"""Phase 6B Excel import: drug columns, ingredient text and extra barcodes."""

from __future__ import annotations

from pathlib import Path

import pytest
from openpyxl import Workbook
from tests.support import make_ean13

from pharmadesk.application.errors import NotFoundError
from pharmadesk.application.permissions import Actor
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.bootstrap.paths import WorkspacePaths
from pharmadesk.domain.quantity import Quantity

HEADERS = [
    "الاسم العربي",
    "الشكل",
    "التركيز",
    "الباركود",
    "سعر البيع",
    "سعر الشراء",
    "الكمية الافتتاحية",
    "التشغيلة",
    "تاريخ الصلاحية",
    "طريق الاستخدام",
    "حجم العبوة",
    "رمز ATC",
    "رقم التسجيل",
    "ظروف التخزين",
    "المواد الفعالة",
    "باركودات إضافية",
]


def write_xlsx(path: Path, rows: list[list[object]]) -> Path:
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(HEADERS)
    for row in rows:
        sheet.append(row)
    workbook.save(path)
    workbook.close()
    return path


def _row(
    name: str,
    *,
    barcode: str = "",
    extras: str = "",
    ingredients: str = "",
    route: str = "فموي",
    strength: str = "500 mg",
) -> list[object]:
    return [
        name,
        "أقراص",
        strength,
        barcode,
        "25",
        "10",
        "0",
        "",
        "",
        route,
        "20 قرص",
        "N02BE01",
        "REG-9",
        "أقل من 30",
        ingredients,
        extras,
    ]


def test_import_drug_fields_ingredients_and_extra_barcodes(
    container: AppContainer, admin: Actor, workspace: WorkspacePaths
) -> None:
    primary = make_ean13("622100000010")
    extra_one = make_ean13("622100000027")
    extra_two = make_ean13("622100000034")
    path = write_xlsx(
        workspace.exports / "drug-products.xlsx",
        [
            _row(
                "باراسيتامول مركب",
                barcode=primary,
                extras=f"{extra_one}; {extra_two}",
                ingredients="باراسيتامول 500 mg; كافيين 65 mg",
            )
        ],
    )
    preview = container.importer.stage(admin, path)
    assert preview.valid_count == 1, preview.rows
    result = container.importer.commit(admin, preview.job_id)
    assert result.created_count == 1

    match = container.catalog.find_by_barcode(primary, actor=admin)
    detail = container.catalog.get_product(match.product_id, actor=admin)
    assert detail.route == "فموي"
    assert detail.pack_size == "20 قرص"
    assert detail.atc_code == "N02BE01"
    assert detail.registration_no == "REG-9"
    assert detail.storage_conditions == "أقل من 30"
    assert [item.name for item in detail.ingredients] == ["باراسيتامول", "كافيين"]
    assert [item.strength_text for item in detail.ingredients] == ["500 mg", "65 mg"]
    assert {item.barcode for item in detail.barcodes} == {primary, extra_one, extra_two}

    for code in (extra_one, extra_two):
        assert container.catalog.find_by_barcode(code, actor=admin).product_id == match.product_id

    found = container.catalog.search_products(actor=admin, ingredient="كافيين")
    assert [row.id for row in found] == [match.product_id]


def test_import_accepts_comma_separated_extra_barcodes(
    container: AppContainer, admin: Actor, workspace: WorkspacePaths
) -> None:
    first = make_ean13("622100000041")
    second = make_ean13("622100000058")
    path = write_xlsx(
        workspace.exports / "commas.xlsx",
        [_row("صنف بباركودين", extras=f"{first}, {second}", ingredients="أموكسيسيلين 500 mg")],
    )
    preview = container.importer.stage(admin, path)
    assert preview.valid_count == 1, preview.rows
    container.importer.commit(admin, preview.job_id)
    detail = container.catalog.get_product(
        container.catalog.find_by_barcode(first, actor=admin).product_id, actor=admin
    )
    assert {item.barcode for item in detail.barcodes} == {first, second}


def test_bad_ingredients_row_is_rejected_with_arabic_reason(
    container: AppContainer, admin: Actor, workspace: WorkspacePaths
) -> None:
    path = write_xlsx(
        workspace.exports / "bad-ingredients.xlsx",
        [_row("صنف بلا تركيز", ingredients="باراسيتامول")],
    )
    preview = container.importer.stage(admin, path)
    assert preview.valid_count == 0
    assert preview.error_count == 1
    message = preview.rows[0].message
    assert "المواد الفعالة" in message
    assert "تركيز" in message
    container.importer.commit(admin, preview.job_id)
    assert container.catalog.search_products(actor=admin, text="صنف بلا تركيز") == []


def test_extra_barcode_duplicate_inside_file_flags_both_rows(
    container: AppContainer, admin: Actor, workspace: WorkspacePaths
) -> None:
    shared = make_ean13("622100000065")
    path = write_xlsx(
        workspace.exports / "duplicate-extra.xlsx",
        [
            _row("صنف أول", extras=shared, ingredients="باراسيتامول 500 mg"),
            _row("صنف ثانٍ", extras=shared, ingredients="باراسيتامول 500 mg"),
        ],
    )
    preview = container.importer.stage(admin, path)
    assert preview.error_count == 2
    assert all("مكرر داخل الملف" in row.message for row in preview.rows)


def test_update_safe_fields_never_touches_ingredients_or_barcodes(
    container: AppContainer, admin: Actor, workspace: WorkspacePaths
) -> None:
    first_path = write_xlsx(
        workspace.exports / "safe-first.xlsx",
        [_row("صنف آمن", ingredients="باراسيتامول 500 mg")],
    )
    preview = container.importer.stage(admin, first_path)
    assert preview.valid_count == 1
    container.importer.commit(admin, preview.job_id)
    product_id = container.catalog.search_products(actor=admin, text="صنف آمن")[0].id
    before = container.catalog.get_product(product_id, actor=admin)
    extra = make_ean13("622100000072")

    second_path = write_xlsx(
        workspace.exports / "safe-second.xlsx",
        [
            _row(
                "صنف آمن",
                route="موضعي",
                strength="250 mg",
                ingredients="أموكسيسيلين 250 mg",
                extras=extra,
            )
        ],
    )
    second = container.importer.stage(admin, second_path, conflict_policy="update_safe_fields")
    assert second.duplicate_count == 1
    result = container.importer.commit(admin, second.job_id)
    assert result.created_count == 0

    after = container.catalog.get_product(product_id, actor=admin)
    assert after.route == "موضعي"
    assert [item.name for item in after.ingredients] == ["باراسيتامول"]
    assert [item.strength_text for item in after.ingredients] == ["500 mg"]
    assert {item.barcode for item in after.barcodes} == {item.barcode for item in before.barcodes}
    with pytest.raises(NotFoundError):
        container.catalog.find_by_barcode(extra, actor=admin)


def test_old_template_without_new_columns_still_works(
    container: AppContainer, admin: Actor, workspace: WorkspacePaths
) -> None:
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(["الاسم العربي", "الباركود", "سعر البيع"])
    sheet.append(["صنف قديم", "123456", "10"])
    path = workspace.exports / "old-template.xlsx"
    workbook.save(path)
    workbook.close()

    preview = container.importer.stage(admin, path)
    assert preview.valid_count == 1
    container.importer.commit(admin, preview.job_id)
    detail = container.catalog.get_product(
        container.catalog.find_by_barcode("123456", actor=admin).product_id, actor=admin
    )
    assert detail.ingredients == ()
    assert detail.on_hand == Quantity.zero()
