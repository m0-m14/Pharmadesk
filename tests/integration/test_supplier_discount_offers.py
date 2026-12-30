"""Supplier discount offers: manual CRUD, posting hook, planning and drafts."""

from __future__ import annotations

import pytest
from sqlalchemy import func, select
from tests.support import (
    add_product,
    add_supplier,
    cashier,
    stock_in,
    user_with_role,
)

from pharmadesk.application.dto import PurchaseLineInput, ReplenishmentDraftLine
from pharmadesk.application.errors import NotFoundError, ValidationError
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
    AuditLog,
    Batch,
    Product,
    PurchaseInvoice,
    PurchaseItem,
    Supplier,
    SupplierProductOffer,
)


def _app(container: object) -> AppContainer:
    assert isinstance(container, AppContainer)
    return container


def _actor(admin: object) -> Actor:
    assert isinstance(admin, Actor)
    return admin


def _unit_id(app: AppContainer, actor: Actor, product_id: int) -> int:
    detail = app.catalog.get_product(product_id, actor=actor)
    return next(unit.id for unit in detail.units if unit.is_default_purchase)


def _offer_actions(app: AppContainer) -> list[str]:
    with app.db.read() as session:
        return [
            row.action
            for row in session.scalars(
                select(AuditLog)
                .where(AuditLog.action.like("supplier_offer.%"))
                .order_by(AuditLog.id)
            ).all()
        ]


def test_manual_offer_crud_audit_and_permissions(
    container: object, admin: object
) -> None:
    app = _app(container)
    owner = _actor(admin)
    supplier_a = add_supplier(app, owner, name="مورد عروض أ")
    supplier_b = add_supplier(app, owner, name="مورد عروض ب")
    product = add_product(app, owner, name="صنف عروض", barcode="920001")

    offer_id = app.purchasing.record_supplier_offer(
        owner,
        supplier_id=supplier_a,
        product_id=product,
        discount_bp=2200,
        lowest_unit_cost_base=Money("78"),
        purchase_date="2026-12-01",
        notes="عرض أول",
    )
    rows = app.purchasing.list_supplier_offers(owner)
    assert len(rows) == 1
    first = rows[0]
    assert (first.id, first.supplier_name, first.product_name) == (
        offer_id,
        "مورد عروض أ",
        "صنف عروض",
    )
    assert first.best_discount_bp == 2200
    assert first.last_discount_bp == 2200
    assert first.lowest_unit_cost_base == Money("78")
    assert first.last_unit_cost_base == Money("78")
    assert first.last_purchase_date == "2026-12-01"
    assert first.source == "manual"
    assert first.notes == "عرض أول"

    # Overwriting the same (supplier, product) edits the row and audits update.
    updated_id = app.purchasing.record_supplier_offer(
        owner,
        supplier_id=supplier_a,
        product_id=product,
        discount_bp=2500,
        lowest_unit_cost_base=Money("75"),
        purchase_date="2026-12-05",
        notes="عرض محدث",
    )
    assert updated_id == offer_id
    rows = app.purchasing.list_supplier_offers(owner, product_id=product)
    assert len(rows) == 1
    assert rows[0].best_discount_bp == 2500
    assert rows[0].last_discount_bp == 2500
    assert rows[0].lowest_unit_cost_base == Money("75")
    assert rows[0].notes == "عرض محدث"
    assert _offer_actions(app) == [
        "supplier_offer.create",
        "supplier_offer.update",
    ]

    # Accountants may read and see cost, but cannot write offers.
    accountant = user_with_role(
        app, owner, username="offer_acct", role_code="ACCOUNTANT"
    )
    assert accountant.can(PURCHASES_READ) and accountant.can(REPORTS_COST)
    assert not accountant.can(PURCHASES_POST)
    acct_rows = app.purchasing.list_supplier_offers(accountant)
    assert acct_rows[0].lowest_unit_cost_base == Money("75")
    with pytest.raises(PermissionDeniedError) as excinfo:
        app.purchasing.record_supplier_offer(
            accountant,
            supplier_id=supplier_a,
            product_id=product,
            discount_bp=1000,
        )
    assert excinfo.value.permission == PURCHASES_POST

    # Storekeepers may write offers but never see acquisition costs.
    storekeeper = user_with_role(
        app, owner, username="offer_store", role_code="STOREKEEPER"
    )
    assert storekeeper.can(PURCHASES_POST) and storekeeper.can(PURCHASES_READ)
    assert not storekeeper.can(REPORTS_COST)
    second_id = app.purchasing.record_supplier_offer(
        storekeeper,
        supplier_id=supplier_b,
        product_id=product,
        discount_bp=1000,
        lowest_unit_cost_base=Money("90"),
        notes="عرض أمين المخزن",
    )
    assert isinstance(second_id, int) and second_id != offer_id
    masked = app.purchasing.list_supplier_offers(storekeeper)
    assert len(masked) == 2
    assert all(row.lowest_unit_cost_base is None for row in masked)
    assert all(row.last_unit_cost_base is None for row in masked)
    assert {row.best_discount_bp for row in masked} == {2500, 1000}

    # Cashiers lack purchase read/write permissions entirely.
    reader = cashier(app, owner)
    with pytest.raises(PermissionDeniedError) as excinfo:
        app.purchasing.list_supplier_offers(reader)
    assert excinfo.value.permission == PURCHASES_READ
    with pytest.raises(PermissionDeniedError):
        app.purchasing.record_supplier_offer(
            reader,
            supplier_id=supplier_a,
            product_id=product,
            discount_bp=500,
        )

    # Validation boundaries.
    for bad_discount in (-1, 10001):
        with pytest.raises(ValidationError):
            app.purchasing.record_supplier_offer(
                owner,
                supplier_id=supplier_a,
                product_id=product,
                discount_bp=bad_discount,
            )
    with pytest.raises(ValidationError):
        app.purchasing.record_supplier_offer(
            owner,
            supplier_id=supplier_a,
            product_id=product,
            discount_bp=1000,
            lowest_unit_cost_base=Money("-1"),
        )
    with pytest.raises(ValidationError):
        app.purchasing.record_supplier_offer(
            owner,
            supplier_id=supplier_a,
            product_id=product,
            discount_bp=1000,
            purchase_date="not-a-date",
        )
    with pytest.raises(NotFoundError):
        app.purchasing.record_supplier_offer(
            owner,
            supplier_id=999999,
            product_id=product,
            discount_bp=1000,
        )
    with pytest.raises(NotFoundError):
        app.purchasing.record_supplier_offer(
            owner,
            supplier_id=supplier_a,
            product_id=999999,
            discount_bp=1000,
        )

    # Delete writes an audit row and is not silently idempotent.
    app.purchasing.delete_supplier_offer(owner, offer_id)
    remaining = app.purchasing.list_supplier_offers(owner)
    assert [row.id for row in remaining] == [second_id]
    with pytest.raises(NotFoundError):
        app.purchasing.delete_supplier_offer(owner, offer_id)
    assert _offer_actions(app) == [
        "supplier_offer.create",
        "supplier_offer.update",
        "supplier_offer.create",
        "supplier_offer.delete",
    ]


