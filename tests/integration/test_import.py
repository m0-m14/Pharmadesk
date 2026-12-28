"""Staged Excel/CSV import: validation, duplicates, commit and provenance."""

from __future__ import annotations

from pathlib import Path

import pytest
from openpyxl import Workbook
from tests.support import add_product, make_ean13

from pharmadesk.application.errors import ConflictError
from pharmadesk.application.permissions import Actor
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.bootstrap.paths import WorkspacePaths
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity

HEADERS = [
    "الاسم العربي",
    "الاسم الانجليزي",
    "الباركود",
    "سعر البيع",
    "سعر الشراء",
    "الكمية الافتتاحية",
    "التشغيلة",
    "تاريخ الصلاحية",
]


def write_xlsx(path: Path, headers: list[str], rows: list[list[object]]) -> Path:
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(headers)
    for row in rows:
        sheet.append(row)
    workbook.save(path)
    workbook.close()
    return path


def stage(container: AppContainer, admin: Actor, path: Path) -> object:
    return container.importer.stage(admin, path)


def test_stage_commit_creates_products_with_opening_stock(
    container: AppContainer, admin: Actor, workspace: WorkspacePaths
) -> None:
    path = write_xlsx(
        workspace.exports / "products.xlsx",
        HEADERS,
        [
            ["أسبرين 100 مجم", "Aspirin", "123123", "15.00", "9.00", "20", "B-77", "2028-06-30"],
            ["أموكسيسيلين 500", "Amoxicillin", "654321", "40.00", "30.00", "0", "", ""],
        ],
    )
    preview = stage(container, admin, path)
    assert preview.valid_count == 2  # type: ignore[attr-defined]
    assert preview.error_count == 0  # type: ignore[attr-defined]

    result = container.importer.commit(admin, preview.job_id)  # type: ignore[attr-defined]
    assert result.created_count == 2

    match = container.catalog.find_by_barcode("123123", actor=admin)
    assert match.product_name == "أسبرين 100 مجم"
    detail = container.catalog.get_product(match.product_id, actor=admin)
    assert detail.on_hand == Quantity("20")
    assert detail.retail_price == Money("15.00")
    assert detail.cost_wac == Money("9.00")
    batches = container.inventory.list_batches(product_id=match.product_id, actor=admin)
    assert len(batches) == 1
    assert batches[0].batch_no == "B-77"
    assert batches[0].expiry_date == "2028-06-30"

    empty_stock = container.catalog.find_by_barcode("654321", actor=admin)
    assert (
        container.catalog.get_product(empty_stock.product_id, actor=admin).on_hand
        == Quantity.zero()
    )


def test_duplicate_barcode_inside_file_flags_every_row(
    container: AppContainer, admin: Actor, workspace: WorkspacePaths
) -> None:
    path = write_xlsx(
        workspace.exports / "duplicates.xlsx",
        HEADERS,
        [
            ["صنف أ", "", "555666", "10", "5", "0", "", ""],
            ["صنف ب", "", "555666", "12", "6", "0", "", ""],
        ],
    )
    preview = stage(container, admin, path)
    assert preview.error_count == 2  # type: ignore[attr-defined]
    assert all("مكرر" in row.message for row in preview.rows)  # type: ignore[attr-defined]
    result = container.importer.commit(admin, preview.job_id)  # type: ignore[attr-defined]
    assert result.created_count == 0


def test_existing_barcode_is_skipped_or_updated_by_policy(
    container: AppContainer, admin: Actor, workspace: WorkspacePaths
) -> None:
    add_product(container, admin, name="صنف قديم", barcode="123456")
    path = write_xlsx(
        workspace.exports / "existing.xlsx",
        HEADERS,
        [["صنف قديم", "New English", "123456", "99", "50", "0", "", ""]],
    )
    preview = container.importer.stage(admin, path, conflict_policy="skip")
    assert preview.duplicate_count == 1
    result = container.importer.commit(admin, preview.job_id)
    assert result.created_count == 0
    assert container.importer.preview(preview.job_id, actor=admin).rows[0].action == "skipped"

    path2 = write_xlsx(
        workspace.exports / "existing2.xlsx",
        HEADERS,
        [["صنف قديم", "New English", "123456", "98", "50", "0", "", ""]],
    )
    preview2 = container.importer.stage(admin, path2, conflict_policy="update_safe_fields")
    container.importer.commit(admin, preview2.job_id)
    detail = container.catalog.get_product(
        container.catalog.find_by_barcode("123456", actor=admin).product_id, actor=admin
    )
    assert detail.name_en == "New English"
    assert detail.retail_price == Money("25.00")  # price is never changed implicitly


