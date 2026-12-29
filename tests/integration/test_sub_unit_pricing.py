"""Derived sub-units (strips), automatic repricing and POS strip sales."""

from __future__ import annotations

from typing import cast

import pytest
from sqlalchemy import select
from tests.support import (
    add_product,
    catalog_barcode,
    catalog_drug,
    catalog_keyring,
    catalog_package,
    catalog_unit,
    open_shift,
    signed_catalog_package,
    stock_in,
)

from pharmadesk.application.catalog_sync_service import CatalogSyncService
from pharmadesk.application.dto import (
    CatalogSyncApplyResult,
    CatalogSyncPreview,
    ProductInput,
    UnitInput,
    UnitRow,
)
from pharmadesk.application.errors import NotFoundError, ValidationError
from pharmadesk.application.permissions import Actor
from pharmadesk.application.unit_pricing import derive_sub_unit, plan_derived_repricing
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.domain.catalog_package import CatalogPackage, CatalogUnit
from pharmadesk.domain.money import Money
from pharmadesk.domain.pricing import (
    convert_to_base_quantity,
    derived_sub_unit_count,
    reciprocal_divisor,
)
from pharmadesk.domain.quantity import Quantity
from pharmadesk.infrastructure.persistence.models import (
    AuditLog,
    ProductPriceHistory,
    ProductUnit,
)
from pharmadesk.ui.pages import pos as pos_module
from pharmadesk.ui.pages import products as products_module
from pharmadesk.ui.pages.pos import PosPage, ProductPickerDialog
from pharmadesk.ui.pages.products import ProductsPage, UnitDialog
from pharmadesk.ui.widgets import select_table_row

BOX_PRICE = Money("180.00")
STRIP_PRICE = Money("60.00")
FULL_BARCODE = "6224009552313"


def _sync(app: AppContainer) -> CatalogSyncService:
    service = CatalogSyncService(app.db, app.clock, keyring=catalog_keyring())
    app.catalog_sync = service
    return service


def _apply(
    service: CatalogSyncService, actor: Actor, signed: bytes, preview: CatalogSyncPreview
) -> CatalogSyncApplyResult:
    return service.apply_package(
        actor,
        signed,
        plan_hash=preview.plan_hash,
        expected_sequence=preview.expected_last_sequence,
    )


def _box_product(
    app: AppContainer,
    actor: Actor,
    *,
    name: str = "اباديرو اوكس 30 قرص",
    price: Money = BOX_PRICE,
    barcode: str = FULL_BARCODE,
) -> tuple[int, int]:
    product_id = app.catalog.create_product(
        actor,
        ProductInput(
            name_ar=name,
            scientific_name="Ibuprofen",
            form="أقراص",
            strength="30 مجم",
            base_unit_name="علبة",
            retail_price=price,
            units=(
                UnitInput(
                    name_ar="علبة",
                    factor_to_base=Quantity("1"),
                    retail_price=price,
                    barcode=barcode,
                    is_default_sale=True,
                    is_default_purchase=True,
                ),
            ),
        ),
    )
    detail = app.catalog.get_product(product_id, actor=actor)
    box = next(unit for unit in detail.units if unit.name_ar == "علبة")
    return product_id, box.id


def _add_strip(
    app: AppContainer,
    actor: Actor,
    product_id: int,
    box_id: int,
    *,
    name: str = "شريط",
    count: int = 3,
) -> int:
    return app.catalog.add_unit(
        actor,
        product_id,
        UnitInput(
            name_ar=name,
            factor_to_base=Quantity("1"),
            retail_price=Money("0"),
            derived_from_unit_id=box_id,
            sub_unit_count=count,
        ),
    )


def _unit_by_name(app: AppContainer, actor: Actor, product_id: int) -> dict[str, UnitRow]:
    detail = app.catalog.get_product(product_id, actor=actor)
    return {unit.name_ar: unit for unit in detail.units}


