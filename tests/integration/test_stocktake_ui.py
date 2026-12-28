"""Stocktake UI: list, blind counting, review, barcode routing and CSV."""

from __future__ import annotations

from typing import cast

import pytest
from sqlalchemy import select
from tests.support import (
    add_product,
    add_supplier,
    cashier,
    open_shift,
    stock_in,
    user_with_role,
)

from pharmadesk.application.errors import ConflictError
from pharmadesk.application.permissions import (
    INVENTORY_STOCKTAKE_POST,
    Actor,
    PermissionDeniedError,
)
from pharmadesk.application.stocktake_service import StocktakeConflictError
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.domain.quantity import Quantity
from pharmadesk.domain.stocktake import REASON_COUNT_ERROR, REASON_OTHER
from pharmadesk.infrastructure.persistence.models import Batch, StockMovement
from pharmadesk.ui.main_window import MainWindow
from pharmadesk.ui.pages.pos import PosPage
from pharmadesk.ui.pages.stocktake import StocktakePage


def _app(container: object) -> AppContainer:
    assert isinstance(container, AppContainer)
    return container


def _window(qtbot: object, app: AppContainer) -> MainWindow:
    main = MainWindow(app)
    assert hasattr(qtbot, "addWidget")
    qtbot.addWidget(main)  # type: ignore[attr-defined]
    main.show()
    return main


def _page(window: MainWindow) -> StocktakePage:
    window.open_page("stocktake")
    page = window.current_page()
    assert isinstance(page, StocktakePage)
    return page


def _seed_batch(
    app: AppContainer,
    actor: Actor,
    *,
    name: str = "باراسيتامول 500 مجم",
    barcode: str = "123456",
    batch_no: str = "B-001",
    qty: str = "100",
) -> tuple[int, int]:
    product_id = add_product(app, actor, name=name, barcode=barcode)
    supplier_id = add_supplier(app, actor, name=f"مورد {barcode}-{batch_no}")
    stock_in(app, actor, product_id, qty=qty, batch_no=batch_no, supplier_id=supplier_id)
    with app.db.read() as session:
        batch = session.scalar(
            select(Batch).where(Batch.product_id == product_id, Batch.batch_no == batch_no)
        )
        assert batch is not None
        return product_id, batch.id


def _qty(app: AppContainer, batch_id: int) -> Quantity:
    with app.db.read() as session:
        batch = session.get(Batch, batch_id)
        assert batch is not None
        return batch.qty_on_hand_base


def _stocktake_movements(app: AppContainer, session_id: int) -> list[StockMovement]:
    with app.db.read() as session:
        return list(
            session.scalars(
                select(StockMovement).where(
                    StockMovement.ref_type == "stocktake",
                    StockMovement.ref_id == session_id,
                )
            ).all()
        )


# 1 --------------------------------------------------------------------------
def test_created_session_appears_in_the_list(
    qtbot: object, container: object, admin: object
) -> None:
    app = _app(container)
    actor = cast(Actor, admin)
    _product_id, _batch_id = _seed_batch(app, actor)
    session_id = app.stocktake.create_session(actor)
    doc_no = app.stocktake.get_session(actor, session_id).session.doc_no

    window = _window(qtbot, app)
    page = _page(window)
    page.refresh()

    assert page.views.currentIndex() == 0
    assert page.table.rowCount() == 1
    assert page.table.item(0, 0).text() == doc_no
    assert page.table.item(0, 4).text() == "جاري العد"
    assert page.table.item(0, 5).text() == "1"
    assert page.table.item(0, 6).text() == "0"
    # Blind: the variance count is hidden by the service, not just the column.
    assert page.table.item(0, 7).text() == "—"
    assert page.stat_total.value.text() == "1"


