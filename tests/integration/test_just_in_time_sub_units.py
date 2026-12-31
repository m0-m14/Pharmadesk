"""Just-in-time sub-unit setup: import, service and POS quick dialog."""

from __future__ import annotations

from pathlib import Path
from typing import cast

import pytest
from openpyxl import Workbook
from tests.support import add_product, open_shift, stock_in, user_with_role

from pharmadesk.application.errors import ValidationError
from pharmadesk.application.permissions import Actor, PermissionDeniedError
from pharmadesk.application.unit_inference import STRIP_UNIT, TABLET_UNIT
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.ui.pages import pos as pos_module
from pharmadesk.ui.pages.pos import PosPage, QuickSubUnitDialog

BOX_PRICE = Money("180.00")
STRIP_PRICE = Money("60.00")


def _write_xlsx(path: Path, headers: list[str], rows: list[list[object]]) -> Path:
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(headers)
    for row in rows:
        sheet.append(row)
    workbook.save(path)
    workbook.close()
    return path


def test_import_saves_only_explicit_counts_and_update_can_add_them(
    container: AppContainer,
    admin: object,
    workspace: object,
) -> None:
    actor = cast(Actor, admin)
    exports = workspace.exports  # type: ignore[attr-defined]
    path = _write_xlsx(
        exports / "explicit-counts.xlsx",
        [
            "الاسم العربي",
            "سعر البيع",
            "الوحدة",
            "عدد الشرائط بالعلبة",
            "عدد الأقراص بالعلبة",
            "حجم العبوة",
        ],
        [
            ["دواء صريح 180", "180", "علبة", "3", "30", ""],
            ["دواء 4 شرائط", "120", "علبة", "", "", ""],
            ["دواء عبوة صريحة", "90", "علبة", "", "", "20 قرص"],
        ],
    )
    preview = container.importer.stage(actor, path)
    assert preview.valid_count == 3, preview.rows
    container.importer.commit(actor, preview.job_id)

    explicit_id = container.catalog.search_products(actor=actor, text="دواء صريح")[0].id
    explicit = container.catalog.get_product(explicit_id, actor=actor)
    units = {unit.name_ar: unit for unit in explicit.units}
    assert set(units) == {"علبة", STRIP_UNIT, TABLET_UNIT}
    assert units["علبة"].retail_price == BOX_PRICE
    assert units[STRIP_UNIT].factor_to_base == Quantity("0.333")
    assert units[STRIP_UNIT].retail_price == STRIP_PRICE
    assert units[TABLET_UNIT].factor_to_base == Quantity("0.033")
    assert units[TABLET_UNIT].retail_price == Money("6.00")

    pack_id = container.catalog.search_products(actor=actor, text="دواء عبوة صريحة")[0].id
    pack_detail = container.catalog.get_product(pack_id, actor=actor)
    pack_units = {unit.name_ar: unit for unit in pack_detail.units}
    assert set(pack_units) == {"علبة", TABLET_UNIT}
    assert pack_units[TABLET_UNIT].factor_to_base == Quantity("0.050")
    assert pack_units[TABLET_UNIT].retail_price == Money("4.50")

    # A count mentioned only in the product name stays a suggestion, not data.
    name_only_id = container.catalog.search_products(actor=actor, text="دواء 4 شرائط")[0].id
    name_only = container.catalog.get_product(name_only_id, actor=actor)
    assert [unit.name_ar for unit in name_only.units] == ["علبة"]

    update_path = _write_xlsx(
        exports / "update-counts.xlsx",
        ["الاسم العربي", "عدد الشرائط بالعلبة"],
        [["دواء 4 شرائط", "2"]],
    )
    second = container.importer.stage(actor, update_path, conflict_policy="update_safe_fields")
    assert second.duplicate_count == 1
    container.importer.commit(actor, second.job_id)
    updated = container.catalog.get_product(name_only_id, actor=actor)
    updated_units = {unit.name_ar: unit for unit in updated.units}
    assert set(updated_units) == {"علبة", STRIP_UNIT}
    assert updated_units[STRIP_UNIT].factor_to_base == Quantity("0.500")
    assert updated_units[STRIP_UNIT].retail_price == STRIP_PRICE