def test_purchase_posting_tracks_offers_with_discounts(
    container: object, admin: object
) -> None:
    app = _app(container)
    owner = _actor(admin)
    supplier_a = add_supplier(app, owner, name="مورد الشراء أ")
    supplier_b = add_supplier(app, owner, name="مورد الشراء ب")
    product = add_product(
        app, owner, name="صنف خصم شراء", barcode="920002", min_stock="100"
    )
    unit_id = _unit_id(app, owner, product)

    # Line discount: gross 1000, discount 200 -> net 800 (per unit 80, 20%).
    first_invoice = app.purchasing.create_purchase(
        owner,
        supplier_id=supplier_a,
        invoice_date="2026-12-01",
        items=[
            PurchaseLineInput(
                product_id=product,
                unit_id=unit_id,
                qty_units=Quantity("10"),
                unit_cost=Money("100.00"),
                batch_no="O-1",
                expiry_date="2030-12-31",
                line_discount=Money("200"),
            )
        ],
        auto_post=True,
    )
    rows = app.purchasing.list_supplier_offers(
        owner, product_id=product, supplier_id=supplier_a
    )
    assert len(rows) == 1
    assert rows[0].source == "purchase"
    assert rows[0].best_discount_bp == 2000
    assert rows[0].last_discount_bp == 2000
    assert rows[0].lowest_unit_cost_base == Money("80")
    assert rows[0].last_unit_cost_base == Money("80")
    assert rows[0].last_purchase_date == "2026-12-01"

    with app.db.read() as session:
        row = session.get(SupplierProductOffer, rows[0].id)
        assert row is not None
        assert row.last_purchase_invoice_id == first_invoice

    # Invoice discount: gross 1000, invoice discount 100 -> per unit 90 (10%).
    # The highest discount stays 20%, the last discount becomes 10%, and the
    # lowest historically seen cost stays 80.
    second_invoice = app.purchasing.create_purchase(
        owner,
        supplier_id=supplier_a,
        invoice_date="2026-12-10",
        items=[
            PurchaseLineInput(
                product_id=product,
                unit_id=unit_id,
                qty_units=Quantity("10"),
                unit_cost=Money("100.00"),
                batch_no="O-2",
                expiry_date="2031-12-31",
            )
        ],
        discount_total=Money("100"),
        auto_post=True,
    )
    rows = app.purchasing.list_supplier_offers(
        owner, product_id=product, supplier_id=supplier_a
    )
    assert len(rows) == 1
    assert rows[0].best_discount_bp == 2000
    assert rows[0].last_discount_bp == 1000
    assert rows[0].lowest_unit_cost_base == Money("80")
    assert rows[0].last_unit_cost_base == Money("90")
    assert rows[0].last_purchase_date == "2026-12-10"
    with app.db.read() as session:
        row = session.get(SupplierProductOffer, rows[0].id)
        assert row is not None
        assert row.last_purchase_invoice_id == second_invoice

    # A second supplier with a 25% line discount becomes the best offer.
    app.purchasing.create_purchase(
        owner,
        supplier_id=supplier_b,
        invoice_date="2026-12-05",
        items=[
            PurchaseLineInput(
                product_id=product,
                unit_id=unit_id,
                qty_units=Quantity("10"),
                unit_cost=Money("100.00"),
                batch_no="O-3",
                expiry_date="2032-12-31",
                line_discount=Money("250"),
            )
        ],
        auto_post=True,
    )
    comparison = app.purchasing.compare_product_offers(owner, product)
    assert comparison.product_name == "صنف خصم شراء"
    assert [offer.supplier_name for offer in comparison.offers] == [
        "مورد الشراء ب",
        "مورد الشراء أ",
    ]
    assert comparison.offers[0].best_discount_bp == 2500
    assert comparison.offers[0].lowest_unit_cost_base == Money("75")
    assert comparison.offers[1].best_discount_bp == 2000
    assert comparison.offers[1].lowest_unit_cost_base == Money("80")

    # Posting tracks offers in the same transaction with no extra audit rows.
    assert _offer_actions(app) == []
    with app.db.read() as session:
        post_audits = session.scalar(
            select(func.count(AuditLog.id)).where(AuditLog.action == "purchase.post")
        )
        assert post_audits == 3

    plan_row = next(
        row for row in app.replenishment.plan(owner).rows if row.product_id == product
    )
    assert plan_row.best_offer_supplier_id == supplier_b
    assert plan_row.best_offer_supplier_name == "مورد الشراء ب"
    assert plan_row.best_offer_discount_bp == 2500
    assert plan_row.best_offer_unit_cost_base == Money("75")
    assert plan_row.offer_count == 2
    assert plan_row.best_offer_last_date == "2026-12-05"
    assert plan_row.best_offer_source == "purchase"


