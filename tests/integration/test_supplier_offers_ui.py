"""UI tests for supplier discount offers, comparison and planning grouping."""

from __future__ import annotations

from typing import cast

import pytest
from PySide6.QtCore import QItemSelectionModel
from PySide6.QtWidgets import QDialog
from sqlalchemy import select
from tests.support import add_product, add_supplier, user_with_role

from pharmadesk.application.permissions import Actor
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.domain.money import Money
from pharmadesk.infrastructure.persistence.models import (
    PurchaseInvoice,
    PurchaseItem,
)
from pharmadesk.ui import widgets as widgets_ui
from pharmadesk.ui.main_window import MainWindow
from pharmadesk.ui.pages import planning as planning_ui
from pharmadesk.ui.pages import suppliers as suppliers_ui
from pharmadesk.ui.pages.planning import PlanningPage, SupplierComparisonDialog
from pharmadesk.ui.pages.suppliers import (
    SupplierOfferDialog,
    SupplierOffersDialog,
    SuppliersPage,
)


def _app(container: object) -> AppContainer:
    assert isinstance(container, AppContainer)
    return container


def _actor(admin: object) -> Actor:
    assert isinstance(admin, Actor)
    return admin


def _offer(
    app: AppContainer,
    actor: Actor,
    *,
    supplier_id: int,
    product_id: int,
    discount_bp: int,
    cost: str | None = None,
) -> int:
    return app.purchasing.record_supplier_offer(
        actor,
        supplier_id=supplier_id,
        product_id=product_id,
        discount_bp=discount_bp,
        lowest_unit_cost_base=Money(cost) if cost is not None else None,
        purchase_date="2026-12-15",
        notes="عرض اختبار",
    )


def _seed_planning_offers(app: AppContainer, actor: Actor) -> dict[str, int]:
    united = add_supplier(app, actor, name="المتحدة")
    other = add_supplier(app, actor, name="مورد آخر")
    first = add_product(
        app, actor, name="صنف واجهة العروض 1", barcode="921001", min_stock="10"
    )
    second = add_product(
        app, actor, name="صنف واجهة العروض 2", barcode="921002", min_stock="10"
    )
    _offer(app, actor, supplier_id=other, product_id=first, discount_bp=1500, cost="90")
    _offer(app, actor, supplier_id=united, product_id=first, discount_bp=2200, cost="75")
    _offer(app, actor, supplier_id=united, product_id=second, discount_bp=1000, cost="95")
    _offer(app, actor, supplier_id=other, product_id=second, discount_bp=2500, cost="80")
    return {
        "united": united,
        "other": other,
        "first": first,
        "second": second,
    }


@pytest.fixture()
def window(qtbot: object, container: object, admin: object) -> MainWindow:
    del admin
    app = _app(container)
    main = MainWindow(app)
    assert hasattr(qtbot, "addWidget")
    qtbot.addWidget(main)  # type: ignore[attr-defined]
    main.show()
    return main


def _row_index_for(page: PlanningPage, product_id: int) -> int:
    return next(
        index
        for index, row in enumerate(page._rows)
        if row.product_id == product_id
    )


