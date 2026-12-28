"""Phase 3 UI: planning screen, quantity override, draft creation and editor.

The UI is a thin layer: these tests check that the permission boundary is
respected (no cost column for a storekeeper), that the screen renders the
service plan, that a selected draft is opened in the purchases page, and that
the draft editor can complete batch numbers without posting automatically.
"""

from __future__ import annotations

from typing import cast

from sqlalchemy import select
from tests.support import add_product, stock_in

from pharmadesk.application.dto import PurchaseLineInput, ReplenishmentDraftLine
from pharmadesk.application.permissions import PURCHASES_READ, REPORTS_COST, Actor
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.domain.quantity import Quantity
from pharmadesk.infrastructure.persistence.models import Batch, Product
from pharmadesk.ui.main_window import MainWindow
from pharmadesk.ui.pages.planning import (
    CreatePlanningDraftDialog,
    PlanningPage,
)
from pharmadesk.ui.pages.purchases import DraftEditorDialog, PurchasesPage
from pharmadesk.ui.widgets import selected_id


def _app(container: object) -> AppContainer:
    assert isinstance(container, AppContainer)
    return container


def _actor(value: object) -> Actor:
    assert isinstance(value, Actor)
    return value


def _make_user(app: AppContainer, admin: Actor, username: str, role: str) -> Actor:
    app.auth.create_user(
        admin,
        username=username,
        full_name=username,
        password="StrongPass1",
        role_code=role,
    )
    temporary = app.auth.authenticate(username, "StrongPass1")
    return app.auth.change_own_password(temporary, "StrongPass1", "StrongPass2")


def _low_product(container: object, admin: object) -> tuple[AppContainer, Actor, int]:
    app = _app(container)
    actor = _actor(admin)
    product = add_product(app, actor, name="صنف منخفض", barcode="820001", min_stock="10")
    stock_in(app, actor, product, qty="2", cost="9.50", batch_no="UI-1")
    return app, actor, product


def _planning_draft(app: AppContainer, actor: Actor, product: int) -> tuple[int, int]:
    row = next(row for row in app.replenishment.plan(actor).rows if row.product_id == product)
    result = app.replenishment.create_draft(
        actor,
        supplier_id=row.last_supplier_id or 0,
        lines=[
            ReplenishmentDraftLine(
                product_id=product,
                unit_id=row.purchase_unit_id,
                qty_units=Quantity("8"),
            )
        ],
    )
    return result.invoice_id, row.purchase_unit_id


def test_planning_page_is_registered_and_renders_admin_cost(
    qtbot: object, container: object, admin: object
) -> None:
    app, actor, _product = _low_product(container, admin)
    window = MainWindow(app)
    assert hasattr(qtbot, "addWidget")
    qtbot.addWidget(window)  # type: ignore[attr-defined]
    window.show()
    assert "planning" in window.available_pages()

    window.open_page("planning")
    page = cast(PlanningPage, window.current_page())
    assert page.table.rowCount() == 1
    assert "التكلفة التقديرية" in page._headers
    cost_index = page._headers.index("التكلفة التقديرية")
    # 8 missing units x 9.50 last purchase cost.
    assert page.table.item(0, cost_index).text() == "76.00"
    assert page.create_button.isVisible()
    assert page.create_button.isEnabled()
    assert page.total_card.value.text() == "1"
    assert actor.can(REPORTS_COST)
    window.close()


def test_planning_page_hides_cost_from_storekeeper(
    qtbot: object, container: object, admin: object
) -> None:
    app, owner, _product = _low_product(container, admin)
    storekeeper = _make_user(app, owner, "storekeeper-ui", "STOREKEEPER")
    app.actor = storekeeper

    page = PlanningPage(app)
    assert hasattr(qtbot, "addWidget")
    qtbot.addWidget(page)  # type: ignore[attr-defined]
    page.show()
    page.refresh()

    assert "التكلفة التقديرية" not in page._headers
    assert page.table.rowCount() == 1
    assert page.show_cost is False
    # Storekeepers may plan and create the draft, but never see acquisition cost.
    assert page.create_button.isVisible()
    assert page.create_button.isEnabled()


