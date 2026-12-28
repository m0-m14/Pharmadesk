"""Phase 6B end-to-end: drugs, alternatives, purchasing, sale, import, prices."""

from __future__ import annotations

from pathlib import Path
from typing import cast

from openpyxl import Workbook
from sqlalchemy import select
from tests.support import add_supplier, cashier, make_ean13, open_shift, stock_in

from pharmadesk.application.dto import IngredientInput, ProductInput, UnitInput
from pharmadesk.application.permissions import Actor
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.bootstrap.paths import WorkspacePaths
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.infrastructure.persistence.models import Batch


def _drug_product(
    app: AppContainer,
    actor: Actor,
    *,
    name: str,
    barcode: str,
    form: str = "أقراص",
    strength: str = "500 mg",
    route: str = "فموي",
    ingredient: str = "باراسيتامول",
    ingredient_strength: str = "500 mg",
    price: str = "25.00",
) -> int:
    return app.catalog.create_product(
        actor,
        ProductInput(
            name_ar=name,
            scientific_name="Paracetamol",
            form=form,
            strength=strength,
            route=route,
            pack_size="20 قرص",
            atc_code="N02BE01",
            registration_no="REG-6B",
            storage_conditions="أقل من 30",
            min_stock=Quantity("5"),
            retail_price=Money(price),
            units=(
                UnitInput(
                    name_ar="علبة",
                    factor_to_base=Quantity("1"),
                    retail_price=Money(price),
                    barcode=barcode,
                    is_default_sale=True,
                    is_default_purchase=True,
                ),
            ),
            ingredients=(IngredientInput(name=ingredient, strength=ingredient_strength),),
        ),
    )


def _batches(app: AppContainer, product_id: int) -> dict[str, Quantity]:
    with app.db.read() as session:
        return {
            batch.batch_no: batch.qty_on_hand_base
            for batch in session.scalars(select(Batch).where(Batch.product_id == product_id))
        }