def test_committed_file_cannot_be_imported_twice(
    container: AppContainer, admin: Actor, workspace: WorkspacePaths
) -> None:
    path = write_xlsx(
        workspace.exports / "once.xlsx", HEADERS, [["دواء", "", "777888", "5", "3", "0", "", ""]]
    )
    preview = container.importer.stage(admin, path)
    container.importer.commit(admin, preview.job_id)
    with pytest.raises(ConflictError):
        container.importer.stage(admin, path)


def test_same_pending_file_returns_the_same_job(
    container: AppContainer, admin: Actor, workspace: WorkspacePaths
) -> None:
    path = write_xlsx(
        workspace.exports / "pending.xlsx", HEADERS, [["دواء", "", "888999", "5", "3", "0", "", ""]]
    )
    first = container.importer.stage(admin, path)
    second = container.importer.stage(admin, path)
    assert second.job_id == first.job_id
    assert len(second.rows) == 1


def test_csv_with_arabic_digits_and_headers(
    container: AppContainer, admin: Actor, workspace: WorkspacePaths
) -> None:
    path = workspace.exports / "arabic.csv"
    path.write_text(
        "الاسم العربي,سعر البيع,الباركود\nدواء عربي,٢٥٫٥٠,999000\n",  # noqa: RUF001 - intentional Arabic-Indic digits
        encoding="utf-8-sig",
    )
    preview = container.importer.stage(admin, path)
    assert preview.valid_count == 1
    container.importer.commit(admin, preview.job_id)
    detail = container.catalog.get_product(
        container.catalog.find_by_barcode("999000", actor=admin).product_id, actor=admin
    )
    assert detail.retail_price == Money("25.50")


def test_invalid_check_digit_is_a_row_error(
    container: AppContainer, admin: Actor, workspace: WorkspacePaths
) -> None:
    valid = make_ean13("622103112345")
    wrong = valid[:-1] + ("0" if valid[-1] != "0" else "1")
    path = write_xlsx(
        workspace.exports / "badcode.xlsx",
        HEADERS,
        [["دواء", "", wrong, "10", "5", "0", "", ""]],
    )
    preview = container.importer.stage(admin, path)
    assert preview.error_count == 1
    assert "غير صالح" in preview.rows[0].message


def test_opening_stock_requires_batch_and_expiry(
    container: AppContainer, admin: Actor, workspace: WorkspacePaths
) -> None:
    path = write_xlsx(
        workspace.exports / "nobatch.xlsx",
        HEADERS,
        [["دواء", "", "101010", "10", "5", "5", "", ""]],
    )
    preview = container.importer.stage(admin, path)
    assert preview.error_count == 1
    assert "تشغيلة" in preview.rows[0].message


def test_error_report_export_matches_staged_rows(
    container: AppContainer, admin: Actor, workspace: WorkspacePaths
) -> None:
    path = write_xlsx(
        workspace.exports / "mixed.xlsx",
        HEADERS,
        [
            ["دواء صحيح", "", "121212", "10", "5", "0", "", ""],
            ["", "", "131313", "10", "5", "0", "", ""],
        ],
    )
    preview = container.importer.stage(admin, path)
    report = container.importer.export_error_report(
        admin, preview.job_id, workspace.exports / "errors.csv"
    )
    content = report.read_text(encoding="utf-8-sig")
    assert "رقم الصف" in content
    assert "اسم الصنف العربي مطلوب" in content
