"""Quick stocktake mode: barcode onboarding, inline edits and atomic posting."""

from __future__ import annotations

import pytest
from sqlalchemy import func, select
from tests.support import add_product, add_supplier, stock_in

from pharmadesk.application.dto import QuickOpeningLineInput
from pharmadesk.application.errors import ValidationError
from pharmadesk.application.permissions import Actor
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.domain.quantity import Quantity
from pharmadesk.infrastructure.persistence.models import (
    AuditLog,
    Batch,
    CashMovement,
    PurchaseInvoice,
    StockMovement,
    SupplierLedger,
)
from pharmadesk.ui.main_window import MainWindow
from pharmadesk.ui.pages.products import ProductDialog
from pharmadesk.ui.pages.stocktake import (
    QuickUnknownBarcodeDialog,
    StocktakePage,
)
from pharmadesk.ui.widgets import QuantityEdit


def _app(container: object) -> AppContainer:
    assert isinstance(container, AppContainer)
    return container


def _actor(admin: object) -> Actor:
    assert isinstance(admin, Actor)
    return admin


def _finance_counts(app: AppContainer) -> dict[str, int]:
    with app.db.read() as session:
        return {
            "invoices": int(
                session.scalar(select(func.count()).select_from(PurchaseInvoice)) or 0
            ),
            "ledger": int(session.scalar(select(func.count()).select_from(SupplierLedger)) or 0),
            "cash": int(session.scalar(select(func.count()).select_from(CashMovement)) or 0),
        }


def _opening_audits(app: AppContainer) -> list[AuditLog]:
    with app.db.read() as session:
        return list(
            session.scalars(
                select(AuditLog)
                .where(AuditLog.action == "inventory.opening_balance")
                .order_by(AuditLog.id)
            ).all()
        )


def test_quick_commit_posts_auto_batches_audit_without_finance(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="820001", name="صنف جرد سريع")
    base_batch = f"OPEN-{app.clock.today().strftime('%Y%m%d')}"
    before = _finance_counts(app)

    first = app.inventory.commit_quick_opening(
        actor,
        lines=[
            QuickOpeningLineInput(
                product_id=product_id,
                quantity=Quantity("2"),
                expiry_date="2035-12-31",
            )
        ],
        note="جرد سريع",
    )

    assert len(first) == 1
    assert first[0].product_id == product_id
    assert first[0].batch_no == base_batch
    assert first[0].expiry_date == "2035-12-31"
    assert first[0].quantity == Quantity("2")
    assert app.catalog.get_product(product_id, actor=actor).on_hand == Quantity("2")
    assert _finance_counts(app) == before
    assert len(_opening_audits(app)) == 1

    with app.db.read() as session:
        batch = session.get(Batch, first[0].batch_id)
        assert batch is not None
        assert batch.supplier_id is None
        assert batch.purchase_item_id is None
        assert batch.batch_no == base_batch
        movement = session.get(StockMovement, first[0].movement_id)
        assert movement is not None
        assert movement.movement_type == "import_opening"
        assert movement.ref_type == "opening_balance"
        assert movement.qty_delta_base == Quantity("2")

    second = app.inventory.commit_quick_opening(
        actor,
        lines=[
            QuickOpeningLineInput(
                product_id=product_id,
                quantity=Quantity("1"),
                expiry_date="2035-12-31",
            )
        ],
    )
    assert second[0].batch_no == f"{base_batch}-2"
    assert app.catalog.get_product(product_id, actor=actor).on_hand == Quantity("3")
    assert _finance_counts(app) == before
    assert len(_opening_audits(app)) == 2
    valid, message = app.inventory.integrity_check(actor=actor)
    assert valid, message


def test_quick_commit_validates_lines(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="820002", name="صنف تحقق")
    with pytest.raises(ValidationError):
        app.inventory.commit_quick_opening(actor, lines=[])
    with pytest.raises(ValidationError):
        app.inventory.commit_quick_opening(
            actor,
            lines=[
                QuickOpeningLineInput(
                    product_id=product_id,
                    quantity=Quantity.zero(),
                    expiry_date="2035-12-31",
                )
            ],
        )
    with pytest.raises(ValidationError):
        app.inventory.commit_quick_opening(
            actor,
            lines=[
                QuickOpeningLineInput(
                    product_id=product_id,
                    quantity=Quantity("1"),
                    expiry_date="2020-01-01",
                )
            ],
        )
    duplicate = QuickOpeningLineInput(
        product_id=product_id,
        quantity=Quantity("1"),
        expiry_date="2035-12-31",
    )
    with pytest.raises(ValidationError):
        app.inventory.commit_quick_opening(actor, lines=[duplicate, duplicate])