def test_comparison_ordering_and_planning_masking(
    container: object, admin: object
) -> None:
    app = _app(container)
    owner = _actor(admin)
    product = add_product(
        app, owner, name="صنف مقارنة", barcode="920003", min_stock="10"
    )
    suppliers = {
        name: add_supplier(app, owner, name=f"مورد ترتيب {name}")
        for name in ("A", "B", "C", "D", "E")
    }
    offers = {
        "A": (2500, Money("75")),
        "B": (3000, None),
        "C": (3000, Money("70")),
        "D": (2500, Money("70")),
        "E": (2500, Money("70")),
    }
    for key, (discount_bp, cost) in offers.items():
        app.purchasing.record_supplier_offer(
            owner,
            supplier_id=suppliers[key],
            product_id=product,
            discount_bp=discount_bp,
            lowest_unit_cost_base=cost,
            purchase_date="2026-12-01",
        )
    # Make E newer than D despite identical discount and cost.
    with app.db.transaction() as session:
        rows = {
            int(row.supplier_id): row
            for row in session.scalars(
                select(SupplierProductOffer).where(
                    SupplierProductOffer.product_id == product
                )
            ).all()
        }
        rows[suppliers["D"]].updated_at = "2026-12-05T10:00:00.000000Z"
        rows[suppliers["E"]].updated_at = "2026-12-06T10:00:00.000000Z"

    comparison = app.purchasing.compare_product_offers(owner, product)
    # Highest discount first; at equal discount lower known cost first, then
    # the newest update, then supplier name.
    assert [offer.supplier_name for offer in comparison.offers] == [
        "مورد ترتيب C",
        "مورد ترتيب B",
        "مورد ترتيب E",
        "مورد ترتيب D",
        "مورد ترتيب A",
    ]
    listed = app.purchasing.list_supplier_offers(owner, product_id=product)
    assert [offer.supplier_name for offer in listed] == [
        "مورد ترتيب C",
        "مورد ترتيب B",
        "مورد ترتيب E",
        "مورد ترتيب D",
        "مورد ترتيب A",
    ]

    owner_row = next(
        row for row in app.replenishment.plan(owner).rows if row.product_id == product
    )
    assert owner_row.best_offer_supplier_id == suppliers["C"]
    assert owner_row.best_offer_supplier_name == "مورد ترتيب C"
    assert owner_row.best_offer_discount_bp == 3000
    assert owner_row.best_offer_unit_cost_base == Money("70")
    assert owner_row.offer_count == 5
    assert owner_row.best_offer_source == "manual"

    storekeeper = user_with_role(
        app, owner, username="cmp_store", role_code="STOREKEEPER"
    )
    masked_plan = next(
        row
        for row in app.replenishment.plan(storekeeper).rows
        if row.product_id == product
    )
    assert masked_plan.best_offer_supplier_id == suppliers["C"]
    assert masked_plan.best_offer_discount_bp == 3000
    assert masked_plan.best_offer_unit_cost_base is None
    masked_cmp = app.purchasing.compare_product_offers(storekeeper, product)
    assert [offer.best_discount_bp for offer in masked_cmp.offers] == [
        3000,
        3000,
        2500,
        2500,
        2500,
    ]
    assert all(offer.lowest_unit_cost_base is None for offer in masked_cmp.offers)

    # A product with no offers is still planned but has no best supplier.
    plain = add_product(app, owner, name="صنف بلا عروض", barcode="920004", min_stock="4")
    plain_row = next(
        row for row in app.replenishment.plan(owner).rows if row.product_id == plain
    )
    assert plain_row.best_offer_supplier_id is None
    assert plain_row.best_offer_discount_bp is None
    assert plain_row.best_offer_unit_cost_base is None
    assert plain_row.offer_count == 0
    assert app.purchasing.compare_product_offers(owner, plain).offers == ()
    with pytest.raises(NotFoundError):
        app.purchasing.compare_product_offers(owner, 999999)