# 2 --------------------------------------------------------------------------
def test_posted_session_opens_read_only(qtbot: object, container: object, admin: object) -> None:
    app = _app(container)
    actor = cast(Actor, admin)
    _product_id, batch_id = _seed_batch(app, actor)
    session_id = app.stocktake.create_session(actor)
    app.stocktake.count(actor, session_id, batch_id=batch_id, quantity=Quantity("95"))
    app.stocktake.start_review(actor, session_id)
    app.stocktake.set_line_reason(
        actor, session_id, batch_id=batch_id, reason_code=REASON_COUNT_ERROR
    )
    app.stocktake.post(actor, session_id)

    window = _window(qtbot, app)
    page = _page(window)
    page.open_session(session_id)

    assert page.views.currentIndex() == 1
    assert "تم ترحيل" in page.banner.text()
    assert page.count_button.isEnabled() is False
    assert page.post_button.isVisible() is False
    assert page.count_table.rowCount() == 1
    assert page.count_table.item(0, 5).text() == "معدود"


# 3 --------------------------------------------------------------------------
def test_permissions_gate_create_count_review_and_post(
    qtbot: object, container: object, admin: object
) -> None:
    app = _app(container)
    owner = cast(Actor, admin)
    _product_id, batch_id = _seed_batch(app, owner)
    session_id = app.stocktake.create_session(owner)

    cashier_actor = cashier(app, owner)
    app.actor = cashier_actor
    window = _window(qtbot, app)
    assert "stocktake" in window.available_pages()
    page = _page(window)
    page.refresh()
    assert page.new_button.isVisible() is False
    assert page.tabs.isTabVisible(page.review_tab_index) is False

    with pytest.raises(PermissionDeniedError):
        app.stocktake.create_session(cashier_actor)
    with pytest.raises(PermissionDeniedError):
        app.stocktake.count(cashier_actor, session_id, batch_id=batch_id, quantity=Quantity("1"))
    with pytest.raises(PermissionDeniedError):
        app.stocktake.start_review(cashier_actor, session_id)
    with pytest.raises(PermissionDeniedError):
        app.stocktake.post(cashier_actor, session_id)

    # A storekeeper may count, but review, posting, cancelling and CSV wait
    # for an authorised reviewer.
    keeper = user_with_role(
        app, owner, username="keeper1", role_code="STOREKEEPER", full_name="أمين مخزن"
    )
    app.actor = keeper
    keeper_window = _window(qtbot, app)
    keeper_page = _page(keeper_window)
    keeper_page.open_session(session_id)
    assert keeper_page.count_button.isEnabled() is True
    assert keeper_page.tabs.isTabVisible(keeper_page.review_tab_index) is False
    assert keeper_page.post_button.isVisible() is False
    assert keeper_page.cancel_button.isVisible() is False
    with pytest.raises(PermissionDeniedError):
        app.stocktake.start_review(keeper, session_id)
    with pytest.raises(PermissionDeniedError):
        app.stocktake.post(keeper, session_id)


# 4 --------------------------------------------------------------------------
def test_blind_count_hides_expected_quantity_and_variance(
    qtbot: object, container: object, admin: object
) -> None:
    app = _app(container)
    actor = cast(Actor, admin)
    _product_id, batch_id = _seed_batch(app, actor, qty="100")
    session_id = app.stocktake.create_session(actor)
    app.stocktake.count(actor, session_id, batch_id=batch_id, quantity=Quantity("95"))

    detail = app.stocktake.get_session(actor, session_id)
    assert detail.expected_visible is False
    assert all(line.expected_qty is None for line in detail.lines)
    assert all(line.variance_qty is None for line in detail.lines)
    assert detail.session.variance_count == 0
    assert detail.session.gain_value is None and detail.session.loss_value is None
    listed = app.stocktake.list_sessions(actor)
    assert listed[0].variance_count == 0

    window = _window(qtbot, app)
    page = _page(window)
    page.open_session(session_id)
    headers = [
        page.count_table.horizontalHeaderItem(index).text()  # type: ignore[union-attr]
        for index in range(page.count_table.columnCount())
    ]
    assert "المتوقع" not in headers
    assert "الفرق" not in headers
    values = [
        page.count_table.item(row, column).text()
        for row in range(page.count_table.rowCount())
        for column in range(page.count_table.columnCount())
    ]
    assert "100" not in values
    assert page.banner.isVisible() is True
    assert "عد أعمى" in page.banner.text()

    # The authorised reviewer sees the frozen expected value during review.
    app.stocktake.start_review(actor, session_id)
    reviewed = app.stocktake.get_session(actor, session_id)
    assert reviewed.expected_visible is True
    assert reviewed.lines[0].expected_qty == Quantity("100")
    page.open_session(session_id)
    assert page.review_table.item(0, 2).text() == "100"
    assert page.review_table.item(0, 4).text() == "-5"