def test_planning_shows_best_offer_and_opens_comparison(
    window: MainWindow, container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    seeded = _seed_planning_offers(app, actor)
    window.open_page("planning")
    page = cast(PlanningPage, window.current_page())
    assert isinstance(page, PlanningPage)

    assert page._offer_column == 12
    header = page.table.horizontalHeaderItem(page._offer_column)
    assert header is not None and header.text() == "أفضل مورد (الخصم)"
    row_index = _row_index_for(page, seeded["first"])
    offer_cell = page.table.item(row_index, page._offer_column)
    assert offer_cell is not None
    assert offer_cell.text() == "المتحدة — خصم 22%"
    assert "عدد الموردين بعروض: 2" in offer_cell.toolTip()

    # Clicking a non-offer column does nothing; clicking the offer or product
    # cell opens the comparison dialog (its modal loop is stubbed here).
    page._last_comparison_dialog = None
    page._cell_clicked(page.table.model().index(row_index, 0))
    assert page._last_comparison_dialog is None
    called: list[SupplierComparisonDialog] = []

    def fake_exec(self: SupplierComparisonDialog) -> int:
        called.append(self)
        return 0

    original_exec = SupplierComparisonDialog.exec
    SupplierComparisonDialog.exec = fake_exec  # type: ignore[method-assign]
    try:
        page._cell_clicked(page.table.model().index(row_index, page._offer_column))
    finally:
        SupplierComparisonDialog.exec = original_exec  # type: ignore[method-assign]
    assert len(called) == 1
    assert called[0].product_id == seeded["first"]
    assert called[0].table.rowCount() == 2
    assert called[0].table.item(0, 1) is not None
    assert called[0].table.item(0, 1).text() == "المتحدة"  # type: ignore[union-attr]
    assert page._last_comparison_dialog is called[0]


def test_supplier_comparison_dialog_respects_cost_permission(
    qtbot: object, container: object, admin: object
) -> None:
    app = _app(container)
    owner = _actor(admin)
    seeded = _seed_planning_offers(app, owner)
    product_name = "صنف واجهة العروض 1"

    owner_dialog = SupplierComparisonDialog(app, seeded["first"], product_name)
    qtbot.addWidget(cast(QDialog, owner_dialog))  # type: ignore[attr-defined]
    assert owner_dialog.show_cost is True
    assert owner_dialog.table.columnCount() == 8
    headers = [
        owner_dialog.table.horizontalHeaderItem(column).text()  # type: ignore[union-attr]
        for column in range(owner_dialog.table.columnCount())
    ]
    assert "أقل تكلفة شراء" in headers
    assert owner_dialog.table.rowCount() == 2
    assert owner_dialog.table.item(0, 1).text() == "المتحدة"  # type: ignore[union-attr]
    assert owner_dialog.table.item(0, 2).text() == "22%"  # type: ignore[union-attr]
    assert owner_dialog.table.item(1, 1).text() == "مورد آخر"  # type: ignore[union-attr]
    assert owner_dialog.table.item(1, 2).text() == "15%"  # type: ignore[union-attr]
    cost_cell = owner_dialog.table.item(0, 4)
    assert cost_cell is not None and "75.00" in cost_cell.text()
    best_item = owner_dialog.table.item(0, 1)
    assert best_item is not None and best_item.font().bold()
    assert "المتحدة" in owner_dialog.summary.text()
    assert "22%" in owner_dialog.summary.text()

    storekeeper = user_with_role(
        app, owner, username="cmp_ui_store", role_code="STOREKEEPER"
    )
    app.actor = storekeeper
    try:
        masked = SupplierComparisonDialog(app, seeded["first"], product_name)
        qtbot.addWidget(cast(QDialog, masked))  # type: ignore[attr-defined]
        assert masked.show_cost is False
        assert masked.table.columnCount() == 7
        masked_headers = [
            masked.table.horizontalHeaderItem(column).text()  # type: ignore[union-attr]
            for column in range(masked.table.columnCount())
        ]
        assert "أقل تكلفة شراء" not in masked_headers
        assert masked.table.rowCount() == 2
        assert masked.table.item(0, 1).text() == "المتحدة"  # type: ignore[union-attr]
        assert masked.table.item(0, 2).text() == "22%"  # type: ignore[union-attr]
    finally:
        app.actor = owner

    plain = add_product(app, owner, name="صنف بلا عروض واجهة", barcode="921099", min_stock="5")
    empty = SupplierComparisonDialog(app, plain, "صنف بلا عروض واجهة")
    qtbot.addWidget(cast(QDialog, empty))  # type: ignore[attr-defined]
    assert empty.table.rowCount() == 0
    assert "لا توجد عروض" in empty.summary.text()


def test_planning_group_button_creates_drafts_by_best_supplier(
    monkeypatch: pytest.MonkeyPatch,
    window: MainWindow,
    container: object,
    admin: object,
) -> None:
    app = _app(container)
    actor = _actor(admin)
    seeded = _seed_planning_offers(app, actor)
    no_offer = add_product(
        app, actor, name="صنف بلا عرض للتجميع", barcode="921003", min_stock="10"
    )
    window.open_page("planning")
    page = cast(PlanningPage, window.current_page())
    assert isinstance(page, PlanningPage)
    assert page.group_button.text() == "تجميع حسب المورد الأفضل"
    assert page.group_button.isVisible()

    infos: list[tuple[str, str]] = []
    exceptions: list[str] = []
    warnings: list[tuple[str, str]] = []
    monkeypatch.setattr(planning_ui, "info", lambda _p, t, m: infos.append((t, m)))
    monkeypatch.setattr(planning_ui, "warning", lambda _p, t, m: warnings.append((t, m)))
    monkeypatch.setattr(
        widgets_ui, "show_exception", lambda _p, exc: exceptions.append(str(exc))
    )
    navigated: list[tuple[str, int]] = []
    page.navigate_requested.connect(lambda key, ident: navigated.append((key, ident)))

    for product_id in (seeded["first"], seeded["second"]):
        row_index = _row_index_for(page, product_id)
        page.table.selectionModel().select(
            page.table.model().index(row_index, 0),
            QItemSelectionModel.SelectionFlag.Select
            | QItemSelectionModel.SelectionFlag.Rows,
        )
    page._group_by_best_supplier()
    assert len(infos) == 1
    assert "أُنشئت 2 مسودة" in infos[0][1]
    assert "غير مرحّلة" in infos[0][1]
    assert not exceptions and not warnings
    assert len(navigated) == 1 and navigated[0][0] == "purchases"

    with app.db.read() as session:
        drafts = list(
            session.scalars(
                select(PurchaseInvoice).where(PurchaseInvoice.status == "draft")
            ).all()
        )
        assert len(drafts) == 2
        by_supplier: dict[int, set[int]] = {}
        for invoice in drafts:
            items = session.scalars(
                select(PurchaseItem).where(PurchaseItem.invoice_id == invoice.id)
            ).all()
            by_supplier[int(invoice.supplier_id)] = {int(item.product_id) for item in items}
    assert by_supplier == {
        seeded["united"]: {seeded["first"]},
        seeded["other"]: {seeded["second"]},
    }

    # A row without a recorded offer aborts with a clear error and no new draft.
    page.refresh()
    row_index = _row_index_for(page, no_offer)
    page.table.clearSelection()
    page.table.selectionModel().select(
        page.table.model().index(row_index, 0),
        QItemSelectionModel.SelectionFlag.Select
        | QItemSelectionModel.SelectionFlag.Rows,
    )
    page._group_by_best_supplier()
    assert exceptions and "صنف بلا عرض للتجميع" in exceptions[0]
    with app.db.read() as session:
        assert (
            len(
                list(
                    session.scalars(
                        select(PurchaseInvoice).where(PurchaseInvoice.status == "draft")
                    ).all()
                )
            )
            == 2
        )


def test_supplier_offer_dialog_add_edit_and_validation(
    qtbot: object,
    monkeypatch: pytest.MonkeyPatch,
    container: object,
    admin: object,
) -> None:
    app = _app(container)
    owner = _actor(admin)
    supplier = add_supplier(app, owner, name="مورد حوار العرض")
    product = add_product(app, owner, name="صنف حوار العرض", barcode="921010")

    dialog = SupplierOfferDialog(app, supplier_id=supplier)
    qtbot.addWidget(cast(QDialog, dialog))  # type: ignore[attr-defined]
    assert dialog.supplier.currentData() == supplier
    dialog.product_id = product
    dialog.product_name = "صنف حوار العرض"
    dialog.product_label.setText(dialog.product_name)
    dialog.discount.setText("22")
    dialog.cost.set_money(Money("78"))
    dialog.offer_date.set_iso("2026-12-15")
    dialog.notes.setText("عرض واجهة")
    dialog.on_accept()
    assert dialog.saved is True
    rows = app.purchasing.list_supplier_offers(owner, product_id=product)
    assert len(rows) == 1
    assert rows[0].best_discount_bp == 2200
    assert rows[0].lowest_unit_cost_base == Money("78")
    assert rows[0].last_purchase_date == "2026-12-15"
    assert rows[0].notes == "عرض واجهة"
    assert rows[0].source == "manual"

    warnings: list[tuple[str, str]] = []
    monkeypatch.setattr(
        suppliers_ui, "warning", lambda _p, t, m: warnings.append((t, m))
    )

    invalid = SupplierOfferDialog(app, supplier_id=supplier)
    qtbot.addWidget(cast(QDialog, invalid))  # type: ignore[attr-defined]
    invalid.product_id = product
    invalid.discount.setText("101")
    invalid.on_accept()
    assert invalid.saved is False
    assert warnings and "نسبة الخصم" in warnings[-1][1]

    missing_product = SupplierOfferDialog(app, supplier_id=supplier)
    qtbot.addWidget(cast(QDialog, missing_product))  # type: ignore[attr-defined]
    missing_product.discount.setText("10")
    missing_product.on_accept()
    assert missing_product.saved is False
    assert warnings and "اختر الصنف" in warnings[-1][1]

    edit = SupplierOfferDialog(app, offer=rows[0])
    qtbot.addWidget(cast(QDialog, edit))  # type: ignore[attr-defined]
    assert edit.supplier.isEnabled() is False
    assert edit.discount.text() == "22%"
    assert edit.notes.text() == "عرض واجهة"
    edit.discount.setText("25")
    edit.cost.set_money(Money("70"))
    edit.notes.setText("عرض محدث")
    edit.on_accept()
    assert edit.saved is True
    updated = app.purchasing.list_supplier_offers(owner, product_id=product)
    assert len(updated) == 1
    assert updated[0].id == rows[0].id
    assert updated[0].best_discount_bp == 2500
    assert updated[0].lowest_unit_cost_base == Money("70")
    assert updated[0].notes == "عرض محدث"


def test_supplier_offers_dialog_lists_filters_and_deletes(
    qtbot: object,
    monkeypatch: pytest.MonkeyPatch,
    container: object,
    admin: object,
) -> None:
    app = _app(container)
    owner = _actor(admin)
    supplier_a = add_supplier(app, owner, name="مورد قائمة أ")
    supplier_b = add_supplier(app, owner, name="مورد قائمة ب")
    first = add_product(app, owner, name="صنف قائمة 1", barcode="921020")
    second = add_product(app, owner, name="صنف قائمة 2", barcode="921021")
    _offer(app, owner, supplier_id=supplier_a, product_id=first, discount_bp=2200, cost="78")
    _offer(app, owner, supplier_id=supplier_b, product_id=second, discount_bp=1200, cost="88")

    dialog = SupplierOffersDialog(app)
    qtbot.addWidget(cast(QDialog, dialog))  # type: ignore[attr-defined]
    assert dialog.show_cost is True
    headers = [
        dialog.table.horizontalHeaderItem(column).text()  # type: ignore[union-attr]
        for column in range(dialog.table.columnCount())
    ]
    assert "أقل تكلفة شراء" in headers
    assert dialog.table.rowCount() == 2
    assert "عدد العروض: 2" in dialog.summary.text()

    # Filtering by supplier limits the table to that supplier's offers.
    index = dialog.supplier_filter.findData(supplier_a)
    assert index >= 0
    dialog.supplier_filter.setCurrentIndex(index)
    assert dialog.table.rowCount() == 1
    assert dialog.table.item(0, 0).text() == "مورد قائمة أ"  # type: ignore[union-attr]
    assert "عدد العروض: 1" in dialog.summary.text()

    # Storekeepers can post but the cost column is hidden, not zeroed.
    storekeeper = user_with_role(
        app, owner, username="offers_ui_store", role_code="STOREKEEPER"
    )
    app.actor = storekeeper
    try:
        masked = SupplierOffersDialog(app)
        qtbot.addWidget(cast(QDialog, masked))  # type: ignore[attr-defined]
        assert masked.show_cost is False
        masked_headers = [
            masked.table.horizontalHeaderItem(column).text()  # type: ignore[union-attr]
            for column in range(masked.table.columnCount())
        ]
        assert "أقل تكلفة شراء" not in masked_headers
        assert masked.table.rowCount() == 2
        assert masked.add_button.isHidden() is False
    finally:
        app.actor = owner

    accountant = user_with_role(
        app, owner, username="offers_ui_acct", role_code="ACCOUNTANT"
    )
    app.actor = accountant
    try:
        readonly = SupplierOffersDialog(app)
        qtbot.addWidget(cast(QDialog, readonly))  # type: ignore[attr-defined]
        assert readonly.show_cost is True
        assert readonly.add_button.isHidden() is True
        assert readonly.edit_button.isHidden() is True
        assert readonly.delete_button.isHidden() is True
    finally:
        app.actor = owner

    # Delete via the dialog removes the row after confirmation.
    monkeypatch.setattr(suppliers_ui, "confirm", lambda *_args, **_kwargs: True)
    errors: list[str] = []
    monkeypatch.setattr(
        widgets_ui, "show_exception", lambda _p, exc: errors.append(str(exc))
    )
    widgets_ui.select_table_row(dialog.table, 0)
    dialog._delete()
    assert not errors
    assert dialog.table.rowCount() == 0
    remaining = app.purchasing.list_supplier_offers(owner)
    assert len(remaining) == 1
    assert remaining[0].supplier_id == supplier_b
    assert remaining[0].product_id == second


def test_suppliers_page_offers_button_opens_offers_dialog(
    window: MainWindow, container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    supplier = add_supplier(app, actor, name="مورد زر العروض")
    product = add_product(app, actor, name="صنف زر العروض", barcode="921030")
    _offer(app, actor, supplier_id=supplier, product_id=product, discount_bp=1800, cost="82")
    window.open_page("suppliers")
    page = cast(SuppliersPage, window.current_page())
    assert isinstance(page, SuppliersPage)
    assert page.offers_button.text() == "عروض الأسعار"
    assert page.offers_button.isVisible()

    widgets_ui.select_table_row(page.table, 0)
    captured: list[SupplierOffersDialog] = []
    original_exec = SupplierOffersDialog.exec
    SupplierOffersDialog.exec = (  # type: ignore[method-assign]
        lambda self: captured.append(self) or 0
    )
    try:
        page._offers()
    finally:
        SupplierOffersDialog.exec = original_exec  # type: ignore[method-assign]
    assert len(captured) == 1
    assert captured[0].supplier_filter.currentData() == supplier
    assert captured[0].table.rowCount() == 1