def test_create_draft_prefers_supplier_offer_cost(
    container: object, admin: object
) -> None:
    app = _app(container)
    owner = _actor(admin)
    product = add_product(
        app, owner, name="صنف تكلفة عرض", barcode="920005", min_stock="10"
    )
    supplier_a = add_supplier(app, owner, name="مورد تكلفة أ")
    supplier_b = add_supplier(app, owner, name="مورد تكلفة ب")
    supplier_c = add_supplier(app, owner, name="مورد تكلفة ج")
    stock_in(
        app,
        owner,
        product,
        qty="2",
        cost="10.00",
        batch_no="CO-1",
        supplier_id=supplier_a,
    )
    app.purchasing.record_supplier_offer(
        owner,
        supplier_id=supplier_a,
        product_id=product,
        discount_bp=2000,
        lowest_unit_cost_base=Money("8.50"),
    )
    app.purchasing.record_supplier_offer(
        owner,
        supplier_id=supplier_b,
        product_id=product,
        discount_bp=2500,
        lowest_unit_cost_base=Money("7.75"),
    )
    unit_id = _unit_id(app, owner, product)

    with app.db.read() as session:
        stock_before = session.get(Product, product).on_hand_base
        batch_before = session.scalar(select(func.count(Batch.id)))
        balance_before = session.get(Supplier, supplier_a).balance

    draft_b = app.replenishment.create_draft(
        owner,
        supplier_id=supplier_b,
        lines=[
            ReplenishmentDraftLine(
                product_id=product, unit_id=unit_id, qty_units=Quantity("8")
            )
        ],
    )
    detail_b = app.purchasing.get_invoice(draft_b.invoice_id, actor=owner)
    assert detail_b.status == "draft"
    assert detail_b.lines[0].unit_cost_base == Money("7.75")

    draft_a = app.replenishment.create_draft(
        owner,
        supplier_id=supplier_a,
        lines=[
            ReplenishmentDraftLine(
                product_id=product, unit_id=unit_id, qty_units=Quantity("8")
            )
        ],
    )
    detail_a = app.purchasing.get_invoice(draft_a.invoice_id, actor=owner)
    assert detail_a.lines[0].unit_cost_base == Money("8.50")

    # Supplier without an offer falls back to the last posted purchase cost.
    draft_c = app.replenishment.create_draft(
        owner,
        supplier_id=supplier_c,
        lines=[
            ReplenishmentDraftLine(
                product_id=product, unit_id=unit_id, qty_units=Quantity("8")
            )
        ],
    )
    detail_c = app.purchasing.get_invoice(draft_c.invoice_id, actor=owner)
    assert detail_c.lines[0].unit_cost_base == Money("10.00")

    with app.db.read() as session:
        assert session.get(Product, product).on_hand_base == stock_before
        assert session.scalar(select(func.count(Batch.id))) == batch_before
        assert session.get(Supplier, supplier_a).balance == balance_before