# 5 --------------------------------------------------------------------------
def test_cost_is_hidden_without_reports_cost(
    qtbot: object, container: object, admin: object
) -> None:
    app = _app(container)
    owner = cast(Actor, admin)
    _product_id, batch_id = _seed_batch(app, owner)
    session_id = app.stocktake.create_session(owner)
    keeper = user_with_role(
        app, owner, username="keeper2", role_code="STOREKEEPER", full_name="أمين مخزن"
    )
    app.stocktake.count(keeper, session_id, batch_id=batch_id, quantity=Quantity("95"))
    app.stocktake.start_review(owner, session_id)
    app.stocktake.set_line_reason(
        owner, session_id, batch_id=batch_id, reason_code=REASON_COUNT_ERROR
    )

    keeper_detail = app.stocktake.get_session(keeper, session_id)
    assert keeper_detail.cost_visible is False
    assert all(line.unit_cost is None for line in keeper_detail.lines)
    assert all(line.variance_value is None for line in keeper_detail.lines)
    assert keeper_detail.session.net_value is None
    with pytest.raises(PermissionDeniedError):
        app.stocktake.export_csv(keeper, session_id)

    owner_detail = app.stocktake.get_session(owner, session_id)
    assert owner_detail.cost_visible is True
    assert owner_detail.lines[0].unit_cost is not None

    app.actor = keeper
    window = _window(qtbot, app)
    page = _page(window)
    assert page.actor.role_code == "STOREKEEPER"
    assert page.actor.can(INVENTORY_STOCKTAKE_POST) is False
    page.refresh()
    assert page.tabs.isTabVisible(page.review_tab_index) is False
    page.open_session(session_id)
    assert page.tabs.isTabVisible(page.review_tab_index) is False


# 6 + 7 ----------------------------------------------------------------------
def test_scan_selects_single_batch_without_counting(
    qtbot: object, container: object, admin: object
) -> None:
    app = _app(container)
    actor = cast(Actor, admin)
    _product_id, batch_id = _seed_batch(app, actor, barcode="555111", batch_no="ONLY-1")
    session_id = app.stocktake.create_session(actor)
    window = _window(qtbot, app)
    page = _page(window)
    page.open_session(session_id)

    window.simulate_scan("555111")
    qtbot.wait(20)  # type: ignore[attr-defined]

    assert page.batch_picker.isVisible() is False
    assert page._selected_batch_id == batch_id
    assert page.barcode_input.text() == ""
    assert page.notes_input.text() == ""
    assert page.quantity_input.text() == ""
    assert page.focusWidget() is page.quantity_input
    detail = app.stocktake.get_session(actor, session_id)
    assert all(line.counted_qty is None for line in detail.lines)