# ------------------------------------------------------------------ domain
def test_reciprocal_factor_converts_exact_base_quantity() -> None:
    factor = Quantity("0.333")
    assert reciprocal_divisor(factor) == 3
    assert reciprocal_divisor(Quantity("0.5")) == 2
    assert reciprocal_divisor(Quantity("1")) is None
    assert reciprocal_divisor(Quantity("0.25")) == 4

    assert convert_to_base_quantity(Quantity("1"), factor) == Quantity("0.333")
    assert convert_to_base_quantity(Quantity("2"), factor) == Quantity("0.667")
    assert convert_to_base_quantity(Quantity("3"), factor) == Quantity("1.000")
    # Ordinary factors keep the plain multiplication path.
    assert convert_to_base_quantity(Quantity("2"), Quantity("2")) == Quantity("4.000")
    assert convert_to_base_quantity(Quantity("2"), Quantity("0.5")) == Quantity("1.000")


def test_derived_sub_unit_count_and_pricing() -> None:
    assert derived_sub_unit_count(Quantity("1"), Quantity("0.333")) == 3
    assert derived_sub_unit_count(Quantity("1"), Quantity("0.5")) == 2
    assert derived_sub_unit_count(Quantity("6"), Quantity("2")) == 3
    assert derived_sub_unit_count(Quantity("1"), Quantity("1")) is None
    assert derived_sub_unit_count(Quantity("1"), Quantity("0.4")) is None

    factor, price = derive_sub_unit(Quantity("1"), BOX_PRICE, 3)
    assert factor == Quantity("0.333")
    assert price == STRIP_PRICE


def test_plan_derived_repricing_respects_nearest_parent_and_cascades() -> None:
    carton = ProductUnit(
        id=1,
        product_id=1,
        name_ar="كرتونة",
        factor_to_base=Quantity("6"),
        retail_price=Money("1080.00"),
        catalog_source="catalog",
    )
    box = ProductUnit(
        id=2,
        product_id=1,
        name_ar="علبة",
        factor_to_base=Quantity("1"),
        retail_price=BOX_PRICE,
        catalog_source="catalog",
    )
    strip = ProductUnit(
        id=3,
        product_id=1,
        name_ar="شريط",
        factor_to_base=Quantity("0.333"),
        retail_price=STRIP_PRICE,
        catalog_source="local",
    )
    half = ProductUnit(
        id=4,
        product_id=1,
        name_ar="نصف شريط",
        factor_to_base=Quantity("0.167"),
        retail_price=Money("30.00"),
        catalog_source="local",
    )
    units = [carton, box, strip, half]

    # Changing the carton never overrides the strip price derived from the box.
    assert plan_derived_repricing(units, carton, Money("1200.00")) == []

    plan = plan_derived_repricing(units, box, Money("210.00"))
    assert [(item.unit.name_ar, item.sub_unit_count, item.new_price) for item in plan] == [
        ("شريط", 3, Money("70.00")),
        ("نصف شريط", 2, Money("35.00")),
    ]


# --------------------------------------------------------------- services
def test_derived_strip_creation_and_manual_price_updates(
    container: AppContainer, admin: object
) -> None:
    actor = cast(Actor, admin)
    product_id, box_id = _box_product(container, actor)

    strip_id = _add_strip(container, actor, product_id, box_id)
    units = _unit_by_name(container, actor, product_id)
    strip = units["شريط"]
    assert strip.id == strip_id
    assert strip.factor_to_base == Quantity("0.333")
    assert strip.retail_price == STRIP_PRICE
    assert strip.catalog_source == "local"

    # Explicit unit price change recalculates the derived strip.
    container.catalog.change_price(
        actor,
        product_id=product_id,
        unit_id=box_id,
        new_price=Money("210.00"),
        reason="تعديل يدوي",
    )
    units = _unit_by_name(container, actor, product_id)
    assert units["علبة"].retail_price == Money("210.00")
    assert units["شريط"].retail_price == Money("70.00")

    # Updating the product form with a new box price reprices the strip too.
    container.catalog.update_product(
        actor,
        product_id,
        ProductInput(
            name_ar="اباديرو اوكس 30 قرص",
            base_unit_name="علبة",
            retail_price=Money("150.00"),
            units=(
                UnitInput(
                    name_ar="علبة",
                    factor_to_base=Quantity("1"),
                    retail_price=Money("150.00"),
                    is_default_sale=True,
                    is_default_purchase=True,
                ),
            ),
        ),
        reason="تحديث بيانات الصنف",
    )
    units = _unit_by_name(container, actor, product_id)
    assert units["علبة"].retail_price == Money("150.00")
    assert units["شريط"].retail_price == Money("50.00")

    with container.db.read() as session:
        histories = list(
            session.scalars(
                select(ProductPriceHistory)
                .where(ProductPriceHistory.unit_id == strip_id)
                .order_by(ProductPriceHistory.id)
            ).all()
        )
    assert [(row.old_price, row.new_price) for row in histories] == [
        (Money("60.00"), Money("70.00")),
        (Money("70.00"), Money("50.00")),
    ]
    assert all("إعادة حساب تلقائية" in row.reason for row in histories)