def _write_import_file(path: Path) -> Path:
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(
        [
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
    )
    sheet.append(
        [
            "باراسيتامول مستورد",
            "أقراص",
            "500 mg",
            make_ean13("622700000010"),
            "27",
            "11",
            "0",
            "",
            "",
            "فموي",
            "20 قرص",
            "N02BE01",
            "REG-IMP",
            "أقل من 30",
            "باراسيتامول 500 mg",
            make_ean13("622700000027"),
        ]
    )
    workbook.save(path)
    workbook.close()
    return path


def test_phase6b_drug_lifecycle_end_to_end(
    container: object, admin: object, workspace: object
) -> None:
    app = cast(AppContainer, container)
    paths = cast(WorkspacePaths, workspace)
    owner = cast(Actor, admin)
    supplier = add_supplier(app, owner)

    barcode_a = make_ean13("622600000010")
    product_a = _drug_product(app, owner, name="باراسيتامول أ", barcode=barcode_a)
    product_b = _drug_product(app, owner, name="باراسيتامول ب", barcode=make_ean13("622600000027"))
    _drug_product(
        app,
        owner,
        name="باراسيتامول 250",
        barcode=make_ean13("622600000034"),
        strength="250 mg",
        ingredient_strength="250 mg",
    )
    _drug_product(
        app,
        owner,
        name="شراب باراسيتامول",
        barcode=make_ean13("622600000041"),
        form="شراب",
        strength="120 mg/5 ml",
        ingredient_strength="120 mg/5 ml",
    )

    # 1. Catalogue alternatives are exact and never name-based.
    assert [row.product_id for row in app.catalog.alternatives(owner, product_a)] == [product_b]

    # 2. Two purchase batches with different expiry and cost.
    stock_in(
        app,
        owner,
        product_a,
        qty="5",
        batch_no="B-EARLY",
        expiry_date="2029-01-01",
        cost="8.00",
        supplier_id=supplier,
    )
    stock_in(
        app,
        owner,
        product_a,
        qty="7",
        batch_no="B-LATE",
        expiry_date="2030-01-01",
        cost="10.00",
        supplier_id=supplier,
    )
    detail = app.catalog.get_product(product_a, actor=owner)
    assert detail.on_hand == Quantity("12")
    assert _batches(app, product_a) == {
        "B-EARLY": Quantity("5"),
        "B-LATE": Quantity("7"),
    }

    # 3. Sell two packs through the real POS scan path (FEFO).
    open_shift(app, owner, opening_float="500")
    cart = app.pos.new_cart()
    app.pos.scan(owner, cart, barcode_a, Quantity("2"))
    sale = app.sales.post_sale(owner, cart, payment_type="cash", tendered=Money("100"))
    assert sale.sale_id > 0
    assert app.catalog.get_product(product_a, actor=owner).on_hand == Quantity("10")
    assert _batches(app, product_a) == {
        "B-EARLY": Quantity("3"),
        "B-LATE": Quantity("7"),
    }

    # 4. Import a third exact-equivalent product with the new drug columns.
    import_path = _write_import_file(paths.exports / "phase6b-import.xlsx")
    preview = app.importer.stage(owner, import_path)
    assert preview.valid_count == 1, preview.rows
    committed = app.importer.commit(owner, preview.job_id)
    assert committed.created_count == 1
    imported_id = app.catalog.find_by_barcode(make_ean13("622700000010"), actor=owner).product_id
    imported = app.catalog.get_product(imported_id, actor=owner)
    assert imported.route == "فموي"
    assert imported.atc_code == "N02BE01"
    assert [item.name for item in imported.ingredients] == ["باراسيتامول"]
    assert {item.barcode for item in imported.barcodes} == {
        make_ean13("622700000010"),
        make_ean13("622700000027"),
    }

    alternative_ids = {row.product_id for row in app.catalog.alternatives(owner, product_a)}
    assert {product_b, imported_id} <= alternative_ids

    # 5. Ingredient search spans every source (manual and import).
    found = app.catalog.search_products(actor=owner, ingredient="باراسيتامول")
    assert {product_a, product_b, imported_id} <= {row.id for row in found}

    # 6. Price history: sale changes plus purchase cost rows.
    app.catalog.change_price(
        owner,
        product_id=product_a,
        unit_id=detail.units[0].id,
        new_price=Money("30.00"),
        reason="مراجعة السعر",
    )
    history = app.catalog.price_history(owner, product_a)
    assert {row.kind for row in history} == {"بيع", "شراء"}
    assert {row.supplier for row in history if row.kind == "شراء"} == {"شركة الأدوية"}
    assert sum(1 for row in history if row.kind == "شراء") == 2

    reader = cashier(app, owner)
    cashier_history = app.catalog.price_history(reader, product_a)
    assert {row.kind for row in cashier_history} == {"بيع"}

    # 7. A generated internal barcode is immediately sellable.
    before = app.catalog.get_product(product_a, actor=owner).on_hand
    internal = app.catalog.generate_internal_barcode(
        owner, product_id=product_a, unit_id=detail.units[0].id
    )
    assert internal.barcode.startswith("200")
    assert app.catalog.find_by_barcode(internal.barcode, actor=owner).product_id == product_a
    internal_cart = app.pos.new_cart()
    app.pos.scan(owner, internal_cart, internal.barcode, Quantity("1"))
    app.sales.post_sale(owner, internal_cart, payment_type="cash", tendered=Money("50"))
    assert app.catalog.get_product(product_a, actor=owner).on_hand == before - Quantity("1")

    # 8. The original barcode still resolves and quick search carries ingredients.
    assert app.catalog.find_by_barcode(barcode_a, actor=owner).product_id == product_a
    suggestions = app.catalog.quick_search(actor=owner, text="باراسيتامول")
    assert suggestions
    assert all(item.ingredients_summary for item in suggestions if item.product_id == product_a)