def test_scan_product_with_several_batches_asks_for_a_choice(
    qtbot: object, container: object, admin: object
) -> None:
    app = _app(container)
    actor = cast(Actor, admin)
    product_id = add_product(app, actor, name="أموكسيسيلين", barcode="555222")
    supplier_id = add_supplier(app, actor, name="مورد الأموكسيسيلين")
    stock_in(app, actor, product_id, qty="10", batch_no="AM-1", supplier_id=supplier_id)
    stock_in(app, actor, product_id, qty="20", batch_no="AM-2", supplier_id=supplier_id)
    session_id = app.stocktake.create_session(actor)

    window = _window(qtbot, app)
    page = _page(window)
    page.open_session(session_id)
    window.simulate_scan("555222")

    assert page.batch_picker.isVisible() is True
    assert page.batch_choice.count() == 3  # placeholder + two batches
    assert page.batch_choice.currentData() is None
    assert page._selected_batch_id is None
    detail = app.stocktake.get_session(actor, session_id)
    assert all(line.counted_qty is None for line in detail.lines)

    page.batch_choice.setCurrentIndex(1)
    page._confirm_batch_choice()
    assert page.batch_picker.isVisible() is False
    assert page._selected_batch_id is not None
    # Choosing a batch still records no quantity.
    detail = app.stocktake.get_session(actor, session_id)
    assert all(line.counted_qty is None for line in detail.lines)


# 8 --------------------------------------------------------------------------
def test_recount_keeps_every_attempt(qtbot: object, container: object, admin: object) -> None:
    app = _app(container)
    actor = cast(Actor, admin)
    _product_id, batch_id = _seed_batch(app, actor)
    session_id = app.stocktake.create_session(actor)
    app.stocktake.count(actor, session_id, batch_id=batch_id, quantity=Quantity("98"))
    app.stocktake.count(actor, session_id, batch_id=batch_id, quantity=Quantity("97"))
    app.stocktake.count(actor, session_id, batch_id=batch_id, quantity=Quantity("96"))
    app.stocktake.start_review(actor, session_id)
    app.stocktake.recount_line(actor, session_id, batch_id=batch_id, quantity=Quantity("95"))

    detail = app.stocktake.get_session(actor, session_id)
    assert [attempt.attempt_no for attempt in detail.attempts] == [1, 2, 3, 4]
    assert detail.lines[0].attempt_count == 4
    assert detail.lines[0].counted_qty == Quantity("95")

    window = _window(qtbot, app)
    page = _page(window)
    page.open_session(session_id)
    assert page.attempts_table.rowCount() == 4
    assert page.attempts_table.item(3, 2).text() == "4"


# 9 --------------------------------------------------------------------------
def test_uncounted_lines_are_not_treated_as_zero(
    qtbot: object, container: object, admin: object
) -> None:
    app = _app(container)
    actor = cast(Actor, admin)
    _product_a, batch_a = _seed_batch(app, actor, name="دواء أول", barcode="610001")
    _product_b, batch_b = _seed_batch(
        app, actor, name="دواء ثانٍ", barcode="610002", batch_no="B-002", qty="50"
    )
    session_id = app.stocktake.create_session(actor)
    app.stocktake.count(actor, session_id, batch_id=batch_a, quantity=Quantity("90"))
    app.stocktake.start_review(actor, session_id)
    app.stocktake.set_line_reason(
        actor, session_id, batch_id=batch_a, reason_code=REASON_COUNT_ERROR
    )

    window = _window(qtbot, app)
    page = _page(window)
    page.open_session(session_id)
    assert page.rev_counted.value.text() == "1"
    assert page.rev_uncounted.value.text() == "1"

    result = app.stocktake.post(actor, session_id)
    assert result.movements == 1
    assert _qty(app, batch_b) == Quantity("50")
    assert len(_stocktake_movements(app, session_id)) == 1
    detail = app.stocktake.get_session(actor, session_id)
    uncounted = next(line for line in detail.lines if line.batch_id == batch_b)
    assert uncounted.counted_qty is None


# 10 -------------------------------------------------------------------------
def test_review_shows_variance_and_reason(qtbot: object, container: object, admin: object) -> None:
    app = _app(container)
    actor = cast(Actor, admin)
    _product_id, batch_id = _seed_batch(app, actor, qty="100")
    session_id = app.stocktake.create_session(actor)
    app.stocktake.count(actor, session_id, batch_id=batch_id, quantity=Quantity("105"))
    app.stocktake.start_review(actor, session_id)
    app.stocktake.set_line_reason(
        actor, session_id, batch_id=batch_id, reason_code=REASON_OTHER, note="عبوة إضافية"
    )

    window = _window(qtbot, app)
    page = _page(window)
    page.open_session(session_id)

    assert page.review_table.item(0, 2).text() == "100"
    assert page.review_table.item(0, 3).text() == "105"
    assert page.review_table.item(0, 4).text() == "5"
    assert page.review_table.item(0, 5).text() == "أخرى"
    assert page.review_table.item(0, 6).text() == "عبوة إضافية"
    assert page.rev_gains.value.text() == "1"
    assert page.rev_matches.value.text() == "0"