def test_derived_unit_validation(container: AppContainer, admin: object) -> None:
    actor = cast(Actor, admin)
    product_id, box_id = _box_product(container, actor)

    with pytest.raises(ValidationError):
        container.catalog.add_unit(
            actor,
            product_id,
            UnitInput(
                name_ar="شريط",
                factor_to_base=Quantity("0.333"),
                retail_price=STRIP_PRICE,
                derived_from_unit_id=box_id,
            ),
        )
    with pytest.raises(ValidationError):
        container.catalog.add_unit(
            actor,
            product_id,
            UnitInput(
                name_ar="شريط",
                factor_to_base=Quantity("0.333"),
                retail_price=STRIP_PRICE,
                derived_from_unit_id=box_id,
                sub_unit_count=1,
            ),
        )
    with pytest.raises(NotFoundError):
        container.catalog.add_unit(
            actor,
            product_id,
            UnitInput(
                name_ar="شريط",
                factor_to_base=Quantity("0.333"),
                retail_price=STRIP_PRICE,
                derived_from_unit_id=999_999,
                sub_unit_count=3,
            ),
        )


def test_catalog_sync_reprices_local_strip_but_keeps_catalog_unit_price(
    container: AppContainer, admin: object
) -> None:
    actor = cast(Actor, admin)
    service = _sync(container)

    def package(sequence: int, box_price: str, *, with_catalog_strip: bool) -> CatalogPackage:
        units: tuple[CatalogUnit, ...] = (
            catalog_unit(
                "علبة",
                factor_to_base="1",
                retail_price=box_price,
                is_default_sale=True,
                is_default_purchase=True,
                barcodes=(catalog_barcode(1),),
            ),
        )
        if with_catalog_strip:
            units = (
                *units,
                catalog_unit(
                    "شريط كتالوج",
                    factor_to_base="0.333",
                    retail_price="85.00",
                ),
            )
        return catalog_package(
            sequence=sequence,
            package_id=f"pkg-{sequence:03d}",
            drugs=(
                catalog_drug(
                    "PC-001",
                    name_ar="اباديرو كتالوجي",
                    base_unit_name="علبة",
                    units=units,
                ),
            ),
        )

    signed1 = signed_catalog_package(package(1, "180.00", with_catalog_strip=False))
    preview1 = service.preview_package(actor, signed1)
    assert preview1.conflicts == ()
    result1 = _apply(service, actor, signed1, preview1)
    product_id = int(result1.created_product_ids[0])

    detail = container.catalog.get_product(product_id, actor=actor)
    box = next(unit for unit in detail.units if unit.name_ar == "علبة")
    assert box.catalog_source == "catalog"
    assert box.retail_price == BOX_PRICE

    strip_id = _add_strip(container, actor, product_id, box.id)
    assert _unit_by_name(container, actor, product_id)["شريط"].retail_price == STRIP_PRICE

    signed2 = signed_catalog_package(package(2, "240.00", with_catalog_strip=True))
    preview2 = service.preview_package(actor, signed2)
    assert preview2.conflicts == ()
    assert preview2.requires_price_change is True
    assert preview2.summary.units_update == 1
    assert preview2.summary.units_create == 1
    assert preview2.summary.price_changes == 1
    _apply(service, actor, signed2, preview2)

    units = _unit_by_name(container, actor, product_id)
    assert units["علبة"].retail_price == Money("240.00")
    assert units["شريط"].retail_price == Money("80.00")
    # An explicit catalogue unit price is never overwritten by local derivation.
    assert units["شريط كتالوج"].catalog_source == "catalog"
    assert units["شريط كتالوج"].retail_price == Money("85.00")
    assert units["شريط"].catalog_source == "local"

    with container.db.read() as session:
        histories = list(
            session.scalars(
                select(ProductPriceHistory)
                .where(ProductPriceHistory.unit_id == strip_id)
                .order_by(ProductPriceHistory.id)
            ).all()
        )
        audits = list(
            session.scalars(
                select(AuditLog).where(AuditLog.action == "product_unit.reprice_derived")
            ).all()
        )
    assert len(histories) == 1
    assert histories[0].source == "catalog"
    assert histories[0].catalog_sequence == 2
    assert histories[0].old_price == STRIP_PRICE
    assert histories[0].new_price == Money("80.00")
    assert "pkg-002" in histories[0].reason
    assert len(audits) == 1
    assert "pkg-002" in audits[0].reason