def test_create_drafts_by_best_supplier_groups_and_validates(
    container: object, admin: object
) -> None:
    app = _app(container)
    owner = _actor(admin)
    supplier_a = add_supplier(app, owner, name="مورد تجميع أ")
    supplier_b = add_supplier(app, owner, name="مورد تجميع ب")
    products = [
        add_product(app, owner, name=f"صنف تجميع {i}", barcode=f"92010{i}", min_stock="10")
        for i in range(1, 5)
    ]
    p1, p2, p3, p4 = products
    offers = {
        p1: (supplier_a, 3000, Money("7")),
        p2: (supplier_a, 2000, Money("8")),
        p3: (supplier_b, 2500, Money("9")),
    }
    for product_id, (supplier_id, discount_bp, cost) in offers.items():
        app.purchasing.record_supplier_offer(
            owner,
            supplier_id=supplier_id,
            product_id=product_id,
            discount_bp=discount_bp,
            lowest_unit_cost_base=cost,
        )

    lines = [
        ReplenishmentDraftLine(
            product_id=product_id,
            unit_id=_unit_id(app, owner, product_id),
            qty_units=Quantity("10"),
        )
        for product_id in (p1, p2, p3)
    ]
    with app.db.read() as session:
        invoice_count_before = session.scalar(select(func.count(PurchaseInvoice.id)))
        batch_count_before = session.scalar(select(func.count(Batch.id)))
        balance_a_before = session.get(Supplier, supplier_a).balance
        balance_b_before = session.get(Supplier, supplier_b).balance
        on_hand_before = {
            int(p.id): p.on_hand_base
            for p in session.scalars(select(Product).where(Product.id.in_(products))).all()
        }

    results = app.replenishment.create_drafts_by_best_supplier(owner, lines=lines)
    assert len(results) == 2
    assert len({result.invoice_id for result in results}) == 2
    grouped: dict[int, set[int]] = {}
    costs: dict[int, Money] = {}
    with app.db.read() as session:
        for result in results:
            invoice = session.get(PurchaseInvoice, result.invoice_id)
            assert invoice is not None
            assert invoice.status == "draft"
            items = session.scalars(
                select(PurchaseItem).where(PurchaseItem.invoice_id == invoice.id)
            ).all()
            grouped[int(invoice.supplier_id)] = {int(item.product_id) for item in items}
            for item in items:
                costs[int(item.product_id)] = item.unit_cost_base
        assert grouped[supplier_a] == {p1, p2}
        assert grouped[supplier_b] == {p3}
        assert costs[p1] == Money("7")
        assert costs[p2] == Money("8")
        assert costs[p3] == Money("9")
        assert session.scalar(select(func.count(PurchaseInvoice.id))) == invoice_count_before + 2
        assert session.scalar(select(func.count(Batch.id))) == batch_count_before
        assert session.get(Supplier, supplier_a).balance == balance_a_before
        assert session.get(Supplier, supplier_b).balance == balance_b_before
        for product_id, qty in on_hand_before.items():
            assert session.get(Product, product_id).on_hand_base == qty

    # Any selected line without an offer aborts the whole batch with no drafts.
    missing_line = ReplenishmentDraftLine(
        product_id=p4,
        unit_id=_unit_id(app, owner, p4),
        qty_units=Quantity("10"),
    )
    with app.db.read() as session:
        invoices_now = session.scalar(select(func.count(PurchaseInvoice.id)))
    with pytest.raises(ValidationError) as excinfo:
        app.replenishment.create_drafts_by_best_supplier(
            owner, lines=[lines[0], missing_line]
        )
    assert "صنف تجميع 4" in str(excinfo.value)
    with app.db.read() as session:
        assert session.scalar(select(func.count(PurchaseInvoice.id))) == invoices_now

    with pytest.raises(ValidationError):
        app.replenishment.create_drafts_by_best_supplier(owner, lines=[])

    accountant = user_with_role(
        app, owner, username="group_acct", role_code="ACCOUNTANT"
    )
    with pytest.raises(PermissionDeniedError) as excinfo:
        app.replenishment.create_drafts_by_best_supplier(accountant, lines=lines)
    assert excinfo.value.permission == PURCHASES_POST
