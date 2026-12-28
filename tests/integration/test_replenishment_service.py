"""Integration tests for Smart Purchasing & Replenishment service."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest
from tests.support import add_supplier, cashier, open_shift

from pharmadesk.application.dto import (
    ProductInput,
    PurchaseLineInput,
    ReplenishmentDraftLine,
    ReturnLineInput,
    UnitInput,
)
from pharmadesk.application.errors import ValidationError
from pharmadesk.application.permissions import Actor, PermissionDeniedError
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity


def _add_item(
    app: AppContainer,
    actor: Actor,
    *,
    name: str,
    barcode: str,
    price: str = "50.00",
    min_stock: str = "10",
    unit_name: str = "علبة",
    factor: str = "1",
) -> int:
    units = (
        UnitInput(
            name_ar=unit_name,
            factor_to_base=Quantity(factor),
            retail_price=Money(price),
            barcode=barcode,
            is_default_sale=True,
            is_default_purchase=True,
        ),
    )
    return app.catalog.create_product(
        actor,
        ProductInput(
            name_ar=name,
            scientific_name="Generic Molecule",
            form="أقراص",
            strength="500 mg",
            base_unit_name="قرص" if factor != "1" else unit_name,
            min_stock=Quantity(min_stock),
            retail_price=Money(price),
            units=units,
        ),
    )


def test_replenishment_empty_plan(container: AppContainer, admin: Actor) -> None:
    plan = container.replenishment.plan(admin)
    assert plan.total_count == 0
    assert len(plan.rows) == 0
    assert "لا توجد أصناف تحتاج إعادة شراء" in plan.notes[-1]


def test_replenishment_out_and_low_stock(container: AppContainer, admin: Actor) -> None:
    p1 = _add_item(container, admin, name="بنادول أزرق", barcode="111001", min_stock="10")
    p2 = _add_item(container, admin, name="كونجستال", barcode="111002", min_stock="15")
    p3 = _add_item(container, admin, name="فيتامين سي", barcode="111003", min_stock="0")

    supplier_id = add_supplier(container, admin, name="مورد الأدوية المعتمد")
    detail2 = container.catalog.get_product(p2, actor=admin)
    unit2 = detail2.units[0]
    container.purchasing.create_purchase(
        admin,
        supplier_id=supplier_id,
        invoice_date=container.clock.today().isoformat(),
        items=[
            PurchaseLineInput(
                product_id=p2,
                unit_id=unit2.id,
                qty_units=Quantity("5"),
                unit_cost=Money("20.00"),
                batch_no="B-CONG-01",
                expiry_date="2028-12-31",
            )
        ],
        auto_post=True,
    )

    plan = container.replenishment.plan(admin)
    assert plan.total_count == 3

    rows_by_id = {row.product_id: row for row in plan.rows}

    row1 = rows_by_id[p1]
    assert row1.priority == "out"
    assert row1.sellable_base == Quantity.zero()
    assert row1.min_stock_base == Quantity("10")
    assert row1.suggested_qty_base == Quantity("10")
    assert "نفد المخزون القابل للبيع" in row1.reason

    row2 = rows_by_id[p2]
    assert row2.priority == "low"
    assert row2.sellable_base == Quantity("5")
    assert row2.min_stock_base == Quantity("15")
    assert row2.suggested_qty_base == Quantity("10")
    assert "المتاح القابل للبيع 5 أقل من الحد 15" in row2.reason
    assert row2.last_supplier_id == supplier_id
    assert row2.unit_cost_base == Money("20.00")

    row3 = rows_by_id[p3]
    assert row3.priority == "review"
    assert row3.min_stock_base == Quantity.zero()
    assert row3.suggested_qty_base == Quantity.zero()
    assert "لا يوجد حد إعادة طلب مسجل" in row3.reason


def test_replenishment_accounts_for_open_drafts(container: AppContainer, admin: Actor) -> None:
    p_id = _add_item(container, admin, name="أوجمنتين 1 جم", barcode="111004", min_stock="20")
    supplier_id = add_supplier(container, admin, name="مورد المضادات")
    detail = container.catalog.get_product(p_id, actor=admin)
    unit = detail.units[0]

    container.purchasing.create_purchase(
        admin,
        supplier_id=supplier_id,
        invoice_date=container.clock.today().isoformat(),
        items=[
            PurchaseLineInput(
                product_id=p_id,
                unit_id=unit.id,
                qty_units=Quantity("5"),
                unit_cost=Money("60.00"),
                batch_no="B-AUG-01",
                expiry_date="2028-10-30",
            )
        ],
        auto_post=True,
    )

    plan1 = container.replenishment.plan(admin)
    row1 = next(r for r in plan1.rows if r.product_id == p_id)
    assert row1.sellable_base == Quantity("5")
    assert row1.open_draft_base == Quantity.zero()
    assert row1.suggested_qty_base == Quantity("15")

    draft_invoice_id = container.purchasing.create_purchase(
        admin,
        supplier_id=supplier_id,
        invoice_date=container.clock.today().isoformat(),
        items=[
            PurchaseLineInput(
                product_id=p_id,
                unit_id=unit.id,
                qty_units=Quantity("7"),
                unit_cost=Money("60.00"),
                batch_no="",
                expiry_date=None,
            )
        ],
        auto_post=False,
        planning_draft=True,
    )
    assert draft_invoice_id > 0

    plan2 = container.replenishment.plan(admin)
    row2 = next(r for r in plan2.rows if r.product_id == p_id)
    assert row2.sellable_base == Quantity("5")
    assert row2.open_draft_base == Quantity("7")
    assert row2.suggested_qty_base == Quantity("8")
    assert len(row2.open_draft_docs) == 1
    assert "الاحتياج = 20 - (5 + 7) = 8" in row2.reason


def test_replenishment_excludes_expired_and_quarantined_batches(
    container: AppContainer, admin: Actor
) -> None:
    p_id = _add_item(container, admin, name="أنسولين لانتوس", barcode="111005", min_stock="10")
    supplier_id = add_supplier(container, admin, name="مورد الأنسولين")
    detail = container.catalog.get_product(p_id, actor=admin)
    unit = detail.units[0]

    today = container.clock.today()
    past_date = (today - timedelta(days=5)).isoformat()
    near_date = (today + timedelta(days=20)).isoformat()

    container.purchasing.create_purchase(
        admin,
        supplier_id=supplier_id,
        invoice_date=today.isoformat(),
        items=[
            PurchaseLineInput(
                product_id=p_id,
                unit_id=unit.id,
                qty_units=Quantity("6"),
                unit_cost=Money("100.00"),
                batch_no="B-EXPIRED",
                expiry_date=past_date,
            )
        ],
        auto_post=True,
    )

    container.purchasing.create_purchase(
        admin,
        supplier_id=supplier_id,
        invoice_date=today.isoformat(),
        items=[
            PurchaseLineInput(
                product_id=p_id,
                unit_id=unit.id,
                qty_units=Quantity("3"),
                unit_cost=Money("100.00"),
                batch_no="B-NEAR",
                expiry_date=near_date,
            )
        ],
        auto_post=True,
    )

    plan = container.replenishment.plan(admin)
    row = next(r for r in plan.rows if r.product_id == p_id)

    assert row.sellable_base == Quantity("3")
    assert row.expired_base == Quantity("6")
    assert row.shortfall_base == Quantity("7")
    assert row.expiry_soon is True
    assert row.days_to_expiry == 20
    assert "أقرب تشغيلة قابلة للبيع تنتهي خلال 20 يومًا" in row.reason


def test_replenishment_sales_history_and_days_cover(container: AppContainer, admin: Actor) -> None:
    p_id = _add_item(container, admin, name="بروفين 400", barcode="111006", min_stock="80")
    supplier_id = add_supplier(container, admin, name="مورد مسكنات")
    detail = container.catalog.get_product(p_id, actor=admin)
    unit = detail.units[0]

    container.purchasing.create_purchase(
        admin,
        supplier_id=supplier_id,
        invoice_date=container.clock.today().isoformat(),
        items=[
            PurchaseLineInput(
                product_id=p_id,
                unit_id=unit.id,
                qty_units=Quantity("100"),
                unit_cost=Money("15.00"),
                batch_no="B-BRU-01",
                expiry_date="2029-01-01",
            )
        ],
        auto_post=True,
    )

    open_shift(container, admin, "200")
    cart = container.pos.new_cart()
    container.pos.scan(admin, cart, "111006", Quantity("30"))
    sale_result = container.sales.post_sale(
        admin,
        cart,
        payment_type="cash",
        tendered=Money("1500.00"),
    )

    sale_detail = container.sales.get_sale(sale_result.sale_id, actor=admin)
    line = sale_detail.lines[0]
    container.sales.return_sale(
        admin,
        sale_id=sale_result.sale_id,
        lines=[
            ReturnLineInput(
                sale_item_id=line.id,
                qty_units=Quantity("5"),
                disposition="restock",
                inspection_reference="فحص استلام سليم",
            )
        ],
        refund_mode="cash",
        reason="خطأ في الجرعة",
    )

    plan = container.replenishment.plan(admin)
    row = next(r for r in plan.rows if r.product_id == p_id)

    assert row.sellable_base == Quantity("75")
    assert row.net_sold_base == Quantity("25")
    assert row.avg_daily_sales == Quantity.rounded(Decimal(25) / Decimal(30), places=3)
    expected_days = round(float(75 / float(row.avg_daily_sales.amount)), 2)
    assert row.days_cover == expected_days


def test_replenishment_cost_visibility_rbac(container: AppContainer, admin: Actor) -> None:
    p_id = _add_item(container, admin, name="كاتافلام 50", barcode="111007", min_stock="20")
    supplier_id = add_supplier(container, admin, name="مورد نوفارتس")
    detail = container.catalog.get_product(p_id, actor=admin)
    unit = detail.units[0]

    container.purchasing.create_purchase(
        admin,
        supplier_id=supplier_id,
        invoice_date=container.clock.today().isoformat(),
        items=[
            PurchaseLineInput(
                product_id=p_id,
                unit_id=unit.id,
                qty_units=Quantity("5"),
                unit_cost=Money("35.00"),
                batch_no="B-CAT-01",
                expiry_date="2028-12-31",
            )
        ],
        auto_post=True,
    )

    admin_plan = container.replenishment.plan(admin)
    admin_row = next(r for r in admin_plan.rows if r.product_id == p_id)
    assert admin_row.unit_cost_base == Money("35.00")
    assert admin_row.estimated_cost == Money("525.00")
    assert admin_row.cost_source == "last_purchase"

    cashier_user = cashier(container, admin)
    with pytest.raises(PermissionDeniedError):
        container.replenishment.plan(cashier_user)


def test_create_draft_from_plan(container: AppContainer, admin: Actor) -> None:
    p1 = _add_item(container, admin, name="دواء أ", barcode="111008", min_stock="10")
    p2 = _add_item(container, admin, name="دواء ب", barcode="111009", min_stock="20")
    supplier_id = add_supplier(container, admin, name="مورد المستحضرات")

    d1 = container.catalog.get_product(p1, actor=admin)
    d2 = container.catalog.get_product(p2, actor=admin)

    container.purchasing.create_purchase(
        admin,
        supplier_id=supplier_id,
        invoice_date=container.clock.today().isoformat(),
        items=[
            PurchaseLineInput(
                product_id=p1,
                unit_id=d1.units[0].id,
                qty_units=Quantity("2"),
                unit_cost=Money("10.00"),
                batch_no="B-P1-01",
                expiry_date="2028-12-31",
            ),
            PurchaseLineInput(
                product_id=p2,
                unit_id=d2.units[0].id,
                qty_units=Quantity("5"),
                unit_cost=Money("20.00"),
                batch_no="B-P2-01",
                expiry_date="2028-12-31",
            ),
        ],
        auto_post=True,
    )

    stock1_before = container.catalog.get_product(p1, actor=admin).on_hand
    stock2_before = container.catalog.get_product(p2, actor=admin).on_hand
    suppliers_before = container.purchasing.list_suppliers(actor=admin)
    supplier_before = next(s for s in suppliers_before if s.id == supplier_id)
    ledger_before = supplier_before.balance

    draft_res = container.replenishment.create_draft(
        admin,
        supplier_id=supplier_id,
        lines=[
            ReplenishmentDraftLine(
                product_id=p1,
                unit_id=d1.units[0].id,
                qty_units=Quantity("8"),
            ),
            ReplenishmentDraftLine(
                product_id=p2,
                unit_id=d2.units[0].id,
                qty_units=Quantity("15"),
            ),
        ],
        notes="مسودة إعادة طلب أسبوعية",
    )

    assert draft_res.invoice_id > 0
    assert draft_res.doc_no.startswith("PUR-")

    invoice = container.purchasing.get_invoice(draft_res.invoice_id, actor=admin)
    assert invoice.status == "draft"
    assert len(invoice.lines) == 2
    assert invoice.lines[0].batch_no == ""

    assert container.catalog.get_product(p1, actor=admin).on_hand == stock1_before
    assert container.catalog.get_product(p2, actor=admin).on_hand == stock2_before
    suppliers_after = container.purchasing.list_suppliers(actor=admin)
    supplier_after = next(s for s in suppliers_after if s.id == supplier_id)
    assert supplier_after.balance == ledger_before

    with pytest.raises(ValidationError, match="بلا رقم تشغيلة"):
        container.purchasing.post_invoice(admin, draft_res.invoice_id)


def test_create_draft_validations(container: AppContainer, admin: Actor) -> None:
    p_id = _add_item(container, admin, name="دواء اختبار", barcode="111010", min_stock="10")
    supplier_id = add_supplier(container, admin, name="مورد الاختبار")
    detail = container.catalog.get_product(p_id, actor=admin)

    with pytest.raises(ValidationError, match="اختر صنفًا واحدًا على الأقل"):
        container.replenishment.create_draft(admin, supplier_id=supplier_id, lines=[])

    with pytest.raises(ValidationError, match="لا يمكن تكرار الصنف نفسه"):
        container.replenishment.create_draft(
            admin,
            supplier_id=supplier_id,
            lines=[
                ReplenishmentDraftLine(
                    product_id=p_id, unit_id=detail.units[0].id, qty_units=Quantity("2")
                ),
                ReplenishmentDraftLine(
                    product_id=p_id, unit_id=detail.units[0].id, qty_units=Quantity("3")
                ),
            ],
        )

    with pytest.raises(ValidationError, match="لا يوجد سعر شراء سابق ولا تكلفة مسجلة"):
        container.replenishment.create_draft(
            admin,
            supplier_id=supplier_id,
            lines=[
                ReplenishmentDraftLine(
                    product_id=p_id, unit_id=detail.units[0].id, qty_units=Quantity("5")
                )
            ],
        )
