"""Phase 3: smart purchasing and replenishment planning.

The planner is a decision aid, not a forecast.  These tests pin the exact
arithmetic (registered minimum minus sellable stock minus open drafts), the
permission boundary around cost, the refusal to invent a reorder point or a
lead time when data is missing, and the guarantee that creating a planning
draft never moves stock or the supplier ledger.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import func, select
from tests.support import (
    add_product,
    add_supplier,
    cashier,
    open_shift,
    stock_in,
)

from pharmadesk.application.dto import (
    ProductInput,
    PurchaseLineInput,
    ReplenishmentDraftLine,
    ReplenishmentPlan,
    ReplenishmentSuggestion,
    ReturnLineInput,
    UnitInput,
)
from pharmadesk.application.errors import ConflictError, ValidationError
from pharmadesk.application.permissions import (
    PURCHASES_POST,
    PURCHASES_READ,
    REPORTS_COST,
    Actor,
    PermissionDeniedError,
)
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.infrastructure.persistence.models import (
    Batch,
    Product,
    PurchaseInvoice,
    PurchaseItem,
    Supplier,
)


def _app(container: object) -> AppContainer:
    assert isinstance(container, AppContainer)
    return container


def _actor(value: object) -> Actor:
    assert isinstance(value, Actor)
    return value


def _stock(
    app: AppContainer,
    actor: Actor,
    product_id: int,
    *,
    qty: str = "100",
    batch_no: str = "B-001",
    expiry_date: str = "2030-12-31",
    cost: str = "10.00",
    supplier_id: int | None = None,
) -> int:
    """Receive stock and return the supplier id used for the purchase."""
    supplier = supplier_id or add_supplier(app, actor, name=f"مورد {batch_no}")
    stock_in(
        app,
        actor,
        product_id,
        qty=qty,
        batch_no=batch_no,
        expiry_date=expiry_date,
        cost=cost,
        supplier_id=supplier,
    )
    return supplier


def _sell(app: AppContainer, actor: Actor, barcode: str, qty: str) -> int:
    cart = app.pos.new_cart()
    app.pos.scan(actor, cart, barcode, Quantity(qty))
    result = app.sales.post_sale(
        actor,
        cart,
        payment_type="cash",
        tendered=Money("1000"),
    )
    return result.sale_id


def _row(plan: ReplenishmentPlan, product_id: int) -> ReplenishmentSuggestion:
    return next(row for row in plan.rows if row.product_id == product_id)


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


def test_sellable_stock_excludes_expired_and_quarantined(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    today = app.clock.today()

    covered = add_product(app, actor, name="عند الحد", barcode="810001", min_stock="5")
    _stock(app, actor, covered, qty="5", batch_no="AT-1")
    expired = add_product(app, actor, name="منتهي الصلاحية", barcode="810002", min_stock="5")
    _stock(
        app,
        actor,
        expired,
        qty="4",
        batch_no="EX-1",
        expiry_date=(today - timedelta(days=2)).isoformat(),
    )
    quarantined = add_product(app, actor, name="محجور", barcode="810003", min_stock="5")
    _stock(app, actor, quarantined, qty="6", batch_no="QU-1")
    with app.db.transaction() as session:
        batch = session.scalars(select(Batch).where(Batch.product_id == quarantined)).one()
        batch.status = "quarantined"

    plan = app.replenishment.plan(actor)
    ids = {row.product_id for row in plan.rows}

    # A product exactly at its registered threshold needs nothing.
    assert covered not in ids
    # Expired and quarantined quantities are physically present but never sellable.
    expired_row = _row(plan, expired)
    assert expired_row.sellable_base == Quantity.zero()
    assert expired_row.expired_base == Quantity("4")
    assert expired_row.quarantined_base == Quantity.zero()
    assert expired_row.priority == "out"
    assert expired_row.suggested_qty_base == Quantity("5")
    assert "نفد المخزون القابل للبيع" in expired_row.reason

    quarantined_row = _row(plan, quarantined)
    assert quarantined_row.sellable_base == Quantity.zero()
    assert quarantined_row.quarantined_base == Quantity("6")
    assert quarantined_row.expired_base == Quantity.zero()
    assert quarantined_row.priority == "out"
    assert quarantined_row.suggested_qty_base == Quantity("5")


def test_open_drafts_are_deducted_from_the_need(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    product = add_product(app, actor, name="صنف بمسودة", barcode="810010", min_stock="10")
    supplier_a = _stock(app, actor, product, qty="2", batch_no="OD-1")
    supplier_b = add_supplier(app, actor, name="مورد بديل")

    before = _row(app.replenishment.plan(actor), product)
    assert before.sellable_base == Quantity("2")
    assert before.open_draft_base == Quantity.zero()
    assert before.suggested_qty_base == Quantity("8")

    first = app.replenishment.create_draft(
        actor,
        supplier_id=supplier_a,
        lines=[
            ReplenishmentDraftLine(
                product_id=product,
                unit_id=before.purchase_unit_id,
                qty_units=Quantity("5"),
            )
        ],
    )
    middle = _row(app.replenishment.plan(actor), product)
    assert middle.open_draft_base == Quantity("5")
    assert middle.shortfall_base == Quantity("3")
    assert middle.suggested_qty_base == Quantity("3")
    assert first.doc_no in middle.open_draft_docs

    # Open drafts from a different supplier still represent ordered goods that
    # have not arrived, so they are deducted too.
    app.replenishment.create_draft(
        actor,
        supplier_id=supplier_b,
        lines=[
            ReplenishmentDraftLine(
                product_id=product,
                unit_id=before.purchase_unit_id,
                qty_units=Quantity("3"),
            )
        ],
    )
    covered = app.replenishment.plan(actor)
    assert product not in {row.product_id for row in covered.rows}
    assert "لا توجد أصناف تحتاج إعادة شراء" in " ".join(covered.notes)


def test_suggested_quantity_rounds_up_to_a_whole_purchase_unit(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product = app.catalog.create_product(
        actor,
        ProductInput(
            name_ar="صنف بوحدة شراء",
            base_unit_name="قرص",
            min_stock=Quantity("17"),
            retail_price=Money("5"),
            units=(
                UnitInput(
                    name_ar="علبة",
                    factor_to_base=Quantity("10"),
                    retail_price=Money("50"),
                    barcode="810020",
                    is_default_sale=True,
                    is_default_purchase=True,
                ),
            ),
        ),
    )
    _stock(app, actor, product, qty="1", cost="100.00", batch_no="UN-1")

    row = _row(app.replenishment.plan(actor), product)
    assert row.sellable_base == Quantity("10")
    assert row.min_stock_base == Quantity("17")
    # 7 base units are missing; purchases happen in boxes of 10, so one box.
    assert row.suggested_qty_base == Quantity("7")
    assert row.suggested_qty_units == Quantity("1")
    assert row.factor_to_base == Quantity("10")
    assert row.estimated_cost == Money("100.00")


def test_average_sales_is_informational_and_does_not_inflate_the_need(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product = add_product(app, actor, name="صنف يباع", barcode="810030", min_stock="20")
    _stock(app, actor, product, qty="20", batch_no="AV-1")
    open_shift(app, actor)

    sale_id = _sell(app, actor, "810030", "3")
    detail = app.sales.get_sale(sale_id, actor=actor)
    app.sales.return_sale(
        actor,
        sale_id=sale_id,
        lines=[
            ReturnLineInput(
                sale_item_id=detail.lines[0].id,
                qty_units=Quantity("1"),
                disposition="restock",
                inspection_reference="INSP-AV-1",
            )
        ],
        refund_mode="cash",
        reason="مرتجع اختبار التخطيط",
    )

    row = _row(app.replenishment.plan(actor), product)
    # 20 received - 3 sold + 1 restocked = 18 sellable, so the need is 2.
    assert row.sellable_base == Quantity("18")
    assert row.suggested_qty_base == Quantity("2")
    # (3 sold - 1 returned) / 30 days = 0.067 per day.  It is displayed only.
    assert row.avg_daily_sales == Quantity("0.067")
    assert row.net_sold_base == Quantity("2")
    assert row.days_cover is not None
    assert row.history_complete is False
    assert "أقصر من فترة الحساب" in " ".join(app.replenishment.plan(actor).notes)


def test_missing_history_never_invents_average_or_cover(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    no_threshold = add_product(app, actor, name="بلا حد", barcode="810040", min_stock="0")
    out = add_product(app, actor, name="نافد بلا تاريخ", barcode="810041", min_stock="5")

    plan = app.replenishment.plan(actor)
    assert plan.history_start is None
    assert plan.history_complete is False
    assert "لا يوجد سجل مبيعات" in " ".join(plan.notes)

    review = _row(plan, no_threshold)
    assert review.priority == "review"
    assert review.suggested_qty_base == Quantity.zero()
    assert review.suggested_qty_units == Quantity.zero()
    assert review.avg_daily_sales is None
    assert review.days_cover is None
    assert review.net_sold_base is None
    assert "لا يوجد حد إعادة طلب مسجل" in review.reason

    out_row = _row(plan, out)
    assert out_row.priority == "out"
    assert out_row.suggested_qty_base == Quantity("5")
    assert out_row.avg_daily_sales is None
    assert out_row.days_cover is None
    assert out_row.net_sold_base is None


def test_cost_is_visible_only_with_reports_cost(container: object, admin: object) -> None:
    app = _app(container)
    owner = _actor(admin)
    product = add_product(app, actor=owner, name="صنف تكلفة", barcode="810050", min_stock="10")
    supplier = _stock(app, owner, product, qty="2", cost="9.50", batch_no="CO-1")

    admin_row = _row(app.replenishment.plan(owner), product)
    assert admin_row.unit_cost_base == Money("9.50")
    assert admin_row.estimated_cost == Money("76.00")
    assert admin_row.cost_source == "last_purchase"
    assert admin_row.last_supplier_id == supplier

    storekeeper = _make_user(app, owner, "storekeeper1", "STOREKEEPER")
    assert storekeeper.can(PURCHASES_READ) and storekeeper.can(PURCHASES_POST)
    assert not storekeeper.can(REPORTS_COST)
    hidden = _row(app.replenishment.plan(storekeeper), product)
    assert hidden.unit_cost_base is None
    assert hidden.estimated_cost is None
    assert hidden.cost_source == ""

    accountant = _make_user(app, owner, "accountant1", "ACCOUNTANT")
    assert accountant.can(REPORTS_COST) and accountant.can(PURCHASES_READ)
    visible = _row(app.replenishment.plan(accountant), product)
    assert visible.unit_cost_base == Money("9.50")
    assert visible.estimated_cost == Money("76.00")
    # Reading a plan is not permission to create a purchase draft.
    with pytest.raises(PermissionDeniedError) as excinfo:
        app.replenishment.create_draft(
            accountant,
            supplier_id=supplier,
            lines=[
                ReplenishmentDraftLine(
                    product_id=product,
                    unit_id=admin_row.purchase_unit_id,
                    qty_units=Quantity("8"),
                )
            ],
        )
    assert excinfo.value.permission == PURCHASES_POST

    reader = cashier(app, owner)
    with pytest.raises(PermissionDeniedError) as excinfo:
        app.replenishment.plan(reader)
    assert excinfo.value.permission == PURCHASES_READ
    with pytest.raises(PermissionDeniedError):
        app.replenishment.supplier_options(reader)


def test_create_draft_does_not_touch_stock_and_requires_batches_before_posting(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product = add_product(app, actor, name="صنف مسودة", barcode="810060", min_stock="10")
    supplier = _stock(app, actor, product, qty="2", cost="10.00", batch_no="DR-1")
    plan_row = _row(app.replenishment.plan(actor), product)

    with app.db.read() as session:
        on_hand_before = session.get(Product, product).on_hand_base
        batch_count_before = session.scalar(select(func.count(Batch.id)))
        balance_before = session.get(Supplier, supplier).balance

    result = app.replenishment.create_draft(
        actor,
        supplier_id=supplier,
        lines=[
            ReplenishmentDraftLine(
                product_id=product,
                unit_id=plan_row.purchase_unit_id,
                qty_units=Quantity("8"),
            )
        ],
        notes="مسودة اختبار",
    )

    with app.db.read() as session:
        invoice = session.get(PurchaseInvoice, result.invoice_id)
        assert invoice is not None
        assert invoice.status == "draft"
        assert invoice.doc_no == result.doc_no
        item = session.scalars(
            select(PurchaseItem).where(PurchaseItem.invoice_id == invoice.id)
        ).one()
        assert item.batch_no == ""
        assert item.qty_units == Quantity("8")
        assert item.qty_base == Quantity("8")
        assert item.unit_cost_base == Money("10.00")
        assert session.get(Product, product).on_hand_base == on_hand_before
        assert session.scalar(select(func.count(Batch.id))) == batch_count_before
        assert session.get(Supplier, supplier).balance == balance_before

    # A planning draft cannot be posted until every line has a real batch.
    with pytest.raises(ValidationError) as excinfo:
        app.purchasing.post_invoice(actor, result.invoice_id, reason="محاولة ترحيل")
    assert "بلا رقم تشغيلة" in str(excinfo.value)

    # The existing draft editor path can complete the batches and then post.
    app.purchasing.update_draft(
        actor,
        result.invoice_id,
        supplier_id=supplier,
        invoice_date=app.clock.today().isoformat(),
        items=[
            PurchaseLineInput(
                product_id=product,
                unit_id=plan_row.purchase_unit_id,
                qty_units=Quantity("8"),
                unit_cost=Money("10.00"),
                batch_no="DR-NEW",
                expiry_date="2031-01-31",
            )
        ],
        notes="مسودة مكتملة",
        planning_draft=False,
    )
    app.purchasing.post_invoice(actor, result.invoice_id, reason="اعتماد بعد المراجعة")

    with app.db.read() as session:
        detail = app.purchasing.get_invoice(result.invoice_id, actor=actor)
        assert detail.status == "posted"
        assert detail.lines[0].batch_no == "DR-NEW"
        assert session.get(Product, product).on_hand_base == Quantity("10")
        assert session.scalar(select(func.count(Batch.id))) == batch_count_before + 1


def test_duplicate_lines_and_open_drafts_are_rejected(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    product = add_product(app, actor, name="صنف تكرار", barcode="810070", min_stock="10")
    supplier = _stock(app, actor, product, qty="2", batch_no="DP-1")
    other = add_product(app, actor, name="صنف آخر", barcode="810071", min_stock="10")
    _stock(app, actor, other, qty="2", batch_no="DP-2", supplier_id=supplier)
    row = _row(app.replenishment.plan(actor), product)
    other_row = _row(app.replenishment.plan(actor), other)

    with pytest.raises(ValidationError) as excinfo:
        app.replenishment.create_draft(
            actor,
            supplier_id=supplier,
            lines=[
                ReplenishmentDraftLine(
                    product_id=product,
                    unit_id=row.purchase_unit_id,
                    qty_units=Quantity("1"),
                ),
                ReplenishmentDraftLine(
                    product_id=product,
                    unit_id=row.purchase_unit_id,
                    qty_units=Quantity("2"),
                ),
            ],
        )
    assert "تكرار الصنف" in str(excinfo.value)

    first = app.replenishment.create_draft(
        actor,
        supplier_id=supplier,
        lines=[
            ReplenishmentDraftLine(
                product_id=product,
                unit_id=row.purchase_unit_id,
                qty_units=Quantity("1"),
            )
        ],
    )
    with pytest.raises(ConflictError) as excinfo:
        app.replenishment.create_draft(
            actor,
            supplier_id=supplier,
            lines=[
                ReplenishmentDraftLine(
                    product_id=product,
                    unit_id=row.purchase_unit_id,
                    qty_units=Quantity("1"),
                )
            ],
        )
    assert first.doc_no in str(excinfo.value)
    assert "مسودة شراء مفتوحة" in str(excinfo.value)

    # A different product is not blocked; duplication is checked per line.
    second = app.replenishment.create_draft(
        actor,
        supplier_id=supplier,
        lines=[
            ReplenishmentDraftLine(
                product_id=other,
                unit_id=other_row.purchase_unit_id,
                qty_units=Quantity("1"),
            )
        ],
    )
    assert second.invoice_id != first.invoice_id


def test_filters_by_supplier_priority_and_text(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    first = add_product(app, actor, name="أموكسيسيلين", barcode="810080", min_stock="10")
    supplier_a = _stock(app, actor, first, qty="2", batch_no="FL-1")
    second = add_product(app, actor, name="إيبوبروفين", barcode="810081", min_stock="10")
    _stock(app, actor, second, qty="4", batch_no="FL-2")

    by_supplier = app.replenishment.plan(actor, supplier_id=supplier_a)
    assert {row.product_id for row in by_supplier.rows} == {first}
    assert "تصفية المورد" in " ".join(by_supplier.notes)

    by_text = app.replenishment.plan(actor, text="إيبو")
    assert {row.product_id for row in by_text.rows} == {second}

    by_priority = app.replenishment.plan(actor, priority="low")
    assert {row.product_id for row in by_priority.rows} == {first, second}
    assert by_priority.rows[0].priority == "low"

    with pytest.raises(ValidationError):
        app.replenishment.plan(actor, priority="urgent")


def test_empty_plan_has_no_guessed_rows(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    plan = app.replenishment.plan(actor)
    assert plan.rows == ()
    assert plan.total_count == 0
    assert plan.history_start is None
    assert plan.history_complete is False
    assert "لا توجد أصناف تحتاج إعادة شراء" in " ".join(plan.notes)