# 11 + 12 --------------------------------------------------------------------
def test_conflict_blocks_posting_without_partial_movements(
    qtbot: object, container: object, admin: object
) -> None:
    app = _app(container)
    actor = cast(Actor, admin)
    _product_a, batch_a = _seed_batch(app, actor, name="دواء أول", barcode="620001")
    _product_b, batch_b = _seed_batch(
        app, actor, name="دواء ثانٍ", barcode="620002", batch_no="B-002", qty="50"
    )
    session_id = app.stocktake.create_session(actor)
    app.stocktake.count(actor, session_id, batch_id=batch_a, quantity=Quantity("95"))
    app.stocktake.count(actor, session_id, batch_id=batch_b, quantity=Quantity("48"))
    app.stocktake.start_review(actor, session_id)
    for batch_id in (batch_a, batch_b):
        app.stocktake.set_line_reason(
            actor, session_id, batch_id=batch_id, reason_code=REASON_COUNT_ERROR
        )
    app.inventory.adjust(
        actor, batch_id=batch_a, qty_delta=Quantity("-3"), reason="بيع أثناء الجرد"
    )

    window = _window(qtbot, app)
    page = _page(window)
    page.open_session(session_id)
    assert page.conflicts_table.rowCount() == 1
    assert page.conflict_message.text()
    assert page.tabs.currentIndex() == page.conflicts_tab_index

    with pytest.raises(StocktakeConflictError) as caught:
        app.stocktake.post(actor, session_id)
    assert len(caught.value.conflicts) == 1
    assert _stocktake_movements(app, session_id) == []
    assert _qty(app, batch_a) == Quantity("97")
    assert _qty(app, batch_b) == Quantity("50")
    detail = app.stocktake.get_session(actor, session_id)
    assert detail.session.status == "review"
    # The reviewer stayes on the review screen and can re-count.
    assert page.recount_button.isEnabled() is True


# 13 -------------------------------------------------------------------------
def test_posting_twice_is_refused(qtbot: object, container: object, admin: object) -> None:
    app = _app(container)
    actor = cast(Actor, admin)
    _product_id, batch_id = _seed_batch(app, actor)
    session_id = app.stocktake.create_session(actor)
    app.stocktake.count(actor, session_id, batch_id=batch_id, quantity=Quantity("95"))
    app.stocktake.start_review(actor, session_id)
    app.stocktake.set_line_reason(
        actor, session_id, batch_id=batch_id, reason_code=REASON_COUNT_ERROR
    )
    app.stocktake.post(actor, session_id)

    with pytest.raises(ConflictError) as caught:
        app.stocktake.post(actor, session_id)
    assert "بالفعل" in str(caught.value)

    window = _window(qtbot, app)
    page = _page(window)
    page.open_session(session_id)
    assert page.post_button.isVisible() is False
    assert page.count_button.isEnabled() is False


# 14 -------------------------------------------------------------------------
def test_cancel_keeps_the_record_and_does_not_touch_stock(
    qtbot: object, container: object, admin: object
) -> None:
    app = _app(container)
    actor = cast(Actor, admin)
    _product_id, batch_id = _seed_batch(app, actor)
    session_id = app.stocktake.create_session(actor)
    app.stocktake.count(actor, session_id, batch_id=batch_id, quantity=Quantity("80"))
    app.stocktake.cancel(actor, session_id, reason="إعادة جدولة الجرد")

    window = _window(qtbot, app)
    page = _page(window)
    page.refresh()
    assert page.table.rowCount() == 1
    assert page.table.item(0, 4).text() == "ملغي"
    page.open_session(session_id)
    assert "أُلغيت" in page.banner.text()
    assert page.count_button.isEnabled() is False
    assert _qty(app, batch_id) == Quantity("100")
    assert _stocktake_movements(app, session_id) == []
    assert app.stocktake.get_session(actor, session_id).lines[0].counted_qty == Quantity("80")