def test_ensure_sub_unit_permissions_idempotency_and_pricing(
    container: AppContainer, admin: object
) -> None:
    actor = cast(Actor, admin)
    product_id = add_product(
        container,
        actor,
        name="دواء إعداد سريع",
        barcode="741001",
        price="180.00",
        unit_name="علبة",
    )
    cashier = user_with_role(
        container, actor, username="jit_cashier", role_code="CASHIER"
    )
    accountant = user_with_role(
        container, actor, username="jit_accountant", role_code="ACCOUNTANT"
    )
    with pytest.raises(PermissionDeniedError):
        container.catalog.ensure_sub_unit(accountant, product_id, STRIP_UNIT, 3)

    strip_id = container.catalog.ensure_sub_unit(cashier, product_id, "شرائط", 3)
    assert container.catalog.ensure_sub_unit(cashier, product_id, STRIP_UNIT, 3) == strip_id
    tablet_id = container.catalog.ensure_sub_unit(cashier, product_id, TABLET_UNIT, 20)
    detail = container.catalog.get_product(product_id, actor=actor)
    units = {unit.name_ar: unit for unit in detail.units}
    assert units[STRIP_UNIT].id == strip_id
    assert units[STRIP_UNIT].factor_to_base == Quantity("0.333")
    assert units[STRIP_UNIT].retail_price == STRIP_PRICE
    assert units[STRIP_UNIT].catalog_source == "local"
    assert units[TABLET_UNIT].id == tablet_id
    assert units[TABLET_UNIT].factor_to_base == Quantity("0.050")
    assert units[TABLET_UNIT].retail_price == Money("9.00")

    with pytest.raises(ValidationError):
        container.catalog.ensure_sub_unit(cashier, product_id, STRIP_UNIT, 1)
    with pytest.raises(ValidationError):
        container.catalog.ensure_sub_unit(cashier, product_id, "علبة", 2)


def test_pos_clicking_strip_sets_count_applies_price_and_never_prompts_again(
    qtbot: object,
    container: AppContainer,
    admin: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    actor = cast(Actor, admin)
    product_id = add_product(
        container,
        actor,
        name="دواء بدون عدد",
        barcode="741002",
        price="180.00",
        unit_name="علبة",
    )
    stock_in(container, actor, product_id, qty="10", cost="100.00")
    open_shift(container, actor)

    page = PosPage(container)
    assert hasattr(qtbot, "addWidget")
    qtbot.addWidget(page)  # type: ignore[attr-defined]
    page.resize(760, 560)
    page.show()
    page.refresh()
    page._scan_code("741002")

    assert page._quick_unit_buttons.keys() == {STRIP_UNIT, TABLET_UNIT}
    box_id = page.cart.items[0].unit_id
    container.pos.set_line_discount(
        actor, page.cart, product_id, box_id, Money("5.00")
    )
    page._after_cart_change()
    page._select_last_row()
    assert page.total_label.text() == "175.00"

    # The actual quick dialog exposes presets 2/3/4 and a manual count field.
    probe = QuickSubUnitDialog(container, product_id, STRIP_UNIT, suggested_count=4)
    qtbot.addWidget(probe)  # type: ignore[attr-defined]
    assert probe.count.text() == "4"
    assert set(probe.preset_buttons) == {2, 3, 4}
    probe.preset_buttons[3].click()
    assert probe.count.text() == "3"
    probe.deleteLater()

    seen: list[tuple[str, str]] = []

    def fake_exec(self: QuickSubUnitDialog) -> int:
        seen.append((self.unit_name, self.count.text()))
        self.preset_buttons[3].click()
        self.on_accept()
        return 1 if self.saved_unit_id is not None else 0

    monkeypatch.setattr(pos_module.QuickSubUnitDialog, "exec", fake_exec)
    page._quick_unit_buttons[STRIP_UNIT].click()

    assert seen == [(STRIP_UNIT, "2")]
    detail = container.catalog.get_product(product_id, actor=actor)
    units = {unit.name_ar: unit for unit in detail.units}
    strip = units[STRIP_UNIT]
    assert strip.factor_to_base == Quantity("0.333")
    assert strip.retail_price == STRIP_PRICE

    # Current invoice line converts immediately with the correct price/discount.
    item = page.cart.items[0]
    assert item.unit_name == STRIP_UNIT
    assert item.unit_price == STRIP_PRICE
    assert item.qty_units == Quantity("1")
    assert item.discount == Money.zero()
    assert page.table.item(0, 1).text() == STRIP_UNIT  # type: ignore[union-attr]
    assert page.table.item(0, 4).text() == "60.00"  # type: ignore[union-attr]
    assert page.table.item(0, 5).text() == "0.00"  # type: ignore[union-attr]
    assert page.table.item(0, 6).text() == "60.00"  # type: ignore[union-attr]
    assert page.total_label.text() == "60.00"
    assert strip.id in page._unit_buttons
    assert STRIP_UNIT not in page._quick_unit_buttons
    assert page._unit_buttons[strip.id].isChecked()

    # A later sale uses the saved unit directly and never opens the dialog again.
    page.cart = container.pos.new_cart()
    page._last_code = ""
    page._after_cart_change()
    page._scan_code("741002")
    assert STRIP_UNIT not in page._quick_unit_buttons
    assert strip.id in page._unit_buttons

    def fail_exec(self: QuickSubUnitDialog) -> int:
        raise AssertionError("quick sub-unit dialog must not open again")

    monkeypatch.setattr(pos_module.QuickSubUnitDialog, "exec", fail_exec)
    page._unit_buttons[strip.id].click()
    assert page.cart.items[0].unit_name == STRIP_UNIT
    assert page.cart.items[0].unit_price == STRIP_PRICE