def test_quick_mode_scan_increments_and_commits_from_ui(
    qtbot: object, container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_without_stock = add_product(
        app, actor, barcode="820101", name="صنف بلا تشغيلة"
    )
    product_with_stock = add_product(
        app, actor, barcode="820102", name="صنف له رصيد"
    )
    supplier_id = add_supplier(app, actor, name="مورد الجرد السريع")
    stock_in(
        app,
        actor,
        product_with_stock,
        qty="10",
        batch_no="EXISTING-1",
        supplier_id=supplier_id,
    )
    before_finance = _finance_counts(app)
    supplier_balance = app.purchasing.list_suppliers(actor=actor)[0].balance
    before_audits = len(_opening_audits(app))
    app.settings.update(actor, {"catalog.auto_check_enabled": False})

    window = MainWindow(app)
    assert hasattr(qtbot, "addWidget")
    qtbot.addWidget(window)
    window.show()
    window.open_page("stocktake")
    page = window.current_page()
    assert isinstance(page, StocktakePage)
    assert page.modes.tabText(page.quick_mode_index) == "جرد سريع"
    assert page.modes.tabText(page.strict_mode_index) == "جرد صارم"

    page.modes.setCurrentIndex(page.quick_mode_index)
    assert page.opening_button.isVisible() is True
    assert page.opening_import_button.isVisible() is True

    window.simulate_scan("820101")
    assert window.active_key() == "stocktake"
    assert page.quick_table.rowCount() == 1
    assert page.quick_table.item(0, 0).text() == "صنف بلا تشغيلة"
    assert page.quick_table.item(0, 1).text() == "820101"
    assert page.quick_table.item(0, 5).text().startswith("OPEN-")
    entry = page._quick_entries[0]
    assert isinstance(entry.qty_edit, QuantityEdit)
    assert entry.qty_edit.text() == "1"

    # Scanning the same barcode again increments the quantity instead of failing.
    # Reset the assembler so the synthetic burst is not treated as a duplicate
    # within the hardware debounce window.
    window.reload_scanner_config()
    window.simulate_scan("820101")
    assert page.quick_table.rowCount() == 1
    assert page._quick_entries[0].qty_edit is not None
    assert page._quick_entries[0].qty_edit.text() == "2"

    # Inline quantity and expiry edits are used by the commit.
    entry.qty_edit.setText("4")
    assert entry.expiry_edit is not None
    entry.expiry_edit.set_iso("2035-06-30")

    # A product that already has stock and a batch is also accepted by barcode.
    window.simulate_scan("820102")
    assert page.quick_table.rowCount() == 2
    assert page._quick_entries[1].qty_edit is not None
    assert page._quick_entries[1].qty_edit.text() == "1"

    page._commit_quick_opening()

    assert page.quick_table.rowCount() == 0
    assert page._quick_entries == []
    assert app.catalog.get_product(product_without_stock, actor=actor).on_hand == Quantity("4")
    assert app.catalog.get_product(product_with_stock, actor=actor).on_hand == Quantity("11")
    with app.db.read() as session:
        opening_batches = list(
            session.scalars(
                select(Batch)
                .where(
                    Batch.product_id == product_without_stock,
                    Batch.batch_no.like("OPEN-%"),
                )
            ).all()
        )
        assert len(opening_batches) == 1
        assert opening_batches[0].expiry_date == "2035-06-30"
        assert opening_batches[0].qty_on_hand_base == Quantity("4")
        movements = list(
            session.scalars(
                select(StockMovement).where(StockMovement.movement_type == "import_opening")
            ).all()
        )
        assert len(movements) == 2
        assert all(movement.ref_type == "opening_balance" for movement in movements)
    assert len(_opening_audits(app)) == before_audits + 2
    assert _finance_counts(app) == before_finance
    assert app.purchasing.list_suppliers(actor=actor)[0].balance == supplier_balance


def test_quick_unknown_barcode_dialog_and_new_product_prefill(
    qtbot: object, container: object, admin: object
) -> None:
    app = _app(container)
    app.actor = _actor(admin)
    dialog = QuickUnknownBarcodeDialog("820999")
    assert hasattr(qtbot, "addWidget")
    qtbot.addWidget(dialog)
    assert dialog.link_button.text() == "ربط بصنف موجود"
    assert dialog.create_button.text() == "إضافة صنف جديد فورًا"
    dialog.link_button.click()
    assert dialog.choice == "link"

    create_dialog = QuickUnknownBarcodeDialog("820998")
    qtbot.addWidget(create_dialog)
    create_dialog.create_button.click()
    assert create_dialog.choice == "create"

    product_dialog = ProductDialog(app, initial_barcode="820997")
    qtbot.addWidget(product_dialog)
    assert product_dialog.barcode.text() == "820997"


@pytest.mark.parametrize(("width", "height"), [(1366, 768), (1280, 720)])
def test_quick_mode_fits_laptop_screens(
    qtbot: object,
    container: object,
    admin: object,
    width: int,
    height: int,
) -> None:
    app = _app(container)
    actor = _actor(admin)
    add_product(app, actor, barcode="820201", name="صنف شاشة الجرد السريع")
    app.settings.update(actor, {"catalog.auto_check_enabled": False})
    window = MainWindow(app)
    assert hasattr(qtbot, "addWidget")
    qtbot.addWidget(window)
    window.resize(width, height)
    window.show()
    window.open_page("stocktake")
    page = window.current_page()
    assert isinstance(page, StocktakePage)
    page.modes.setCurrentIndex(page.quick_mode_index)
    window.simulate_scan("820201")
    qtbot.wait(30)
    assert page.isVisible() is True
    assert page.width() <= window.stack.width() + 4
    assert page.quick_input.isVisible() is True
    assert page.quick_commit_button.isVisible() is True
    assert page.quick_table.rowCount() == 1
    assert page.quick_table.height() > 0
    assert page.quick_commit_button.width() >= page.quick_commit_button.minimumSizeHint().width()