# 15 -------------------------------------------------------------------------
def test_csv_respects_cost_permission(qtbot: object, container: object, admin: object) -> None:
    app = _app(container)
    owner = cast(Actor, admin)
    _product_id, batch_id = _seed_batch(app, owner)
    keeper = user_with_role(
        app, owner, username="keeper3", role_code="STOREKEEPER", full_name="أمين مخزن"
    )
    # A non-blind session lets the counter export without exposing cost.
    session_id = app.stocktake.create_session(owner, is_blind=False)
    app.stocktake.count(keeper, session_id, batch_id=batch_id, quantity=Quantity("95"))

    keeper_csv = app.stocktake.export_csv(keeper, session_id)
    assert "قيمة الفرق" not in keeper_csv
    owner_csv = app.stocktake.export_csv(owner, session_id)
    assert "قيمة الفرق" in owner_csv
    for header in ("المتوقع", "المعدود", "الفرق", "السبب", "الملاحظات", "الباركود"):
        assert header in keeper_csv

    # A blind session cannot be exported by a counter before review.
    blind_id = app.stocktake.create_session(owner)
    with pytest.raises(PermissionDeniedError):
        app.stocktake.export_csv(keeper, blind_id)


# 16 -------------------------------------------------------------------------
def test_barcode_does_not_leak_into_other_fields(
    qtbot: object, container: object, admin: object
) -> None:
    app = _app(container)
    actor = cast(Actor, admin)
    _product_id, batch_id = _seed_batch(app, actor, barcode="777888", batch_no="LOCK-1")
    session_id = app.stocktake.create_session(actor)
    window = _window(qtbot, app)
    page = _page(window)
    page.open_session(session_id)
    page.notes_input.setText("ملاحظة سابقة")
    page.notes_input.setFocus()

    window.simulate_scan("777888")

    assert page.notes_input.text() == "ملاحظة سابقة"
    assert page.barcode_input.text() == ""
    assert page._selected_batch_id == batch_id
    assert "777888" not in page.notes_input.text()


# 17 -------------------------------------------------------------------------
def test_stocktake_page_does_not_break_pos_routing(
    qtbot: object, container: object, admin: object
) -> None:
    app = _app(container)
    actor = cast(Actor, admin)
    product_id = add_product(app, actor, name="أموكسيسيلين", barcode="888999")
    stock_in(app, actor, product_id)
    open_shift(app, actor)

    window = _window(qtbot, app)
    window.open_page("stocktake")
    # No session is open, so the scan falls through to the existing POS flow.
    window.simulate_scan("888999")

    assert window.active_key() == "pos"
    pos = window.current_page()
    assert isinstance(pos, PosPage)
    assert len(pos.cart.items) == 1
    assert pos.cart.items[0].barcode == "888999"


# 18 -------------------------------------------------------------------------
def test_stocktake_page_fits_1366x768(qtbot: object, container: object, admin: object) -> None:
    app = _app(container)
    actor = cast(Actor, admin)
    _product_id, batch_id = _seed_batch(app, actor)
    session_id = app.stocktake.create_session(actor)
    app.stocktake.count(actor, session_id, batch_id=batch_id, quantity=Quantity("95"))

    window = _window(qtbot, app)
    window.resize(1366, 768)
    page = _page(window)
    page.open_session(session_id)
    qtbot.wait(30)  # type: ignore[attr-defined]

    assert page.isVisible() is True
    assert page.width() <= window.stack.width() + 4
    assert page.count_table.rowCount() == 1
    assert page.count_table.height() > 0
