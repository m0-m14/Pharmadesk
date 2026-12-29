"""Opening-balance onboarding: direct batches, CSV/XLSX import and UI."""

from __future__ import annotations

import csv
import json
from datetime import date
from pathlib import Path
from typing import cast

import pytest
from openpyxl import Workbook
from sqlalchemy import func, select
from tests.support import (
    add_product,
    add_supplier,
    cashier,
    stock_in,
    user_with_role,
)

from pharmadesk.application.dto import ProductInput, UnitInput
from pharmadesk.application.errors import ConflictError, NotFoundError, ValidationError
from pharmadesk.application.permissions import (
    INVENTORY_ADJUST,
    REPORTS_COST,
    Actor,
    PermissionDeniedError,
)
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.domain.formatting import movement_type_text
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.infrastructure.persistence.models import (
    AuditLog,
    Batch,
    CashMovement,
    Product,
    PurchaseInvoice,
    StockMovement,
    SupplierLedger,
)
from pharmadesk.ui.main_window import MainWindow
from pharmadesk.ui.pages.inventory import (
    InventoryPage,
    MovementsDialog,
    OpeningBatchDialog,
    OpeningImportDialog,
)
from pharmadesk.ui.pages.stocktake import StocktakePage


def _app(container: object) -> AppContainer:
    assert isinstance(container, AppContainer)
    return container


def _actor(admin: object) -> Actor:
    assert isinstance(admin, Actor)
    return admin


def _product_with_code(
    app: AppContainer,
    actor: Actor,
    *,
    name: str,
    barcode: str,
    internal_code: str = "",
) -> int:
    return app.catalog.create_product(
        actor,
        ProductInput(
            name_ar=name,
            internal_code=internal_code,
            base_unit_name="علبة",
            retail_price=Money("25.00"),
            units=(
                UnitInput(
                    name_ar="علبة",
                    factor_to_base=Quantity("1"),
                    retail_price=Money("25.00"),
                    barcode=barcode,
                    is_default_sale=True,
                    is_default_purchase=True,
                ),
            ),
        ),
    )


def _counts(app: AppContainer) -> dict[str, int]:
    with app.db.read() as session:
        return {
            "invoices": int(
                session.scalar(select(func.count()).select_from(PurchaseInvoice)) or 0
            ),
            "ledger": int(session.scalar(select(func.count()).select_from(SupplierLedger)) or 0),
            "cash": int(session.scalar(select(func.count()).select_from(CashMovement)) or 0),
        }


def _write_csv(path: Path, headers: list[str], rows: list[list[object]]) -> Path:
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(headers)
        writer.writerows(rows)
    return path


def _write_xlsx(path: Path, headers: list[str], rows: list[list[object]]) -> Path:
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(headers)
    for row in rows:
        sheet.append(row)
    workbook.save(path)
    workbook.close()
    return path