def test_pos_sells_strips_with_exact_stock_deduction(
    container: AppContainer, admin: object
) -> None:
    actor = cast(Actor, admin)
    product_id, box_id = _box_product(container, actor)
    strip_id = _add_strip(container, actor, product_id, box_id)
    stock_in(container, actor, product_id, qty="10", cost="100.00")
    open_shift(container, actor)

    expected = (
        ("1", "0.333", "60.00", "9.667"),
        ("2", "0.667", "120.00", "9.000"),
        ("3", "1.000", "180.00", "8.000"),
    )
    for qty_text_value, expected_base, expected_total, expected_on_hand in expected:
        cart = container.pos.new_cart()
        outcome = container.pos.add_product(
            actor,
            cart,
            product_id=product_id,
            unit_id=strip_id,
            quantity=Quantity(qty_text_value),
        )
        assert outcome.unit_name == "شريط"
        assert outcome.line_total == Money(expected_total)
        item = cart.items[0]
        assert item.qty_base == Quantity(expected_base)
        assert cart.totals().total == Money(expected_total)
        container.sales.post_sale(actor, cart, payment_type="cash")
        detail = container.catalog.get_product(product_id, actor=actor)
        assert detail.on_hand == Quantity(expected_on_hand)


# ---------------------------------------------------------------------- UI
def test_unit_dialog_derives_strip_from_box(
    qtbot: object, container: AppContainer, admin: object
) -> None:
    actor = cast(Actor, admin)
    product_id, box_id = _box_product(container, actor)
    detail = container.catalog.get_product(product_id, actor=actor)

    dialog = UnitDialog(container, detail.units)
    assert hasattr(qtbot, "addWidget")
    qtbot.addWidget(dialog)  # type: ignore[attr-defined]
    assert dialog.is_derived
    assert dialog.factor.isEnabled() is False
    assert dialog.price.isEnabled() is False
    dialog.name.setText("شريط")
    dialog.count.setText("3")
    dialog._refresh_preview()
    assert dialog.factor.text() == "0.333"
    assert dialog.price.text() == "60.00"
    assert "3" in dialog.derived_note.text()
    assert "علبة" in dialog.derived_note.text()

    dialog.on_accept()
    assert dialog.unit_result is not None
    _name, data = dialog.unit_result
    assert data.derived_from_unit_id == box_id
    assert data.sub_unit_count == 3
    assert data.factor_to_base == Quantity("0.333")
    assert data.retail_price == STRIP_PRICE

    new_id = container.catalog.add_unit(actor, product_id, data)
    units = _unit_by_name(container, actor, product_id)
    assert units["شريط"].id == new_id
    assert units["شريط"].factor_to_base == Quantity("0.333")
    assert units["شريط"].retail_price == STRIP_PRICE


