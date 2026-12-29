"""UI tests for signed master-catalogue sync, Products filters and price history."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import ClassVar, cast

import pytest
from PySide6.QtWidgets import QDialog, QDialogButtonBox, QLabel, QTableWidget
from tests.support import (
    CATALOG_KEY_ID,
    cashier,
    catalog_barcode,
    catalog_drug,
    catalog_keyring,
    catalog_package,
    catalog_unit,
    signed_catalog_package,
    stock_in,
    user_with_role,
)

from pharmadesk.application.catalog_package import CatalogPackageVerificationError
from pharmadesk.application.catalog_sync_service import CatalogSyncService
from pharmadesk.application.dto import (
    CatalogAppliedPackageRow,
    CatalogSyncApplyResult,
    CatalogSyncPreview,
    ProductInput,
    UnitInput,
)
from pharmadesk.application.errors import ConflictError, ValidationError
from pharmadesk.application.permissions import (
    CATALOGUE_SYNC_APPLY,
    CATALOGUE_SYNC_VIEW,
    Actor,
    PermissionDeniedError,
)
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.infrastructure.persistence.models import Manufacturer, Product
from pharmadesk.infrastructure.persistence.session import DEFAULT_CATALOG_URL
from pharmadesk.ui import widgets as widgets_module
from pharmadesk.ui.formatting import unit_money_text
from pharmadesk.ui.pages import catalogue_sync as catalogue_sync_module
from pharmadesk.ui.pages.catalogue_sync import CatalogSyncPreviewDialog, CatalogueSyncPage
from pharmadesk.ui.pages.products import PriceHistoryDialog, ProductsPage
from pharmadesk.ui.widgets import select_table_row

_TAB_TITLES = [
    "الملخص",
    "التعارضات",
    "الشركات المصنعة",
    "الأدوية",
    "الوحدات والباركودات",
    "الحذف والمواد والأسعار",
]


@dataclass
class _Dialogs:
    info: list[tuple[str, str]] = field(default_factory=list)
    warning: list[tuple[str, str]] = field(default_factory=list)
    errors: list[BaseException] = field(default_factory=list)


class _FakePreviewDialog:
    instances: ClassVar[list[_FakePreviewDialog]] = []
    exec_result: ClassVar[int] = 1

    def __init__(
        self,
        preview: CatalogSyncPreview,
        *,
        can_apply: bool,
        parent: object = None,
    ) -> None:
        self.preview = preview
        self.can_apply = can_apply
        self.parent = parent
        self.apply_requested = False
        self.exec_calls = 0
        _FakePreviewDialog.instances.append(self)

    def exec(self) -> int:
        self.exec_calls += 1
        if self.exec_result == 1 and self.can_apply and not self.preview.conflicts:
            self.apply_requested = True
        return self.exec_result


@pytest.fixture()
def fake_dialog(monkeypatch: pytest.MonkeyPatch) -> type[_FakePreviewDialog]:
    _FakePreviewDialog.instances.clear()
    _FakePreviewDialog.exec_result = 1
    monkeypatch.setattr(catalogue_sync_module, "CatalogSyncPreviewDialog", _FakePreviewDialog)
    return _FakePreviewDialog


def _capture_dialogs(monkeypatch: pytest.MonkeyPatch) -> _Dialogs:
    dialogs = _Dialogs()
    monkeypatch.setattr(
        catalogue_sync_module,
        "info",
        lambda parent, title, text: dialogs.info.append((title, text)),
    )
    monkeypatch.setattr(
        catalogue_sync_module,
        "warning",
        lambda parent, title, text: dialogs.warning.append((title, text)),
    )
    monkeypatch.setattr(
        widgets_module,
        "show_exception",
        lambda parent, exc: dialogs.errors.append(exc),
    )
    return dialogs


def _sync(app: AppContainer) -> CatalogSyncService:
    service = CatalogSyncService(app.db, app.clock, keyring=catalog_keyring())
    app.catalog_sync = service
    return service


def _apply_signed(
    service: CatalogSyncService, actor: Actor, signed: bytes
) -> CatalogSyncApplyResult:
    preview = service.preview_package(actor, signed)
    return service.apply_package(
        actor,
        signed,
        plan_hash=preview.plan_hash,
        expected_sequence=preview.expected_last_sequence,
    )


def _catalog_state(app: AppContainer) -> tuple[int, str]:
    status = app.catalog_sync.status(app.require_actor())
    return status.last_sequence, status.last_package_id


def _table_rows(table: QTableWidget) -> list[list[str]]:
    return [
        [
            table.item(row, column).text() if table.item(row, column) else ""
            for column in range(table.columnCount())
        ]
        for row in range(table.rowCount())
    ]


def _headers(table: QTableWidget) -> list[str]:
    return [
        table.horizontalHeaderItem(column).text() if table.horizontalHeaderItem(column) else ""
        for column in range(table.columnCount())
    ]


def _labels(widget: object) -> list[str]:
    return [
        label.text()
        for label in widget.findChildren(QLabel)  # type: ignore[attr-defined]
        if label.text()
    ]


def _two_drug_price_package(sequence: int, price: str) -> bytes:
    return signed_catalog_package(
        catalog_package(
            sequence=sequence,
            skipped_global_codes=("PC-002",),
            drugs=(
                catalog_drug(
                    "PC-001",
                    name_ar="دواء الأسعار",
                    units=(
                        catalog_unit(
                            "علبة",
                            factor_to_base="1",
                            retail_price=price,
                            is_default_sale=True,
                            is_default_purchase=True,
                            barcodes=(catalog_barcode(1),),
                        ),
                    ),
                ),
                catalog_drug(
                    "PC-002",
                    name_ar="دواء مستبعد",
                    units=(
                        catalog_unit(
                            "علبة",
                            factor_to_base="1",
                            retail_price="40.00",
                            is_default_sale=True,
                            is_default_purchase=True,
                            barcodes=(catalog_barcode(2),),
                        ),
                    ),
                ),
            ),
        )
    )


def _create_local_product(
    app: AppContainer,
    actor: Actor,
    *,
    name: str,
    base_unit_name: str = "عبوة",
    unit_name: str = "عبوة محلية",
    barcode: str = "123456",
    price: str = "22.00",
) -> int:
    return app.catalog.create_product(
        actor,
        ProductInput(
            name_ar=name,
            base_unit_name=base_unit_name,
            retail_price=Money(price),
            units=(
                UnitInput(
                    name_ar=unit_name,
                    factor_to_base=Quantity("1"),
                    retail_price=Money(price),
                    barcode=barcode,
                    is_default_sale=True,
                    is_default_purchase=True,
                ),
            ),
        ),
    )


def _link_product(app: AppContainer, product_id: int, global_code: str) -> None:
    with app.db.write_transaction() as session:
        product = session.get(Product, product_id)
        assert product is not None
        product.catalog_global_code = global_code


def _add_local_manufacturer(app: AppContainer, name: str) -> int:
    with app.db.write_transaction() as session:
        row = Manufacturer(name=name, country="", catalog_source="local", is_active=True)
        session.add(row)
        session.flush()
        return row.id


def test_preview_dialog_shows_six_tabs_actions_and_accepts(
    qtbot: object, container: AppContainer, admin: object
) -> None:
    actor = cast(Actor, admin)
    service = _sync(container)
    signed = signed_catalog_package(catalog_package(sequence=1))
    preview = service.preview_package(actor, signed)

    dialog = CatalogSyncPreviewDialog(preview, can_apply=True)
    qtbot.addWidget(dialog)  # type: ignore[attr-defined]

    assert dialog.windowTitle() == f"معاينة حزمة دليل الأدوية — {preview.package_id}"
    assert dialog.tabs.count() == 6
    assert [dialog.tabs.tabText(index) for index in range(dialog.tabs.count())] == _TAB_TITLES
    assert dialog.header_label.text() == (
        "الحزمة: pkg-001 | التسلسل: 1 (آخر تسلسل مطبق: 0، المتوقع: 1) | "
        f"المفتاح: {CATALOG_KEY_ID} | تاريخ الإنشاء: {preview.created_at}\n"
        f"بصمة الخطة: {preview.plan_hash}\n"
        "المستبعدون: لا أحد"
    )
    labels = _labels(dialog)
    assert not any("صلاحية عرض المعاينة فقط" in text for text in labels)
    assert not any("تعارضات حاجزة. لا يمكن تطبيق الحزمة قبل حلها" in text for text in labels)

    ok_button = dialog.buttons.button(QDialogButtonBox.StandardButton.Ok)
    cancel_button = dialog.buttons.button(QDialogButtonBox.StandardButton.Cancel)
    assert ok_button.text() == "تطبيق الحزمة"
    assert ok_button.isEnabled()
    assert cancel_button.text() == "إلغاء"
    assert not cancel_button.isHidden()

    summary = _table_rows(dialog.summary_table)
    assert len(summary) == 18
    assert ["الشركات المصنعة", "جديدة", "1"] in summary
    assert ["الشركات المصنعة", "محدثة", "0"] in summary
    assert ["الأصناف", "جديدة", "1"] in summary
    assert ["الأصناف", "متخطاة (مستبعدة)", "0"] in summary
    assert ["الوحدات", "جديدة", "1"] in summary
    assert ["الباركودات", "مضافة", "1"] in summary
    assert ["الأسعار", "تغييرات سعر البيع", "0"] in summary
    assert ["التعارضات الحاجزة", "الإجمالي", "0"] in summary
    assert dialog.conflicts_table.rowCount() == 0

    assert _table_rows(dialog.manufacturers_table) == [
        ["MFR-001", "الشركة المتحدة للأدوية", "مصر", "إنشاء", "", ""]
    ]
    assert _table_rows(dialog.drugs_table) == [
        [
            "PC-001",
            "باراسيتامول 500 مجم",
            "MFR-001",
            "إنشاء",
            "علبة",
            "متاح للتداول",
            "",
        ]
    ]
    assert _table_rows(dialog.units_table) == [
        [
            "باراسيتامول 500 مجم",
            "علبة",
            "إنشاء",
            "1",
            unit_money_text(Money("25.00")),
            "",
            catalog_barcode(1),
            "",
        ]
    ]
    changes = _table_rows(dialog.changes_table)
    assert len(changes) == 1
    assert changes[0][0] == "باراسيتامول 500 مجم"
    assert changes[0][1] == ""
    assert changes[0][2] == "باراسيتامول 500 mg"
    assert changes[0][3] == ""
    assert changes[0][4] == ""

    dialog.on_accept()
    assert dialog.apply_requested is True
    assert dialog.result() == QDialog.DialogCode.Accepted


def test_preview_dialog_is_read_only_without_apply_permission(
    qtbot: object, container: AppContainer, admin: object
) -> None:
    actor = cast(Actor, admin)
    service = _sync(container)
    signed = signed_catalog_package(catalog_package(sequence=1))
    preview = service.preview_package(actor, signed)

    dialog = CatalogSyncPreviewDialog(preview, can_apply=False)
    qtbot.addWidget(dialog)  # type: ignore[attr-defined]

    labels = _labels(dialog)
    assert any(
        "لديك صلاحية عرض المعاينة فقط. تطبيق الحزم يتطلب صلاحية "
        "«تطبيق مزامنة دليل الأدوية»." in text
        for text in labels
    )
    assert any("صلاحية عرض المعاينة فقط" in text for text in labels)
    ok_button = dialog.buttons.button(QDialogButtonBox.StandardButton.Ok)
    cancel_button = dialog.buttons.button(QDialogButtonBox.StandardButton.Cancel)
    assert ok_button.text() == "إغلاق"
    assert cancel_button.isHidden()

    dialog.on_accept()
    assert dialog.apply_requested is False
    assert dialog.result() == QDialog.DialogCode.Accepted


def test_preview_dialog_shows_blocking_conflicts_and_blocks_apply(
    qtbot: object, container: AppContainer, admin: object
) -> None:
    actor = cast(Actor, admin)
    service = _sync(container)
    product_id = _create_local_product(
        container,
        actor,
        name="دواء محلي",
        base_unit_name="عبوة",
    )
    _link_product(container, product_id, "PC-001")
    signed = signed_catalog_package(catalog_package(sequence=1))
    preview = service.preview_package(actor, signed)
    assert len(preview.conflicts) == 1

    dialog = CatalogSyncPreviewDialog(preview, can_apply=True)
    qtbot.addWidget(dialog)  # type: ignore[attr-defined]

    labels = _labels(dialog)
    expected_note = (
        f"توجد {len(preview.conflicts)} تعارضات حاجزة. لا يمكن تطبيق الحزمة قبل حلها. "
        "لم يتم تعديل أي بيانات."
    )
    assert any(expected_note in text for text in labels)
    assert not any("صلاحية عرض المعاينة فقط" in text for text in labels)

    ok_button = dialog.buttons.button(QDialogButtonBox.StandardButton.Ok)
    cancel_button = dialog.buttons.button(QDialogButtonBox.StandardButton.Cancel)
    assert ok_button.text() == "إغلاق"
    assert cancel_button.isHidden()

    conflicts = _table_rows(dialog.conflicts_table)
    assert len(conflicts) == 1
    assert conflicts[0][0] == "base_unit_changed"
    assert conflicts[0][1] == "PC-001"
    assert conflicts[0][2] == "دواء محلي"
    assert "ممنوع نهائيًا" in conflicts[0][3]

    drugs = _table_rows(dialog.drugs_table)
    assert len(drugs) == 1
    assert drugs[0][1] == "باراسيتامول 500 مجم"
    assert drugs[0][3] == "تعارض"
    assert drugs[0][6] == "تعارض حاجز"

    dialog.on_accept()
    assert dialog.apply_requested is False
    assert dialog.result() == QDialog.DialogCode.Accepted


def test_preview_dialog_price_warning_and_skipped_notes(
    qtbot: object, container: AppContainer, admin: object
) -> None:
    actor = cast(Actor, admin)
    service = _sync(container)
    signed1 = _two_drug_price_package(1, "20.00")
    _apply_signed(service, actor, signed1)
    signed2 = _two_drug_price_package(2, "30.00")
    preview = service.preview_package(actor, signed2)
    assert preview.requires_price_change is True
    assert preview.skipped_global_codes == ("PC-002",)

    dialog = CatalogSyncPreviewDialog(preview, can_apply=True)
    qtbot.addWidget(dialog)  # type: ignore[attr-defined]

    header = dialog.header_label.text()
    assert "المستبعدون: PC-002" in header
    assert "⚠ تتضمن الحزمة تغيير أسعار بيع ويتطلب التطبيق صلاحية تغيير الأسعار" in header

    summary = _table_rows(dialog.summary_table)
    assert ["الأصناف", "متخطاة (مستبعدة)", "1"] in summary
    assert ["الأسعار", "تغييرات سعر البيع", "1"] in summary

    drugs = {row[0]: row for row in _table_rows(dialog.drugs_table)}
    assert drugs["PC-001"][3] == "تحديث"
    assert drugs["PC-001"][6] == ""
    assert drugs["PC-002"][3] == "تخطي"
    assert drugs["PC-002"][6] == "مستبعد من الحزمة (skipped_global_codes)"

    units = _table_rows(dialog.units_table)
    assert len(units) == 1
    assert units[0][0] == "دواء الأسعار"
    assert units[0][1] == "علبة"
    assert units[0][2] == "تحديث"
    assert units[0][4] == unit_money_text(Money("30.00"))
    assert units[0][5] == (f"{unit_money_text(Money('20.00'))} ← {unit_money_text(Money('30.00'))}")

    changes = _table_rows(dialog.changes_table)
    assert len(changes) == 1
    assert changes[0][0] == "دواء الأسعار"
    assert changes[0][4] == (
        f"علبة: {unit_money_text(Money('20.00'))} ← {unit_money_text(Money('30.00'))}"
    )

    dialog.on_accept()
    assert dialog.apply_requested is True


def test_catalogue_sync_page_initial_state_and_invalid_file(
    qtbot: object,
    container: AppContainer,
    admin: object,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    del admin
    service = _sync(container)
    dialogs = _capture_dialogs(monkeypatch)
    page = CatalogueSyncPage(container)
    qtbot.addWidget(page)  # type: ignore[attr-defined]

    assert not page.choose_button.isHidden()
    assert page.choose_button.text() == "اختيار حزمة .pdcat"
    assert page.refresh_button.text() == "تحديث الحالة"
    status = page.status_label.text()
    assert "لم تُطبَّق أي حزمة بعد" in status
    assert "آخر تسلسل مطبق: 0" in status
    assert "التسلسل المتوقع للحزمة التالية: 1" in status
    assert "المفتاح المستخدم آخر مرة: —" in status
    assert "بصمة آخر خطة: —" in status
    assert "عدد الحزم المطبقة: 0" in status
    assert page.online_label.text() == (
        f"المزامنة عبر الإنترنت: مفعّلة ({DEFAULT_CATALOG_URL.rstrip('/')})"
    )
    assert page.keys_label.text() == (
        "مفاتيح التحقق المهيأة (CATALOG_PUBLIC_KEYS): " + CATALOG_KEY_ID
    )
    assert page.preview_label.text() == "لم يتم اختيار حزمة بعد."
    assert page.summary_table.rowCount() == 0
    assert page.conflicts_table.rowCount() == 0
    assert page.history_table.rowCount() == 0

    invalid_path = tmp_path / "invalid.pdcat"
    invalid_path.write_bytes(b"not-a-valid-catalog-package")
    assert page.preview_file(invalid_path) is None
    assert page._preview is None
    assert page._pending_path is None
    assert page.preview_label.text() == "لم يتم اختيار حزمة بعد."
    assert len(dialogs.errors) == 1
    assert isinstance(dialogs.errors[0], CatalogPackageVerificationError)

    assert page.apply_pending() is False
    assert dialogs.warning == [("مزامنة دليل الأدوية", "اختر حزمة وراجع معاينتها أولًا")]
    assert _catalog_state(container) == (0, "")
    assert service.list_applied(container.require_actor()) == []


def test_catalogue_sync_page_preview_apply_flow_and_skipped_codes(
    qtbot: object,
    container: AppContainer,
    admin: object,
    monkeypatch: pytest.MonkeyPatch,
    fake_dialog: type[_FakePreviewDialog],
    tmp_path: Path,
) -> None:
    actor = cast(Actor, admin)
    service = _sync(container)
    dialogs = _capture_dialogs(monkeypatch)
    page = CatalogueSyncPage(container)
    qtbot.addWidget(page)  # type: ignore[attr-defined]

    signed = _two_drug_price_package(1, "20.00")
    path = tmp_path / "pkg-001.pdcat"
    path.write_bytes(signed)

    preview = page.preview_file(path)
    assert preview is not None
    assert preview.package_id == "pkg-001"
    assert preview.sequence == 1
    assert preview.requires_price_change is False
    assert preview.summary.products_create == 1
    assert preview.summary.products_skipped == 1
    assert len(fake_dialog.instances) == 1
    shown = fake_dialog.instances[0]
    assert shown.preview == preview
    assert shown.can_apply is True
    assert shown.parent is page
    assert shown.exec_calls == 1
    assert shown.apply_requested is True

    assert dialogs.errors == []
    assert dialogs.warning == []
    assert len(dialogs.info) == 1
    info_title, info_text = dialogs.info[0]
    assert info_title == "تطبيق حزمة دليل الأدوية"
    assert "تم تطبيق الحزمة pkg-001 (تسلسل 1)." in info_text
    assert "أصناف جديدة: 1 | أصناف محدثة: 0 | شركات جديدة: 1 | شركات محدثة: 0" in info_text

    result = page._last_result
    assert result is not None
    assert result.package_id == "pkg-001"
    assert result.sequence == 1
    assert len(result.created_product_ids) == 1
    assert result.skipped_global_codes == ("PC-002",)
    assert page._preview is None
    assert page._pending_path is None

    preview_text = page.preview_label.text()
    assert f"تم تطبيق الحزمة pkg-001 (تسلسل 1) بنجاح بتاريخ {result.applied_at[:19]}." in (
        preview_text
    )
    assert "أصناف جديدة: 1 — أصناف محدثة: 0 — مستبعدة: PC-002." in preview_text

    assert page.summary_table.rowCount() == 18
    assert ["الأصناف", "متخطاة (مستبعدة)", "1"] in _table_rows(page.summary_table)
    assert page.conflicts_table.rowCount() == 0

    status = page.status_label.text()
    assert "آخر حزمة مطبقة: pkg-001 (تسلسل 1)" in status
    assert "آخر تسلسل مطبق: 1 | التسلسل المتوقع للحزمة التالية: 2" in status
    assert f"المفتاح المستخدم آخر مرة: {CATALOG_KEY_ID}" in status
    assert f"بصمة آخر خطة: {preview.plan_hash}" in status
    assert "عدد الحزم المطبقة: 1" in status

    assert _headers(page.history_table) == [
        "التسلسل",
        "معرّف الحزمة",
        "المفتاح",
        "تاريخ التطبيق",
        "الأدوية",
        "جديدة",
        "محدثة",
        "مستبعدة",
        "المستخدم",
    ]
    assert _table_rows(page.history_table) == [
        [
            "1",
            "pkg-001",
            CATALOG_KEY_ID,
            result.applied_at[:19],
            "2",
            "1",
            "0",
            "1",
            "مدير النظام",
        ]
    ]
    assert _catalog_state(container) == (1, "pkg-001")
    rows: list[CatalogAppliedPackageRow] = service.list_applied(actor)
    assert len(rows) == 1
    assert rows[0].skipped_count == 1
    assert container.catalog.get_product(result.created_product_ids[0], actor=actor).name_ar == (
        "دواء الأسعار"
    )


def test_catalogue_sync_page_pharmacist_can_preview_but_not_apply(
    qtbot: object,
    container: AppContainer,
    admin: object,
    monkeypatch: pytest.MonkeyPatch,
    fake_dialog: type[_FakePreviewDialog],
    tmp_path: Path,
) -> None:
    admin_actor = cast(Actor, admin)
    service = _sync(container)
    dialogs = _capture_dialogs(monkeypatch)
    pharmacist = user_with_role(
        container,
        admin_actor,
        username="pharmacist-ui",
        role_code="PHARMACIST",
        full_name="صيدلي الواجهة",
    )
    assert CATALOGUE_SYNC_VIEW in pharmacist.permissions
    assert CATALOGUE_SYNC_APPLY not in pharmacist.permissions
    container.actor = pharmacist

    page = CatalogueSyncPage(container)
    qtbot.addWidget(page)  # type: ignore[attr-defined]
    assert not page.choose_button.isHidden()

    signed = signed_catalog_package(catalog_package(sequence=1))
    path = tmp_path / "pkg-001.pdcat"
    path.write_bytes(signed)
    preview = page.preview_file(path)
    assert preview is not None
    assert len(fake_dialog.instances) == 1
    shown = fake_dialog.instances[0]
    assert shown.can_apply is False
    assert shown.apply_requested is False
    assert page._preview == preview
    assert page._pending_path == path
    assert page.preview_label.text() == (
        f"الحزمة: pkg-001 | التسلسل: 1 | المفتاح: {CATALOG_KEY_ID} | "
        f"التاريخ: {preview.created_at}\n"
        f"بصمة الخطة: {preview.plan_hash}\n"
        "المستبعدون: لا أحد | لا تعارضات حاجزة"
    )
    assert page.summary_table.rowCount() == 18
    assert page.history_table.rowCount() == 0
    assert "لم تُطبَّق أي حزمة بعد" in page.status_label.text()
    assert dialogs.info == []
    assert dialogs.errors == []

    assert page.apply_pending() is False
    assert len(dialogs.errors) == 1
    denied = dialogs.errors[0]
    assert isinstance(denied, PermissionDeniedError)
    assert denied.permission == CATALOGUE_SYNC_APPLY
    assert dialogs.info == []
    assert page._last_result is None
    assert page._preview is None
    assert page._pending_path is None
    assert _catalog_state(container) == (0, "")
    assert service.list_applied(pharmacist) == []


def test_catalogue_sync_page_hides_choose_from_cashier(
    qtbot: object,
    container: AppContainer,
    admin: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    admin_actor = cast(Actor, admin)
    _sync(container)
    dialogs = _capture_dialogs(monkeypatch)
    cashier_actor = cashier(container, admin_actor)
    assert CATALOGUE_SYNC_VIEW not in cashier_actor.permissions
    container.actor = cashier_actor

    page = CatalogueSyncPage(container)
    qtbot.addWidget(page)  # type: ignore[attr-defined]

    assert page.choose_button.isHidden()
    assert len(dialogs.errors) == 2
    assert all(isinstance(exc, PermissionDeniedError) for exc in dialogs.errors)
    assert all(
        cast(PermissionDeniedError, exc).permission == CATALOGUE_SYNC_VIEW for exc in dialogs.errors
    )
    assert page.status_label.text() == ""
    assert page.preview_label.text() == "لم يتم اختيار حزمة بعد."
    assert page.history_table.rowCount() == 0
    assert dialogs.info == []
    assert dialogs.warning == []


def test_catalogue_sync_page_blocks_conflicting_package_without_changes(
    qtbot: object,
    container: AppContainer,
    admin: object,
    monkeypatch: pytest.MonkeyPatch,
    fake_dialog: type[_FakePreviewDialog],
    tmp_path: Path,
) -> None:
    actor = cast(Actor, admin)
    service = _sync(container)
    dialogs = _capture_dialogs(monkeypatch)
    product_id = _create_local_product(
        container,
        actor,
        name="دواء محلي",
        base_unit_name="عبوة",
    )
    _link_product(container, product_id, "PC-001")
    page = CatalogueSyncPage(container)
    qtbot.addWidget(page)  # type: ignore[attr-defined]

    signed = signed_catalog_package(catalog_package(sequence=1))
    path = tmp_path / "conflict.pdcat"
    path.write_bytes(signed)
    preview = page.preview_file(path)
    assert preview is not None
    assert len(preview.conflicts) == 1
    assert len(fake_dialog.instances) == 1
    shown = fake_dialog.instances[0]
    assert shown.can_apply is True
    assert shown.preview.conflicts
    assert shown.apply_requested is False
    assert page._preview == preview
    assert page._pending_path == path
    assert dialogs.info == []
    assert dialogs.errors == []

    preview_text = page.preview_label.text()
    assert "⚠ تعارضات حاجزة: 1" in preview_text
    assert "لا تعارضات حاجزة" not in preview_text
    assert ["التعارضات الحاجزة", "الإجمالي", "1"] in _table_rows(page.summary_table)
    conflicts = _table_rows(page.conflicts_table)
    assert len(conflicts) == 1
    assert conflicts[0][0] == "base_unit_changed"
    assert conflicts[0][1] == "PC-001"
    assert conflicts[0][2] == "دواء محلي"
    assert "ممنوع نهائيًا" in conflicts[0][3]

    assert page.apply_pending() is False
    assert dialogs.warning == [
        (
            "مزامنة دليل الأدوية",
            "لا يمكن تطبيق الحزمة لوجود تعارضات حاجزة. لم يتم تعديل أي بيانات.",
        )
    ]
    assert dialogs.info == []
    assert dialogs.errors == []
    assert page._preview == preview
    assert page._pending_path == path
    assert page._last_result is None
    assert _catalog_state(container) == (0, "")
    assert service.list_applied(actor) == []
    assert page.history_table.rowCount() == 0


def test_catalogue_sync_page_refuses_stale_preview_after_data_change(
    qtbot: object,
    container: AppContainer,
    admin: object,
    monkeypatch: pytest.MonkeyPatch,
    fake_dialog: type[_FakePreviewDialog],
    tmp_path: Path,
) -> None:
    actor = cast(Actor, admin)
    service = _sync(container)
    dialogs = _capture_dialogs(monkeypatch)
    fake_dialog.exec_result = 0
    page = CatalogueSyncPage(container)
    qtbot.addWidget(page)  # type: ignore[attr-defined]

    signed = signed_catalog_package(catalog_package(sequence=1))
    path = tmp_path / "stale.pdcat"
    path.write_bytes(signed)
    stale = page.preview_file(path)
    assert stale is not None
    assert len(fake_dialog.instances) == 1
    assert fake_dialog.instances[0].apply_requested is False
    assert page._pending_path == path
    assert page._preview == stale
    assert page._last_result is None
    assert dialogs.errors == []
    assert dialogs.info == []
    assert dialogs.warning == []

    _add_local_manufacturer(container, "الشركة المتحدة للأدوية")
    fresh = service.preview_package(actor, signed)
    assert fresh.plan_hash != stale.plan_hash
    assert fresh.manufacturers[0].action == "update"

    assert page.apply_pending() is False
    assert len(dialogs.errors) == 1
    conflict = dialogs.errors[0]
    assert isinstance(conflict, ConflictError)
    assert "تغيرت حالة البيانات أو الخطة منذ المعاينة الأخيرة" in str(conflict)
    assert "أعد معاينة الحزمة ثم طبقها." in str(conflict)
    assert dialogs.info == []
    assert dialogs.warning == []
    assert page._last_result is None
    assert page._preview is None
    assert page._pending_path is None
    assert _catalog_state(container) == (0, "")
    assert service.list_applied(actor) == []
    assert page.history_table.rowCount() == 0
    assert "لم تُطبَّق أي حزمة بعد" in page.status_label.text()


def test_catalogue_sync_page_price_change_requires_price_permission(
    qtbot: object,
    container: AppContainer,
    admin: object,
    monkeypatch: pytest.MonkeyPatch,
    fake_dialog: type[_FakePreviewDialog],
    tmp_path: Path,
) -> None:
    admin_actor = cast(Actor, admin)
    service = _sync(container)
    signed1 = _two_drug_price_package(1, "20.00")
    result1 = _apply_signed(service, admin_actor, signed1)
    product_id = result1.created_product_ids[0]

    sync_only = Actor(
        user_id=admin_actor.user_id,
        username="sync-only-ui",
        full_name="منفذ المزامنة",
        role_code="ADMIN",
        permissions=frozenset({CATALOGUE_SYNC_VIEW, CATALOGUE_SYNC_APPLY}),
    )
    container.actor = sync_only
    dialogs = _capture_dialogs(monkeypatch)
    page = CatalogueSyncPage(container)
    qtbot.addWidget(page)  # type: ignore[attr-defined]
    assert not page.choose_button.isHidden()

    signed2 = _two_drug_price_package(2, "30.00")
    path = tmp_path / "pkg-002.pdcat"
    path.write_bytes(signed2)
    preview = page.preview_file(path)
    assert preview is not None
    assert preview.package_id == "pkg-002"
    assert preview.sequence == 2
    assert preview.requires_price_change is True
    assert preview.conflicts == ()
    assert len(fake_dialog.instances) == 1
    shown = fake_dialog.instances[0]
    assert shown.can_apply is True
    assert shown.apply_requested is True

    assert len(dialogs.errors) == 1
    error = dialogs.errors[0]
    assert isinstance(error, ValidationError)
    assert "أسعار البيع" in str(error)
    assert dialogs.info == []
    assert dialogs.warning == []
    assert page._last_result is None
    assert page._preview is None
    assert page._pending_path is None
    assert page.preview_label.text() == (
        f"الحزمة: pkg-002 | التسلسل: 2 | المفتاح: {CATALOG_KEY_ID} | "
        f"التاريخ: {preview.created_at}\n"
        f"بصمة الخطة: {preview.plan_hash}\n"
        "المستبعدون: PC-002 | ⚠ تتضمن تغيير أسعار بيع (تتطلب صلاحية تغيير الأسعار) | "
        "لا تعارضات حاجزة"
    )
    assert _catalog_state(container) == (1, "pkg-001")
    assert [row.sequence for row in service.list_applied(admin_actor)] == [1]
    assert page.history_table.rowCount() == 1
    assert container.catalog.get_product(product_id, actor=admin_actor).retail_price == Money(
        "20.00"
    )


def _three_status_package() -> bytes:
    return signed_catalog_package(
        catalog_package(
            sequence=1,
            drugs=(
                catalog_drug(
                    "PC-001",
                    name_ar="دواء نشط",
                    trade_status="active",
                    units=(
                        catalog_unit(
                            "علبة",
                            factor_to_base="1",
                            retail_price="25.00",
                            is_default_sale=True,
                            is_default_purchase=True,
                            barcodes=(catalog_barcode(1),),
                        ),
                    ),
                ),
                catalog_drug(
                    "PC-002",
                    name_ar="دواء موقوف",
                    trade_status="suspended",
                    units=(
                        catalog_unit(
                            "علبة",
                            factor_to_base="1",
                            retail_price="30.00",
                            is_default_sale=True,
                            is_default_purchase=True,
                            barcodes=(catalog_barcode(2),),
                        ),
                    ),
                ),
                catalog_drug(
                    "PC-003",
                    name_ar="دواء مسحوب",
                    trade_status="withdrawn",
                    units=(
                        catalog_unit(
                            "علبة",
                            factor_to_base="1",
                            retail_price="35.00",
                            is_default_sale=True,
                            is_default_purchase=True,
                            barcodes=(catalog_barcode(3),),
                        ),
                    ),
                ),
            ),
        )
    )


def test_products_page_catalog_source_and_trade_filters_and_details(
    qtbot: object,
    container: AppContainer,
    admin: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    actor = cast(Actor, admin)
    service = _sync(container)
    dialogs = _capture_dialogs(monkeypatch)
    result = _apply_signed(service, actor, _three_status_package())
    assert len(result.created_product_ids) == 3
    local_id = _create_local_product(
        container,
        actor,
        name="دواء محلي",
        base_unit_name="علبة",
        unit_name="علبة",
        barcode="123456",
        price="10.00",
    )

    page = ProductsPage(container)
    qtbot.addWidget(page)  # type: ignore[attr-defined]
    page.show()
    page.refresh()
    assert dialogs.errors == []

    assert _headers(page.table) == [
        "الصنف",
        "المادة العلمية",
        "الباركود",
        "السعر",
        "الرصيد",
        "حد الطلب",
        "الحالة",
        "التداول",
        "المصدر",
    ]
    assert page.table.rowCount() == 4
    rows = {row[0]: row for row in _table_rows(page.table)}
    assert set(rows) == {"دواء نشط", "دواء موقوف", "دواء مسحوب", "دواء محلي"}
    assert (rows["دواء نشط"][7], rows["دواء نشط"][8]) == (
        "متاح للتداول",
        "دليل الأدوية",
    )
    assert (rows["دواء موقوف"][7], rows["دواء موقوف"][8]) == (
        "موقوف مؤقتًا",
        "دليل الأدوية",
    )
    assert (rows["دواء مسحوب"][7], rows["دواء مسحوب"][8]) == (
        "مسحوب من التداول",
        "دليل الأدوية",
    )
    assert (rows["دواء محلي"][7], rows["دواء محلي"][8]) == ("متاح للتداول", "محلي")

    assert [page.catalog_filter.itemData(i) for i in range(page.catalog_filter.count())] == [
        "",
        "local",
        "catalog",
    ]
    assert [page.catalog_filter.itemText(i) for i in range(page.catalog_filter.count())] == [
        "كل المصادر",
        "محلي",
        "دليل الأدوية",
    ]
    assert [page.trade_filter.itemData(i) for i in range(page.trade_filter.count())] == [
        "",
        "active",
        "suspended",
        "withdrawn",
    ]
    assert [page.trade_filter.itemText(i) for i in range(page.trade_filter.count())] == [
        "كل حالات التداول",
        "متاح للتداول",
        "موقوف مؤقتًا",
        "مسحوب من التداول",
    ]

    page.catalog_filter.setCurrentIndex(page.catalog_filter.findData("catalog"))
    assert page.table.rowCount() == 3
    assert {row[8] for row in _table_rows(page.table)} == {"دليل الأدوية"}
    assert {row.catalog_source for row in page._rows} == {"catalog"}
    assert {row.catalog_sequence for row in page._rows} == {1}

    page.trade_filter.setCurrentIndex(page.trade_filter.findData("withdrawn"))
    assert page.table.rowCount() == 1
    assert _table_rows(page.table)[0][0] == "دواء مسحوب"
    assert page._rows[0].name_ar == "دواء مسحوب"

    page.catalog_filter.setCurrentIndex(page.catalog_filter.findData("local"))
    assert page.table.rowCount() == 0
    assert page._rows == []
    assert page._detail is None
    assert page.name_label.text() == "لا توجد أصناف مطابقة"
    assert page.meta_label.text() == ""
    assert page.units_table.rowCount() == 0
    assert page.barcodes_table.rowCount() == 0
    assert page.ingredients_table.rowCount() == 0

    page.catalog_filter.setCurrentIndex(page.catalog_filter.findData(""))
    page.trade_filter.setCurrentIndex(page.trade_filter.findData(""))
    page.refresh()
    rows = {row[0]: row for row in _table_rows(page.table)}
    assert page.table.rowCount() == 4

    def _displayed_row_index(name: str) -> int:
        return next(index for index, row in enumerate(_table_rows(page.table)) if row[0] == name)

    selected_name = "دواء موقوف"
    select_table_row(page.table, _displayed_row_index(selected_name))
    detail = page._detail
    assert detail is not None
    assert detail.name_ar == selected_name
    assert detail.catalog_source == "catalog"
    assert detail.catalog_global_code == "PC-002"
    assert detail.catalog_sequence == 1
    assert detail.trade_status == "suspended"
    meta = page.meta_label.text()
    assert "المصدر: دليل الأدوية" in meta
    assert "الكود العالمي: PC-002" in meta
    assert "تسلسل المزامنة: 1" in meta
    assert "حالة التداول: موقوف مؤقتًا" in meta
    assert _headers(page.units_table) == [
        "الوحدة",
        "المعامل",
        "السعر",
        "باركود",
        "أساسية",
        "المصدر",
    ]
    assert _table_rows(page.units_table) == [
        [
            "علبة",
            "1",
            unit_money_text(Money("30.00")),
            catalog_barcode(2),
            "نعم",
            "دليل الأدوية",
        ]
    ]
    assert _headers(page.barcodes_table) == [
        "الباركود",
        "الوحدة",
        "النوع",
        "رئيسي",
        "المصدر",
    ]
    assert _table_rows(page.barcodes_table) == [
        [catalog_barcode(2), "علبة", "EAN-13", "نعم", "دليل الأدوية"]
    ]

    select_table_row(page.table, _displayed_row_index("دواء محلي"))
    local_detail = page._detail
    assert local_detail is not None
    assert local_detail.id == local_id
    assert local_detail.name_ar == "دواء محلي"
    assert local_detail.catalog_source == "local"
    assert local_detail.catalog_global_code == ""
    assert local_detail.catalog_sequence is None
    assert local_detail.trade_status == "active"
    local_meta = page.meta_label.text()
    assert "المصدر: محلي" in local_meta
    assert "الكود العالمي: —" in local_meta
    assert "تسلسل المزامنة: —" in local_meta
    assert "حالة التداول: متاح للتداول" in local_meta
    assert _table_rows(page.units_table) == [
        ["علبة", "1", unit_money_text(Money("10.00")), "123456", "نعم", "محلي"]
    ]
    assert _table_rows(page.barcodes_table) == [["123456", "علبة", "INTERNAL", "نعم", "محلي"]]
    # Keep the mapping lookup intentionally used through the UI table refresh.
    assert rows["دواء محلي"][8] == "محلي"


def test_price_history_dialog_marks_catalog_and_manual_sources(
    qtbot: object, container: AppContainer, admin: object
) -> None:
    actor = cast(Actor, admin)
    service = _sync(container)
    signed1 = _two_drug_price_package(1, "20.00")
    result1 = _apply_signed(service, actor, signed1)
    product_id = result1.created_product_ids[0]
    signed2 = _two_drug_price_package(2, "30.00")
    _apply_signed(service, actor, signed2)
    detail = container.catalog.get_product(product_id, actor=actor)
    unit_id = detail.units[0].id
    container.catalog.change_price(
        actor,
        product_id=product_id,
        unit_id=unit_id,
        new_price=Money("35.00"),
        reason="تعديل يدوي",
    )
    stock_in(container, actor, product_id, qty="5", batch_no="PH-1", cost="12.00")
    rows = container.catalog.price_history(actor, product_id)
    assert len(rows) == 3

    dialog = PriceHistoryDialog("دواء الأسعار", list(rows))
    qtbot.addWidget(dialog)  # type: ignore[attr-defined]
    table = dialog.findChild(QTableWidget)
    assert table is not None
    assert _headers(table) == [
        "التاريخ",
        "النوع",
        "المرجع",
        "المورد",
        "الوحدة",
        "القيمة السابقة",
        "القيمة الجديدة",
        "المستخدم",
        "المصدر",
    ]
    assert table.rowCount() == len(rows) == 3
    table_rows = _table_rows(table)
    assert ("بيع", "دليل الأدوية (تسلسل 2)") in {(row[1], row[8]) for row in table_rows}
    assert ("بيع", "يدوي") in {(row[1], row[8]) for row in table_rows}
    assert ("شراء", "يدوي") in {(row[1], row[8]) for row in table_rows}
    catalog_row = next(row for row in table_rows if row[8] == "دليل الأدوية (تسلسل 2)")
    assert catalog_row[1] == "بيع"
    assert catalog_row[5] == "20.00"
    assert catalog_row[6] == "30.00"
    manual_row = next(row for row in table_rows if row[1] == "بيع" and row[8] == "يدوي")
    assert manual_row[5] == "30.00"
    assert manual_row[6] == "35.00"

    labels = _labels(dialog)
    assert any(
        "تغييرات سعر البيع: 2 — سطور تكلفة الشراء: 1." in text
        and "تكلفة الشراء تظهر فقط لمن يملك صلاحية التكلفة أو الشراء، وهي قراءة فقط." in text
        for text in labels
    )
    ok_button = dialog.buttons.button(QDialogButtonBox.StandardButton.Ok)
    cancel_button = dialog.buttons.button(QDialogButtonBox.StandardButton.Cancel)
    assert ok_button.text() == "إغلاق"
    assert cancel_button.isHidden()