def test_create_opening_batch_updates_stock_wac_and_audit_without_finance(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="810001", name="صنف رصيد أول المدة")
    supplier_id = add_supplier(app, actor, name="مورد اختبار الرصيد")
    stock_in(
        app,
        actor,
        product_id,
        qty="10",
        batch_no="EXIST-B",
        expiry_date="2034-12-31",
        cost="10.00",
        supplier_id=supplier_id,
    )
    supplier_balance = app.purchasing.list_suppliers(actor=actor)[0].balance
    before_counts = _counts(app)

    result = app.inventory.create_opening_batch(
        actor,
        product_id=product_id,
        batch_no="OPEN-1",
        expiry_date="2035-12-31",
        quantity=Quantity("10"),
        unit_cost=Money("20.00"),
        note="جرد أولي",
    )

    assert result.product_id == product_id
    assert result.product_name == "صنف رصيد أول المدة"
    assert result.batch_no == "OPEN-1"
    assert result.expiry_date == "2035-12-31"
    assert result.quantity == Quantity("10")
    assert result.unit_cost == Money("20.00")
    assert result.cost_wac == Money("15.00")

    detail = app.catalog.get_product(product_id, actor=actor)
    assert detail.on_hand == Quantity("20")
    assert detail.cost_wac == Money("15.00")

    with app.db.read() as session:
        batch = session.get(Batch, result.batch_id)
        assert batch is not None
        assert batch.supplier_id is None
        assert batch.purchase_item_id is None
        assert batch.status == "active"
        assert batch.qty_on_hand_base == Quantity("10")
        assert batch.qty_received_base == Quantity.zero()
        movement = session.get(StockMovement, result.movement_id)
        assert movement is not None
        assert movement.movement_type == "import_opening"
        assert movement.ref_type == "opening_balance"
        assert movement.ref_id == batch.id
        assert movement.qty_delta_base == Quantity("10")
        assert movement.unit_cost_base == Money("20.00")
        assert "رصيد أول المدة" in movement.reason
        assert "جرد أولي" in movement.reason
        assert movement.business_date == app.clock.today().isoformat()
        audit = session.scalar(
            select(AuditLog).where(AuditLog.action == "inventory.opening_balance")
        )
        assert audit is not None
        assert audit.entity_type == "batch"
        assert audit.entity_uid == batch.uid
        after = json.loads(audit.after_json or "{}")
        assert after["batch_id"] == result.batch_id
        assert after["movement_id"] == result.movement_id
        assert after["wac"]["wac_after"] == "15.0000"

    assert _counts(app) == before_counts
    assert app.purchasing.list_suppliers(actor=actor)[0].balance == supplier_balance
    valid, message = app.inventory.integrity_check(actor=actor)
    assert valid, message


def test_create_opening_batch_permissions_validation_and_duplicates(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="810002", name="صنف تحقق")

    cashier_actor = cashier(app, actor)
    with pytest.raises(PermissionDeniedError) as caught:
        app.inventory.create_opening_batch(
            cashier_actor,
            product_id=product_id,
            batch_no="NO-PERM",
            expiry_date="2035-12-31",
            quantity=Quantity("1"),
            unit_cost=Money("1"),
        )
    assert caught.value.permission == INVENTORY_ADJUST

    keeper = user_with_role(
        app,
        actor,
        username="opening_keeper",
        role_code="STOREKEEPER",
        full_name="أمين مخزن اختبار",
    )
    assert keeper.can(INVENTORY_ADJUST)
    assert not keeper.can(REPORTS_COST)
    keeper_result = app.inventory.create_opening_batch(
        keeper,
        product_id=product_id,
        batch_no="KEEPER-1",
        expiry_date="2035-12-31",
        quantity=Quantity("3"),
        unit_cost=Money("4.00"),
    )
    assert keeper_result.batch_no == "KEEPER-1"

    def _create(**overrides: object) -> object:
        values: dict[str, object] = {
            "product_id": product_id,
            "batch_no": "NEW-B",
            "expiry_date": "2035-12-31",
            "quantity": Quantity("5"),
            "unit_cost": Money("10.00"),
        }
        values.update(overrides)
        return app.inventory.create_opening_batch(actor, **values)  # type: ignore[arg-type]

    with pytest.raises(ConflictError):
        _create(batch_no="KEEPER-1")
    # Same batch number with another expiry is a different batch and is allowed.
    assert _create(batch_no="KEEPER-1", expiry_date="2036-01-01") is not None
    with pytest.raises(ValidationError):
        _create(batch_no="ZERO", quantity=Quantity.zero())
    with pytest.raises(ValidationError):
        _create(batch_no="NEG", quantity=Quantity("-1"))
    with pytest.raises(ValidationError):
        _create(batch_no="NEG-COST", unit_cost=Money("-0.01"))
    with pytest.raises(ValidationError):
        _create(batch_no="   ")
    with pytest.raises(ValidationError):
        _create(batch_no="X" * 81)
    with pytest.raises(ValidationError):
        _create(batch_no="OLD", expiry_date="2020-01-01")
    with pytest.raises(ValidationError):
        _create(batch_no="BAD-DATE", expiry_date="not-a-date")
    with pytest.raises(NotFoundError):
        _create(product_id=999_999)

    with app.db.write_transaction() as session:
        product = session.get(Product, product_id)
        assert product is not None
        product.is_active = False
    with pytest.raises(ValidationError):
        _create(batch_no="INACTIVE")
    with app.db.write_transaction() as session:
        product = session.get(Product, product_id)
        assert product is not None
        product.is_active = True

    valid, message = app.inventory.integrity_check(actor=actor)
    assert valid, message