def test_products_page_shows_full_barcode_and_copies_prints(
    qtbot: object,
    container: AppContainer,
    admin: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication

    actor = cast(Actor, admin)
    product_id = add_product(
        container,
        actor,
        name="اباديرو اوكس 30 قرص",
        barcode=FULL_BARCODE,
        price="180.00",
        unit_name="علبة",
    )
    page = ProductsPage(container)
    assert hasattr(qtbot, "addWidget")
    qtbot.addWidget(page)  # type: ignore[attr-defined]
    page.show()
    page.refresh()

    assert page._detail is not None
    assert page._detail.id == product_id
    assert page.units_table.rowCount() == 1
    assert page.units_table.item(0, 3) is not None
    assert page.units_table.item(0, 3).text() == FULL_BARCODE  # type: ignore[union-attr]
    assert page.barcodes_table.item(0, 0) is not None
    assert page.barcodes_table.item(0, 0).text() == FULL_BARCODE  # type: ignore[union-attr]
    assert page.units_table.textElideMode() == Qt.TextElideMode.ElideNone
    assert page.barcodes_table.textElideMode() == Qt.TextElideMode.ElideNone
    assert page.barcode_label.text() == FULL_BARCODE
    assert page.meta_label.wordWrap() is True
    assert page.name_label.wordWrap() is True
    lines = page.meta_label.text().splitlines()
    assert len(lines) == 8
    assert all(line.strip() for line in lines)
    assert "180.00" in page.meta_label.text()

    messages: list[tuple[str, str]] = []
    monkeypatch.setattr(
        products_module, "info", lambda parent, title, text: messages.append((title, text))
    )
    page._copy_barcode()
    assert QApplication.clipboard().text() == FULL_BARCODE
    assert any(FULL_BARCODE in text for _, text in messages)

    captured: dict[str, str] = {}

    def fake_print(html: str, parent: object) -> bool:
        captured["html"] = html
        return True

    monkeypatch.setattr(products_module, "_print_barcode_document", fake_print)
    page._print_barcode()
    assert FULL_BARCODE in captured["html"]
    assert "اباديرو اوكس 30 قرص" in captured["html"]
    assert "180.00" in captured["html"]


def test_product_picker_selects_strip_and_quantity(
    qtbot: object, container: AppContainer, admin: object
) -> None:
    actor = cast(Actor, admin)
    product_id, box_id = _box_product(container, actor)
    strip_id = _add_strip(container, actor, product_id, box_id)

    dialog = ProductPickerDialog(container, "اباديرو")
    assert hasattr(qtbot, "addWidget")
    qtbot.addWidget(dialog)  # type: ignore[attr-defined]
    dialog.show()
    assert dialog.table.rowCount() == 1
    select_table_row(dialog.table, 0)
    assert dialog.unit_combo.count() == 2
    strip_index = dialog.unit_combo.findData(strip_id)
    assert strip_index >= 0
    dialog.unit_combo.setCurrentIndex(strip_index)
    dialog.quantity.setText("2")
    dialog._choose()

    assert dialog.selected_product_id == product_id
    assert dialog.selected_unit_id == strip_id
    assert dialog.selected_quantity == Quantity("2")


def test_pos_picker_adds_strip_quantity_to_cart(
    qtbot: object,
    container: AppContainer,
    admin: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    actor = cast(Actor, admin)
    product_id, box_id = _box_product(container, actor)
    strip_id = _add_strip(container, actor, product_id, box_id)
    stock_in(container, actor, product_id, qty="10", cost="100.00")
    open_shift(container, actor)

    class FakePicker:
        def __init__(
            self,
            container: AppContainer,
            text: str = "",
            parent: object = None,
            title: str = "اختيار صنف",
        ) -> None:
            del container, text, parent, title
            self.selected_product_id = product_id
            self.selected_unit_id = strip_id
            self.selected_quantity = Quantity("2")

        def exec(self) -> int:
            return 1

    monkeypatch.setattr(pos_module, "ProductPickerDialog", FakePicker)
    page = PosPage(container)
    qtbot.addWidget(page)  # type: ignore[attr-defined]
    page.show()
    page.refresh()
    page._open_picker("")

    assert len(page.cart.items) == 1
    item = page.cart.items[0]
    assert item.unit_id == strip_id
    assert item.qty_units == Quantity("2")
    assert item.qty_base == Quantity("0.667")
    assert page.total_label.text() == "120.00"
    assert page.table.item(0, 1) is not None
    assert page.table.item(0, 1).text() == "شريط"  # type: ignore[union-attr]