def test_planning_page_priority_filter_and_empty_state(
    qtbot: object, container: object, admin: object
) -> None:
    app, actor, _product = _low_product(container, admin)
    page = PlanningPage(app)
    assert hasattr(qtbot, "addWidget")
    qtbot.addWidget(page)  # type: ignore[attr-defined]
    page.refresh()
    assert page.table.rowCount() == 1

    page.priority_filter.setCurrentIndex(page.priority_filter.findData("out"))
    assert page.table.rowCount() == 0
    assert page.create_button.isEnabled() is False

    page.search.setText("لا يوجد صنف بهذا الاسم")
    page.priority_filter.setCurrentIndex(page.priority_filter.findData(None))
    page.refresh()
    assert page.table.rowCount() == 0
    assert "لا توجد أصناف تحتاج إعادة شراء" in page.note.text()
    assert actor.can(PURCHASES_READ)


def test_create_planning_draft_dialog_creates_a_reviewable_draft(
    qtbot: object, container: object, admin: object
) -> None:
    app, actor, product = _low_product(container, admin)
    row = next(row for row in app.replenishment.plan(actor).rows if row.product_id == product)
    dialog = CreatePlanningDraftDialog(
        app,
        [row],
        {product: Quantity("8")},
        row.last_supplier_id,
    )
    assert hasattr(qtbot, "addWidget")
    qtbot.addWidget(dialog)  # type: ignore[attr-defined]
    assert dialog.table.rowCount() == 1
    dialog.on_accept()
    assert dialog.draft_result is not None

    detail = app.purchasing.get_invoice(dialog.draft_result.invoice_id, actor=actor)
    assert detail.status == "draft"
    assert detail.lines[0].batch_no == ""
    # Creating the draft never moves stock.
    with app.db.read() as session:
        assert session.get(Product, product).on_hand_base == Quantity("2")
        assert session.scalar(select(Batch).where(Batch.product_id == product)) is not None


def test_draft_editor_completes_batches_without_posting(
    qtbot: object, container: object, admin: object
) -> None:
    app, actor, product = _low_product(container, admin)
    invoice_id, unit_id = _planning_draft(app, actor, product)

    dialog = DraftEditorDialog(app, invoice_id)
    assert hasattr(qtbot, "addWidget")
    qtbot.addWidget(dialog)  # type: ignore[attr-defined]
    assert len(dialog.lines) == 1
    line, product_name, unit_name = dialog.lines[0]
    dialog.lines[0] = (
        PurchaseLineInput(
            product_id=product,
            unit_id=unit_id,
            qty_units=line.qty_units,
            unit_cost=line.unit_cost,
            batch_no="UI-BATCH-1",
            expiry_date="2031-12-31",
            line_discount=line.line_discount,
        ),
        product_name,
        unit_name,
    )
    dialog.on_accept()

    assert dialog.saved is True
    detail = app.purchasing.get_invoice(invoice_id, actor=actor)
    assert detail.status == "draft"
    assert detail.lines[0].batch_no == "UI-BATCH-1"
    with app.db.read() as session:
        assert session.get(Product, product).on_hand_base == Quantity("2")


def test_purchases_page_focus_on_selects_the_created_draft(
    qtbot: object, container: object, admin: object
) -> None:
    app, actor, product = _low_product(container, admin)
    invoice_id, _unit_id = _planning_draft(app, actor, product)

    page = PurchasesPage(app)
    assert hasattr(qtbot, "addWidget")
    qtbot.addWidget(page)  # type: ignore[attr-defined]
    page.refresh()
    page.focus_on(invoice_id)
    assert selected_id(page.table) == invoice_id