def test_csv_preview_and_import_flags_rows_and_skips_finance(
    container: object, admin: object, workspace: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    assert hasattr(workspace, "exports")
    exports = cast(Path, workspace.exports)  # type: ignore[attr-defined]
    product_a = add_product(app, actor, barcode="811001", name="صنف بباركود")
    product_b = _product_with_code(
        app,
        actor,
        name="صنف بكود داخلي",
        barcode="811002",
        internal_code="SKU-2",
    )
    supplier_id = add_supplier(app, actor, name="مورد CSV")
    stock_in(
        app,
        actor,
        product_b,
        qty="10",
        batch_no="DUP",
        expiry_date="2035-01-01",
        cost="5.00",
        supplier_id=supplier_id,
    )
    supplier_balance = app.purchasing.list_suppliers(actor=actor)[0].balance
    before_counts = _counts(app)
    path = _write_csv(
        exports / "opening.csv",
        ["الكود / الباركود", "الكمية", "تاريخ الصلاحية", "التشغيلة", "التكلفة", "ملاحظات"],
        [
            ["811001", "25", "2035-12-31", "CSV-1", "12.75", "جرد"],
            ["SKU-2", "10", "2036-01-31", "CSV-2", "20", ""],
            ["999999", "5", "2035-12-31", "UNKNOWN", "3", ""],
            ["811001", "0", "2035-12-31", "ZERO", "3", ""],
            ["SKU-2", "4", "2036-02-28", "CSV-DUP", "4", ""],
            ["SKU-2", "6", "2036-02-28", "CSV-DUP", "4", ""],
            ["SKU-2", "3", "2035-01-01", "DUP", "4", ""],
        ],
    )

    preview = app.inventory.preview_opening_balance_file(actor, path=path)
    assert preview.valid_count == 2
    assert preview.error_count == 5
    assert preview.created_count == 0
    statuses = [row.status for row in preview.rows]
    assert statuses == ["valid", "valid", "error", "error", "duplicate", "duplicate", "duplicate"]
    assert "لم يُعثر على صنف" in preview.rows[2].message
    assert "الكمية" in preview.rows[3].message
    assert "مكررة داخل الملف" in preview.rows[4].message
    assert "بالفعل" in preview.rows[6].message
    assert _counts(app) == before_counts
    with app.db.read() as session:
        assert (
            session.scalar(
                select(func.count())
                .select_from(Batch)
                .where(Batch.product_id == product_a)
            )
            == 0
        )

    result = app.inventory.import_opening_balance_file(actor, path=path)
    assert result.created_count == 2
    assert result.valid_count == 2
    assert result.error_count == 5
    assert [row.status for row in result.rows[:2]] == ["created", "created"]
    assert result.rows[0].cost == "12.75"

    detail_a = app.catalog.get_product(product_a, actor=actor)
    assert detail_a.on_hand == Quantity("25")
    assert detail_a.cost_wac == Money("12.75")
    detail_b = app.catalog.get_product(product_b, actor=actor)
    assert detail_b.on_hand == Quantity("20")
    assert detail_b.cost_wac == Money("12.50")

    with app.db.read() as session:
        movement = session.scalar(
            select(StockMovement)
            .join(Batch, Batch.id == StockMovement.batch_id)
            .where(Batch.product_id == product_a, Batch.batch_no == "CSV-1")
        )
        assert movement is not None
        assert movement.movement_type == "import_opening"
        assert movement.ref_type == "opening_balance"
        assert "رصيد أول المدة — استيراد من opening.csv" in movement.reason
        assert movement.reason.endswith("— جرد")

    assert _counts(app) == before_counts
    assert app.purchasing.list_suppliers(actor=actor)[0].balance == supplier_balance
    valid, message = app.inventory.integrity_check(actor=actor)
    assert valid, message

    # Re-importing the same file must not create duplicate batches.
    again = app.inventory.import_opening_balance_file(actor, path=path)
    assert again.created_count == 0
    assert again.valid_count == 0
    assert again.error_count == 7
    assert app.catalog.get_product(product_a, actor=actor).on_hand == Quantity("25")


def test_xlsx_import_header_errors_and_permissions(
    container: object, admin: object, workspace: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    assert hasattr(workspace, "exports")
    exports = cast(Path, workspace.exports)  # type: ignore[attr-defined]
    product_id = add_product(app, actor, barcode="812001", name="صنف إكسل")
    path = _write_xlsx(
        exports / "opening.xlsx",
        [
            "الباركود",
            "الكمية الافتتاحية",
            "تاريخ الصلاحية",
            "رقم التشغيلة",
            "سعر الشراء",
            "ملاحظات",
        ],
        [["812001", 7, date(2035, 5, 20), "XL-1", 4.5, "ملف إكسل"]],
    )
    preview = app.inventory.preview_opening_balance_file(actor, path=path)
    assert preview.valid_count == 1
    assert preview.rows[0].expiry_date == "2035-05-20"
    assert preview.rows[0].qty == "7"

    result = app.inventory.import_opening_balance_file(actor, path=path)
    assert result.created_count == 1
    detail = app.catalog.get_product(product_id, actor=actor)
    assert detail.on_hand == Quantity("7")
    assert detail.cost_wac == Money("4.50")
    with app.db.read() as session:
        movement = session.scalar(
            select(StockMovement).where(StockMovement.product_id == product_id)
        )
        assert movement is not None
        assert "opening.xlsx" in movement.reason
        assert "ملف إكسل" in movement.reason

    missing_batch = _write_xlsx(
        exports / "missing-batch.xlsx",
        ["الباركود", "الكمية", "تاريخ الصلاحية", "التكلفة"],
        [["812001", 1, "2035-05-20", "2"]],
    )
    with pytest.raises(ValidationError) as caught_batch:
        app.inventory.preview_opening_balance_file(actor, path=missing_batch)
    assert "رقم التشغيلة" in caught_batch.value.message_ar

    missing_id = _write_xlsx(
        exports / "missing-id.xlsx",
        ["الكمية", "تاريخ الصلاحية", "التشغيلة", "التكلفة"],
        [["1", "2035-05-20", "B", "2"]],
    )
    with pytest.raises(ValidationError) as caught_id:
        app.inventory.preview_opening_balance_file(actor, path=missing_id)
    assert "الباركود" in caught_id.value.message_ar

    headers_only = _write_xlsx(
        exports / "empty.xlsx",
        ["الباركود", "الكمية", "تاريخ الصلاحية", "التشغيلة", "التكلفة"],
        [],
    )
    with pytest.raises(ValidationError):
        app.inventory.preview_opening_balance_file(actor, path=headers_only)

    unsupported = exports / "opening.txt"
    unsupported.write_text("x", encoding="utf-8")
    with pytest.raises(ValidationError):
        app.inventory.preview_opening_balance_file(actor, path=unsupported)

    cashier_actor = cashier(app, actor)
    with pytest.raises(PermissionDeniedError) as caught_preview:
        app.inventory.preview_opening_balance_file(cashier_actor, path=path)
    assert caught_preview.value.permission == INVENTORY_ADJUST
    with pytest.raises(PermissionDeniedError) as caught_import:
        app.inventory.import_opening_balance_file(cashier_actor, path=path)
    assert caught_import.value.permission == INVENTORY_ADJUST


def test_movement_type_text_labels_opening_balance() -> None:
    assert movement_type_text("import_opening") == "رصيد أول المدة"
    assert movement_type_text("purchase") == "شراء"
    assert movement_type_text("unknown-code") == "unknown-code"


def test_inventory_dialog_and_page_show_opening_balance(
    qtbot: object, container: object, admin: object, workspace: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    assert hasattr(workspace, "exports")
    exports = cast(Path, workspace.exports)  # type: ignore[attr-defined]
    product_id = add_product(app, actor, barcode="813001", name="صنف واجهة الرصيد")

    batch_dialog = OpeningBatchDialog(app)
    assert hasattr(qtbot, "addWidget")
    qtbot.addWidget(batch_dialog)  # type: ignore[attr-defined]
    batch_dialog.selected_product_id = product_id
    batch_dialog.product_label.setText("صنف واجهة الرصيد")
    batch_dialog.quantity.setText("9")
    batch_dialog.expiry.set_iso("2035-12-31")
    batch_dialog.batch_no.setText("UI-OPEN")
    batch_dialog.unit_cost.setText("7.5")
    batch_dialog.note.setText("إدخال واجهة")
    batch_dialog.on_accept()
    assert batch_dialog.created is not None
    assert batch_dialog.created.batch_no == "UI-OPEN"
    assert batch_dialog.created.quantity == Quantity("9")

    csv_path = _write_csv(
        exports / "ui-opening.csv",
        ["الباركود", "الكمية", "تاريخ الصلاحية", "التشغيلة", "التكلفة"],
        [["813001", "4", "2036-01-15", "UI-CSV", "8.25"]],
    )
    import_dialog = OpeningImportDialog(app)
    qtbot.addWidget(import_dialog)  # type: ignore[attr-defined]
    import_dialog.path.setText(str(csv_path))
    import_dialog._preview()
    assert import_dialog.table.rowCount() == 1
    assert import_dialog.table.item(0, 7).text() == "صالح"
    assert "1" in import_dialog.summary.text()
    import_dialog.on_accept()
    assert import_dialog.imported is not None
    assert import_dialog.imported.created_count == 1

    app.settings.update(actor, {"catalog.auto_check_enabled": False})
    main = MainWindow(app)
    qtbot.addWidget(main)  # type: ignore[attr-defined]
    main.show()
    main.open_page("inventory")
    page = main.current_page()
    assert isinstance(page, InventoryPage)
    assert page.opening_button.isVisible() is True
    assert "رصيد أول المدة" in page.opening_button.text()
    assert page.import_opening_button.isVisible() is True

    movements_dialog = MovementsDialog(app)
    qtbot.addWidget(movements_dialog)  # type: ignore[attr-defined]
    assert movements_dialog.table.rowCount() >= 2
    assert movements_dialog.table.item(0, 4).text() == "رصيد أول المدة"

    main.open_page("stocktake")
    stocktake_page = main.current_page()
    assert isinstance(stocktake_page, StocktakePage)
    stocktake_page.refresh()
    assert stocktake_page.opening_button.isVisible() is True
    assert stocktake_page.opening_import_button.isVisible() is True
    assert "رصيد أول المدة" in stocktake_page.opening_button.text()


def test_opening_buttons_are_hidden_for_cashier(
    qtbot: object, container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    add_product(app, actor, barcode="813002", name="صنف صلاحيات")
    app.actor = cashier(app, actor)
    main = MainWindow(app)
    assert hasattr(qtbot, "addWidget")
    qtbot.addWidget(main)  # type: ignore[attr-defined]
    main.show()

    main.open_page("inventory")
    inventory_page = main.current_page()
    assert isinstance(inventory_page, InventoryPage)
    assert inventory_page.opening_button.isVisible() is False
    assert inventory_page.import_opening_button.isVisible() is False

    main.open_page("stocktake")
    stocktake_page = main.current_page()
    assert isinstance(stocktake_page, StocktakePage)
    stocktake_page.refresh()
    assert stocktake_page.opening_button.isVisible() is False
    assert stocktake_page.opening_import_button.isVisible() is False
