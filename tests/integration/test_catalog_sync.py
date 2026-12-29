"""Integration tests for signed master-catalogue sync: preview and atomic apply."""

from __future__ import annotations

import copy
import hashlib
import json
from dataclasses import asdict
from pathlib import Path
from typing import cast

import pytest
from sqlalchemy import func, select
from tests.support import (
    CATALOG_KEY_ID,
    CATALOG_PUBLIC_KEY,
    add_supplier,
    cashier,
    catalog_barcode,
    catalog_drug,
    catalog_ingredient,
    catalog_keyring,
    catalog_manufacturer,
    catalog_package,
    catalog_unit,
    open_shift,
    signed_catalog_package,
    stock_in,
    user_with_role,
)

from pharmadesk.application.audit import verify_audit_chain
from pharmadesk.application.catalog_keys import CatalogKeyError
from pharmadesk.application.catalog_online import (
    CatalogOnlineDisabledError,
    CatalogOnlineError,
    HttpCatalogClient,
)
from pharmadesk.application.catalog_package import CatalogPackageVerificationError
from pharmadesk.application.catalog_sync_service import CatalogSyncService
from pharmadesk.application.dto import (
    IngredientInput,
    ProductInput,
    PurchaseLineInput,
    ReturnLineInput,
    UnitInput,
)
from pharmadesk.application.errors import ConflictError, NotFoundError, ValidationError
from pharmadesk.application.permissions import (
    CATALOGUE_PRICE_CHANGE,
    CATALOGUE_SYNC_APPLY,
    CATALOGUE_SYNC_VIEW,
    Actor,
    PasswordChangeRequiredError,
    PermissionDeniedError,
)
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.bootstrap.paths import WorkspacePaths
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.infrastructure.persistence.models import (
    AuditLog,
    Barcode,
    CatalogAppliedPackage,
    CatalogState,
    Category,
    Manufacturer,
    Product,
    ProductIngredient,
    ProductPriceHistory,
    ProductUnit,
)
from pharmadesk.infrastructure.persistence.session import DEFAULT_CATALOG_URL

_COUNT_MODELS = (
    Manufacturer,
    Product,
    ProductUnit,
    Barcode,
    ProductIngredient,
    ProductPriceHistory,
    CatalogState,
    CatalogAppliedPackage,
    AuditLog,
)


def _sync(app: AppContainer, online: HttpCatalogClient | None = None) -> CatalogSyncService:
    service = CatalogSyncService(app.db, app.clock, keyring=catalog_keyring(), online=online)
    app.catalog_sync = service
    return service


def _apply(
    service: CatalogSyncService,
    actor: Actor,
    signed: bytes | str,
    preview: object,
) -> object:
    return service.apply_package(
        actor,
        signed,
        plan_hash=preview.plan_hash,  # type: ignore[attr-defined]
        expected_sequence=preview.expected_last_sequence,  # type: ignore[attr-defined]
    )


def _link_product(app: AppContainer, product_id: int, global_code: str) -> None:
    with app.db.write_transaction() as session:
        product = session.get(Product, product_id)
        assert product is not None
        product.catalog_global_code = global_code


def _catalog_state(app: AppContainer) -> tuple[int, str]:
    with app.db.read() as session:
        state = session.get(CatalogState, 1)
        assert state is not None
        return state.last_sequence, state.last_package_id


def _table_counts(app: AppContainer) -> dict[str, int]:
    with app.db.read() as session:
        return {
            model.__tablename__: int(session.scalar(select(func.count()).select_from(model)) or 0)
            for model in _COUNT_MODELS
        }


def _local_manufacturer(
    app: AppContainer,
    name: str,
    *,
    country: str = "",
    catalog_key: str | None = None,
    catalog_source: str = "local",
    is_active: bool = True,
) -> int:
    with app.db.write_transaction() as session:
        row = Manufacturer(
            name=name,
            country=country,
            catalog_key=catalog_key,
            catalog_source=catalog_source,
            is_active=is_active,
        )
        session.add(row)
        session.flush()
        return row.id


def _add_category(app: AppContainer, name: str) -> int:
    with app.db.write_transaction() as session:
        row = Category(name_ar=name)
        session.add(row)
        session.flush()
        return row.id


def _create_local_product(
    app: AppContainer,
    actor: Actor,
    *,
    name: str,
    base_unit_name: str,
    unit_name: str,
    barcode: str,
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


def test_status_permissions_and_default_keyring(container: AppContainer, admin: object) -> None:
    actor = cast(Actor, admin)
    default_service = CatalogSyncService(container.db, container.clock)
    status = default_service.status(actor)
    assert status.last_sequence == 0
    assert status.last_package_id == ""
    assert status.next_sequence == 1
    assert status.applied_package_count == 0
    assert status.keyring_key_ids == ()
    assert status.online_enabled is True
    assert status.online_base_url == DEFAULT_CATALOG_URL.rstrip("/")
    assert default_service.list_applied(actor) == []
    assert default_service.online is None
    assert default_service.keyring.key_ids == ()

    signed = signed_catalog_package()
    with pytest.raises(CatalogPackageVerificationError) as exc:
        default_service.preview_package(actor, signed)
    assert CATALOG_KEY_ID in str(exc.value)

    service = _sync(container)
    no_view = Actor(
        user_id=actor.user_id,
        username="noview",
        full_name="بلا صلاحية",
        role_code="CASHIER",
        permissions=frozenset(),
    )
    for call in (
        lambda: service.status(no_view),
        lambda: service.list_applied(no_view),
        lambda: service.preview_package(no_view, signed),
        lambda: service.preview_file(no_view, "not-there.pdcat"),
    ):
        with pytest.raises(PermissionDeniedError) as denied:
            call()
        assert denied.value.permission == CATALOGUE_SYNC_VIEW
    for call in (
        lambda: service.apply_package(no_view, signed, plan_hash="0" * 64),
        lambda: service.apply_file(no_view, "not-there.pdcat", plan_hash="0" * 64),
    ):
        with pytest.raises(PermissionDeniedError) as denied:
            call()
        assert denied.value.permission == CATALOGUE_SYNC_APPLY

    pending = Actor(
        user_id=actor.user_id,
        username="pending",
        full_name="كلمة مرور مؤقتة",
        role_code="ADMIN",
        permissions=frozenset({CATALOGUE_SYNC_VIEW, CATALOGUE_SYNC_APPLY}),
        must_change_password=True,
    )
    with pytest.raises(PasswordChangeRequiredError):
        service.status(pending)
    with pytest.raises(PasswordChangeRequiredError):
        service.apply_package(pending, signed, plan_hash="0" * 64)

    pharmacist = user_with_role(
        container,
        actor,
        username="pharm1",
        role_code="PHARMACIST",
        full_name="صيدلي",
    )
    assert CATALOGUE_SYNC_VIEW in pharmacist.permissions
    assert CATALOGUE_PRICE_CHANGE in pharmacist.permissions
    assert CATALOGUE_SYNC_APPLY not in pharmacist.permissions
    preview = service.preview_package(pharmacist, signed)
    assert preview.package_id == "pkg-001"
    with pytest.raises(PermissionDeniedError) as denied:
        service.apply_package(
            pharmacist,
            signed,
            plan_hash=preview.plan_hash,
            expected_sequence=preview.expected_last_sequence,
        )
    assert denied.value.permission == CATALOGUE_SYNC_APPLY
    assert _catalog_state(container) == (0, "")

    cashier_actor = cashier(container, actor)
    assert CATALOGUE_SYNC_VIEW not in cashier_actor.permissions
    assert CATALOGUE_SYNC_APPLY not in cashier_actor.permissions
    with pytest.raises(PermissionDeniedError) as denied:
        service.status(cashier_actor)
    assert denied.value.permission == CATALOGUE_SYNC_VIEW


def test_preview_is_read_only_deterministic_and_file_helpers(
    container: AppContainer, admin: object, tmp_path: Path
) -> None:
    actor = cast(Actor, admin)
    service = _sync(container)
    signed = signed_catalog_package(catalog_package(sequence=1))
    before = _table_counts(container)

    preview = service.preview_package(actor, signed)
    same_text = service.preview_package(actor, signed.decode("utf-8"))
    assert preview == same_text
    assert _table_counts(container) == before
    assert len(preview.plan_hash) == 64
    assert preview.plan_hash == preview.plan_hash.lower()
    assert all(ch in "0123456789abcdef" for ch in preview.plan_hash)
    assert preview.package_id == "pkg-001"
    assert preview.sequence == 1
    assert preview.created_at == "2026-12-26T10:00:00Z"
    assert preview.key_id == CATALOG_KEY_ID
    assert preview.expected_last_sequence == 0
    assert preview.last_sequence == 0
    assert preview.requires_price_change is False
    assert preview.conflicts == ()
    assert preview.skipped_global_codes == ()
    assert preview.summary.manufacturers_create == 1
    assert preview.summary.products_create == 1
    assert preview.summary.units_create == 1
    assert preview.summary.ingredients_added == 1
    assert preview.summary.barcodes_added == 1
    assert preview.summary.conflicts == 0
    assert preview.summary.price_changes == 0
    assert len(preview.manufacturers) == 1
    mfr_plan = preview.manufacturers[0]
    assert (mfr_plan.code, mfr_plan.name, mfr_plan.country) == (
        "MFR-001",
        "الشركة المتحدة للأدوية",
        "مصر",
    )
    assert mfr_plan.action == "create"
    assert mfr_plan.manufacturer_id is None
    assert len(preview.drugs) == 1
    drug_plan = preview.drugs[0]
    assert drug_plan.global_code == "PC-001"
    assert drug_plan.action == "create"
    assert drug_plan.product_id is None
    assert drug_plan.trade_status == "active"
    assert drug_plan.skipped is False
    assert drug_plan.conflict is False
    assert drug_plan.ingredients_added == ("باراسيتامول 500 mg",)
    assert len(drug_plan.units) == 1
    assert drug_plan.units[0].action == "create"
    assert drug_plan.units[0].barcodes == (catalog_barcode(1),)
    assert drug_plan.units[0].barcodes_added == (catalog_barcode(1),)

    path = tmp_path / "master-001.pdcat"
    service.save_package_file(path, signed)
    assert service.preview_file(actor, path) == preview
    assert service.preview_file(actor, str(path)) == preview
    assert _table_counts(container) == before

    with pytest.raises(CatalogPackageVerificationError):
        service.save_package_file(tmp_path / "master-001.json", signed)
    wrong = tmp_path / "master-001.json"
    wrong.write_bytes(signed)
    with pytest.raises(CatalogPackageVerificationError) as exc:
        service.preview_file(actor, wrong)
    assert ".pdcat" in str(exc.value)
    with pytest.raises(CatalogPackageVerificationError) as exc:
        service.preview_file(actor, tmp_path / "missing.pdcat")
    assert "تعذر قراءة" in str(exc.value)
    with pytest.raises(ValidationError) as exc:
        service.apply_file(actor, wrong, plan_hash=preview.plan_hash, expected_sequence=0)
    assert "امتداد" in str(exc.value)
    with pytest.raises(ValidationError) as exc:
        service.apply_file(
            actor,
            tmp_path / "missing.pdcat",
            plan_hash=preview.plan_hash,
            expected_sequence=0,
        )
    assert "تعذر قراءة" in str(exc.value)
    assert _table_counts(container) == before
    assert _catalog_state(container) == (0, "")


def test_signature_failures_leave_state_untouched(container: AppContainer, admin: object) -> None:
    actor = cast(Actor, admin)
    service = _sync(container)
    signed = signed_catalog_package(catalog_package(sequence=1))
    before = _table_counts(container)

    parsed = json.loads(signed.decode("utf-8"))
    bad_signature = copy.deepcopy(parsed)
    first = bad_signature["signature"][0]
    bad_signature["signature"] = ("0" if first != "0" else "1") + bad_signature["signature"][1:]
    tampered_signature = json.dumps(bad_signature, ensure_ascii=False).encode("utf-8")
    tampered_payload_obj = copy.deepcopy(parsed)
    tampered_payload_obj["payload"]["package_id"] = "pkg-forged"
    tampered_payload = json.dumps(tampered_payload_obj, ensure_ascii=False).encode("utf-8")
    unknown_key = signed_catalog_package(key_id="unknown-key")
    wrong_seed = signed_catalog_package(seed=bytes([7]) * 32)

    for bad in (tampered_signature, tampered_payload, unknown_key, wrong_seed, b"{not json"):
        with pytest.raises(CatalogPackageVerificationError):
            service.preview_package(actor, bad)
        with pytest.raises(CatalogPackageVerificationError):
            service.apply_package(actor, bad, plan_hash="0" * 64)
        assert _catalog_state(container) == (0, "")
        assert _table_counts(container) == before

    with pytest.raises(CatalogPackageVerificationError) as exc:
        service.preview_package(actor, unknown_key)
    assert "unknown-key" in str(exc.value)
    with pytest.raises(CatalogPackageVerificationError) as exc:
        service.preview_package(actor, wrong_seed)
    assert "توقيع الحزمة غير صالح" in str(exc.value)


def test_apply_creates_catalog_records_and_writes_audit(
    container: AppContainer, admin: object, tmp_path: Path
) -> None:
    actor = cast(Actor, admin)
    service = _sync(container)
    signed = signed_catalog_package(catalog_package(sequence=1))
    path = tmp_path / "master-001.pdcat"
    service.save_package_file(path, signed)
    before = _table_counts(container)
    preview = service.preview_file(actor, path)

    result = service.apply_file(
        actor,
        path,
        plan_hash=f" {preview.plan_hash.upper()} ",
        expected_sequence=preview.expected_last_sequence,
    )
    assert result.package_id == "pkg-001"
    assert result.sequence == 1
    assert result.key_id == CATALOG_KEY_ID
    assert result.plan_hash == preview.plan_hash
    assert result.applied_at
    assert result.created_manufacturer_count == 1
    assert result.updated_manufacturer_count == 0
    assert len(result.created_product_ids) == 1
    assert result.updated_product_ids == ()
    assert result.skipped_global_codes == ()
    assert result.summary == preview.summary
    product_id = result.created_product_ids[0]

    after = _table_counts(container)
    assert after["manufacturers"] == before["manufacturers"] + 1
    assert after["products"] == before["products"] + 1
    assert after["product_units"] == before["product_units"] + 1
    assert after["barcodes"] == before["barcodes"] + 1
    assert after["product_ingredients"] == before["product_ingredients"] + 1
    assert after["product_price_history"] == before["product_price_history"]
    assert after["catalog_state"] == before["catalog_state"] == 1
    assert after["catalog_applied_packages"] == before["catalog_applied_packages"] + 1
    assert after["audit_log"] == before["audit_log"] + 1

    status = service.status(actor)
    assert (status.last_sequence, status.next_sequence) == (1, 2)
    assert status.last_package_id == "pkg-001"
    assert status.last_key_id == CATALOG_KEY_ID
    assert status.last_plan_hash == preview.plan_hash
    assert status.updated_at == result.applied_at
    assert status.applied_package_count == 1
    assert status.keyring_key_ids == (CATALOG_KEY_ID,)
    applied_rows = service.list_applied(actor)
    assert len(applied_rows) == 1
    applied_row = applied_rows[0]
    assert applied_row.package_id == "pkg-001"
    assert applied_row.sequence == 1
    assert applied_row.key_id == CATALOG_KEY_ID
    assert applied_row.plan_hash == preview.plan_hash
    assert applied_row.applied_at == result.applied_at
    assert applied_row.applied_by_name == "مدير النظام"
    assert applied_row.manufacturer_count == 1
    assert applied_row.drug_count == 1
    assert applied_row.created_product_count == 1
    assert applied_row.updated_product_count == 0
    assert applied_row.skipped_count == 0
    assert json.loads(applied_row.summary_json) == asdict(preview.summary)

    detail = container.catalog.get_product(product_id, actor=actor)
    assert detail.name_ar == "باراسيتامول 500 مجم"
    assert detail.name_en == "Paracetamol"
    assert detail.scientific_name == "Paracetamol"
    assert detail.form == "أقراص"
    assert detail.strength == "500 mg"
    assert detail.route == "فموي"
    assert detail.pack_size == "20 قرصًا"
    assert detail.atc_code == "N02BE01"
    assert detail.registration_no == "REG-001"
    assert detail.storage_conditions == "أقل من 30°م"
    assert detail.is_prescription is False
    assert detail.base_unit_name == "علبة"
    assert detail.manufacturer == "الشركة المتحدة للأدوية"
    assert detail.manufacturer_id is not None
    assert detail.internal_code == ""
    assert detail.category_id is None
    assert detail.category == ""
    assert detail.retail_price == Money("25.00")
    assert detail.cost_wac == Money.zero()
    assert detail.on_hand == Quantity.zero()
    assert detail.min_stock == Quantity.zero()
    assert detail.is_active is True
    assert detail.trade_status == "active"
    assert detail.catalog_source == "catalog"
    assert detail.catalog_global_code == "PC-001"
    assert detail.catalog_sequence == 1
    assert len(detail.units) == 1
    unit = detail.units[0]
    assert unit.name_ar == "علبة"
    assert unit.factor_to_base == Quantity("1")
    assert unit.retail_price == Money("25.00")
    assert unit.is_default_sale is True
    assert unit.is_default_purchase is True
    assert unit.barcodes == (catalog_barcode(1),)
    assert unit.catalog_source == "catalog"
    assert len(detail.barcodes) == 1
    barcode = detail.barcodes[0]
    assert barcode.barcode == catalog_barcode(1)
    assert barcode.unit_id == unit.id
    assert barcode.unit_name == "علبة"
    assert barcode.symbology == "EAN-13"
    assert barcode.is_primary is True
    assert barcode.catalog_source == "catalog"
    assert len(detail.ingredients) == 1
    ingredient = detail.ingredients[0]
    assert ingredient.name == "باراسيتامول"
    assert ingredient.strength_text == "500 mg"
    assert ingredient.catalog_source == "catalog"

    with container.db.read() as session:
        state = session.get(CatalogState, 1)
        assert state is not None
        assert state.last_sequence == 1
        assert state.last_package_id == "pkg-001"
        assert state.last_key_id == CATALOG_KEY_ID
        assert state.last_plan_hash == preview.plan_hash
        assert state.updated_at == result.applied_at

        manufacturer = session.scalar(
            select(Manufacturer).where(Manufacturer.catalog_key == "MFR-001")
        )
        assert manufacturer is not None
        assert manufacturer.name == "الشركة المتحدة للأدوية"
        assert manufacturer.country == "مصر"
        assert manufacturer.catalog_source == "catalog"
        assert manufacturer.catalog_sequence == 1
        assert manufacturer.is_active is True

        row = session.scalar(select(CatalogAppliedPackage))
        assert row is not None
        assert row.applied_by == actor.user_id
        assert json.loads(row.summary_json) == asdict(preview.summary)

        audits = list(
            session.scalars(select(AuditLog).where(AuditLog.action == "catalogue.sync.apply")).all()
        )
        assert len(audits) == 1
        entry = audits[0]
        assert entry.entity_type == "catalog_package"
        assert entry.entity_uid == "pkg-001"
        assert entry.user_id == actor.user_id
        assert json.loads(entry.before_json or "{}") == {
            "last_sequence": 0,
            "last_package_id": "",
            "last_key_id": "",
            "last_plan_hash": "",
        }
        assert json.loads(entry.after_json or "{}") == {
            "sequence": 1,
            "package_id": "pkg-001",
            "key_id": CATALOG_KEY_ID,
            "plan_hash": preview.plan_hash,
            "summary": asdict(preview.summary),
            "skipped_global_codes": [],
        }
        assert "pkg-001" in entry.reason
        assert "(تسلسل 1)" in entry.reason
        assert verify_audit_chain(session)[0] is True


def test_sequence_and_duplicate_rules(container: AppContainer, admin: object) -> None:
    actor = cast(Actor, admin)
    service = _sync(container)
    signed1 = signed_catalog_package(catalog_package(sequence=1))
    preview1 = service.preview_package(actor, signed1)
    res1 = _apply(service, actor, signed1, preview1)
    assert res1.sequence == 1
    assert _catalog_state(container) == (1, "pkg-001")

    signed_gap = signed_catalog_package(catalog_package(sequence=3, package_id="pkg-003"))
    with pytest.raises(ConflictError) as exc:
        service.preview_package(actor, signed_gap)
    assert "وصل 3 والمتوقع 2" in str(exc.value)
    assert "يجب تطبيق الحزم بالترتيب دون فجوات" in str(exc.value)
    with pytest.raises(ConflictError) as exc:
        service.apply_package(actor, signed_gap, plan_hash="0" * 64)
    assert "فجوات" in str(exc.value)

    signed_old = signed_catalog_package(catalog_package(sequence=1, package_id="pkg-old"))
    with pytest.raises(ConflictError) as exc:
        service.preview_package(actor, signed_old)
    assert "أقدم من أو يساوي آخر تسلسل مطبق" in str(exc.value)
    assert "(1)" in str(exc.value)

    signed_dup_id = signed_catalog_package(catalog_package(sequence=2, package_id="pkg-001"))
    with pytest.raises(ConflictError) as exc:
        service.preview_package(actor, signed_dup_id)
    assert "الحزمة pkg-001 مطبقة بالفعل" in str(exc.value)

    with container.db.write_transaction() as session:
        state = session.get(CatalogState, 1)
        assert state is not None
        state.last_sequence = 0
        state.last_package_id = ""
    signed_dup_sequence = signed_catalog_package(
        catalog_package(sequence=1, package_id="pkg-new-1")
    )
    with pytest.raises(ConflictError) as exc:
        service.preview_package(actor, signed_dup_sequence)
    assert "يوجد تسلسل مطبق بالفعل بالرقم 1" in str(exc.value)
    with pytest.raises(ConflictError):
        service.apply_package(actor, signed_dup_sequence, plan_hash="0" * 64)
    with container.db.write_transaction() as session:
        state = session.get(CatalogState, 1)
        assert state is not None
        state.last_sequence = 1
        state.last_package_id = "pkg-001"
    assert _catalog_state(container) == (1, "pkg-001")

    signed2 = signed_catalog_package(catalog_package(sequence=2, package_id="pkg-002"))
    before_apply = _table_counts(container)
    preview2 = service.preview_package(actor, signed2)
    assert preview2.conflicts == ()
    assert preview2.plan_hash != preview1.plan_hash
    assert preview2.expected_last_sequence == 1
    assert preview2.summary.manufacturers_unchanged == 1
    assert preview2.summary.manufacturers_create == 0
    assert preview2.summary.manufacturers_update == 0
    assert preview2.summary.products_unchanged == 1
    assert preview2.summary.products_create == 0
    assert preview2.summary.products_update == 0
    assert preview2.summary.units_unchanged == 1
    assert preview2.summary.units_create == 0
    assert preview2.summary.units_update == 0
    assert preview2.summary.ingredients_added == 0
    assert preview2.summary.ingredients_removed == 0
    assert preview2.summary.barcodes_added == 0
    assert preview2.summary.barcodes_removed == 0
    assert preview2.summary.conflicts == 0
    assert preview2.requires_price_change is False
    assert preview2.manufacturers[0].action == "unchanged"
    assert preview2.drugs[0].action == "unchanged"
    assert preview2.drugs[0].units[0].action == "unchanged"
    res2 = _apply(service, actor, signed2, preview2)
    assert res2.created_manufacturer_count == 0
    assert res2.updated_manufacturer_count == 0
    assert res2.created_product_ids == ()
    assert res2.updated_product_ids == ()
    assert _catalog_state(container) == (2, "pkg-002")
    assert [row.sequence for row in service.list_applied(actor)] == [2, 1]
    after_apply = _table_counts(container)
    for table in (
        "manufacturers",
        "products",
        "product_units",
        "barcodes",
        "product_ingredients",
        "product_price_history",
    ):
        assert after_apply[table] == before_apply[table]
    assert after_apply["audit_log"] == before_apply["audit_log"] + 1
    assert after_apply["catalog_applied_packages"] == (before_apply["catalog_applied_packages"] + 1)


def test_stale_preview_plan_hash_and_missing_state(container: AppContainer, admin: object) -> None:
    actor = cast(Actor, admin)
    service = _sync(container)
    signed1 = signed_catalog_package(catalog_package(sequence=1))
    stale = service.preview_package(actor, signed1)
    assert stale.manufacturers[0].action == "create"
    assert stale.manufacturers[0].manufacturer_id is None

    for bad_hash in (
        "",
        "   ",
        "abc",
        "z" * 64,
        "0" * 63,
        "0" * 65,
        "G" * 64,
    ):
        with pytest.raises(ValidationError) as exc:
            service.apply_package(actor, signed1, plan_hash=bad_hash, expected_sequence=0)
        assert "plan_hash" in str(exc.value)
        assert _catalog_state(container) == (0, "")

    mfr_id = _local_manufacturer(container, "الشركة المتحدة للأدوية", country="", is_active=False)
    fresh = service.preview_package(actor, signed1)
    assert fresh.plan_hash != stale.plan_hash
    mfr_plan = fresh.manufacturers[0]
    assert mfr_plan.action == "update"
    assert mfr_plan.manufacturer_id == mfr_id
    assert mfr_plan.old_name == "الشركة المتحدة للأدوية"
    assert mfr_plan.old_country == ""
    assert fresh.summary.manufacturers_update == 1
    assert fresh.summary.manufacturers_create == 0

    with pytest.raises(ConflictError) as exc:
        service.apply_package(actor, signed1, plan_hash=stale.plan_hash, expected_sequence=0)
    assert "تغيرت حالة البيانات أو الخطة منذ المعاينة الأخيرة" in str(exc.value)
    assert "أعد معاينة الحزمة ثم طبقها" in str(exc.value)
    assert _catalog_state(container) == (0, "")

    with pytest.raises(ConflictError) as exc:
        service.apply_package(actor, signed1, plan_hash=fresh.plan_hash, expected_sequence=1)
    assert "تغير تسلسل مزامنة دليل الأدوية منذ فتح المعاينة" in str(exc.value)
    assert _catalog_state(container) == (0, "")

    result = service.apply_package(actor, signed1, plan_hash=fresh.plan_hash, expected_sequence=0)
    assert result.updated_manufacturer_count == 1
    assert result.created_manufacturer_count == 0
    with container.db.read() as session:
        mfr = session.get(Manufacturer, mfr_id)
        assert mfr is not None
        assert mfr.name == "الشركة المتحدة للأدوية"
        assert mfr.country == "مصر"
        assert mfr.catalog_key == "MFR-001"
        assert mfr.catalog_source == "catalog"
        assert mfr.catalog_sequence == 1
        assert mfr.is_active is False


def test_missing_catalog_state_blocks_preview_and_apply(
    container: AppContainer, admin: object
) -> None:
    actor = cast(Actor, admin)
    service = _sync(container)
    with container.db.write_transaction() as session:
        state = session.get(CatalogState, 1)
        assert state is not None
        session.delete(state)
    signed = signed_catalog_package(catalog_package(sequence=1))
    with pytest.raises(ConflictError) as exc:
        service.preview_package(actor, signed)
    assert "غير مهيأة" in str(exc.value)
    with pytest.raises(ConflictError) as exc:
        service.apply_package(actor, signed, plan_hash="0" * 64)
    assert "غير مهيأة" in str(exc.value)
    with container.db.read() as session:
        assert session.get(CatalogState, 1) is None


def test_apply_rolls_back_everything_on_failure(
    container: AppContainer, admin: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    actor = cast(Actor, admin)
    service = _sync(container)
    signed = signed_catalog_package(catalog_package(sequence=1))
    preview = service.preview_package(actor, signed)
    before = _table_counts(container)
    original = service._apply_plan  # type: ignore[attr-defined]

    def failing_apply(session: object, actor_arg: object, plan: object) -> object:
        original(session, actor_arg, plan)  # type: ignore[arg-type]
        raise RuntimeError("boom")

    monkeypatch.setattr(service, "_apply_plan", failing_apply)
    with pytest.raises(RuntimeError, match="boom"):
        service.apply_package(
            actor,
            signed,
            plan_hash=preview.plan_hash,
            expected_sequence=preview.expected_last_sequence,
        )
    assert _table_counts(container) == before
    assert _catalog_state(container) == (0, "")

    monkeypatch.setattr(service, "_apply_plan", original)
    result = _apply(service, actor, signed, preview)
    assert result.sequence == 1
    assert _catalog_state(container) == (1, "pkg-001")


def test_price_changes_require_price_permission_and_log_history(
    container: AppContainer, admin: object
) -> None:
    actor = cast(Actor, admin)
    service = _sync(container)
    sync_only = Actor(
        user_id=actor.user_id,
        username="sync-only",
        full_name="منفذ المزامنة",
        role_code="ADMIN",
        permissions=frozenset({CATALOGUE_SYNC_VIEW, CATALOGUE_SYNC_APPLY}),
    )
    pkg1 = catalog_package(
        sequence=1,
        drugs=(
            catalog_drug(
                "PC-001",
                name_ar="دواء الأسعار",
                units=(
                    catalog_unit(
                        "علبة",
                        factor_to_base="1",
                        retail_price="20.00",
                        is_default_sale=True,
                        barcodes=(catalog_barcode(1),),
                    ),
                    catalog_unit(
                        "شريط",
                        factor_to_base="10",
                        retail_price="150.00",
                        is_default_purchase=True,
                        barcodes=(catalog_barcode(2),),
                    ),
                ),
            ),
        ),
    )
    signed1 = signed_catalog_package(pkg1)
    preview1 = service.preview_package(sync_only, signed1)
    assert preview1.requires_price_change is False
    assert preview1.summary.price_changes == 0
    res1 = _apply(service, sync_only, signed1, preview1)
    assert len(res1.created_product_ids) == 1
    product_id = res1.created_product_ids[0]
    assert container.catalog.price_history(actor, product_id) == []
    assert _table_counts(container)["product_price_history"] == 0

    pkg2 = catalog_package(
        sequence=2,
        package_id="pkg-002",
        drugs=(
            catalog_drug(
                "PC-001",
                name_ar="دواء الأسعار",
                units=(
                    catalog_unit(
                        "علبة",
                        factor_to_base="1",
                        retail_price="25.00",
                        is_default_sale=True,
                        barcodes=(catalog_barcode(1),),
                    ),
                    catalog_unit(
                        "شريط",
                        factor_to_base="12",
                        retail_price="160.00",
                        is_default_purchase=True,
                        barcodes=(catalog_barcode(2),),
                    ),
                ),
            ),
        ),
    )
    signed2 = signed_catalog_package(pkg2)
    preview2 = service.preview_package(sync_only, signed2)
    assert preview2.requires_price_change is True
    assert preview2.conflicts == ()
    assert preview2.summary.price_changes == 2
    assert preview2.summary.products_update == 1
    assert preview2.summary.products_create == 0
    assert preview2.summary.units_update == 2
    assert preview2.summary.units_unchanged == 0
    assert preview2.summary.units_create == 0
    drug_plan = preview2.drugs[0]
    assert drug_plan.action == "update"
    assert drug_plan.product_id == product_id
    units_by_name = {unit.name_ar: unit for unit in drug_plan.units}
    assert units_by_name["علبة"].action == "update"
    assert units_by_name["علبة"].price_changed is True
    assert units_by_name["علبة"].old_price == Money("20.00")
    assert units_by_name["علبة"].retail_price == Money("25.00")
    assert units_by_name["شريط"].action == "update"
    assert units_by_name["شريط"].price_changed is True
    assert units_by_name["شريط"].old_price == Money("150.00")
    assert units_by_name["شريط"].old_factor == Quantity("10")
    assert units_by_name["شريط"].factor_to_base == Quantity("12")
    assert units_by_name["شريط"].retail_price == Money("160.00")

    with pytest.raises(ValidationError) as exc:
        service.apply_package(
            sync_only,
            signed2,
            plan_hash=preview2.plan_hash,
            expected_sequence=preview2.expected_last_sequence,
        )
    assert "أسعار البيع" in str(exc.value)
    assert _catalog_state(container) == (1, "pkg-001")
    assert _table_counts(container)["product_price_history"] == 0
    assert [row.sequence for row in service.list_applied(actor)] == [1]

    res2 = service.apply_package(
        actor,
        signed2,
        plan_hash=preview2.plan_hash,
        expected_sequence=preview2.expected_last_sequence,
    )
    assert res2.package_id == "pkg-002"
    assert res2.updated_product_ids == (product_id,)
    assert res2.created_product_ids == ()
    assert res2.summary.price_changes == 2
    assert res2.created_manufacturer_count == 0
    assert res2.updated_manufacturer_count == 0
    assert _catalog_state(container) == (2, "pkg-002")

    detail = container.catalog.get_product(product_id, actor=actor)
    assert detail.retail_price == Money("25.00")
    detail_units = {unit.name_ar: unit for unit in detail.units}
    assert detail_units["علبة"].factor_to_base == Quantity("1")
    assert detail_units["علبة"].retail_price == Money("25.00")
    assert detail_units["علبة"].is_default_sale is True
    assert detail_units["علبة"].is_default_purchase is False
    assert detail_units["علبة"].catalog_source == "catalog"
    assert detail_units["شريط"].factor_to_base == Quantity("12")
    assert detail_units["شريط"].retail_price == Money("160.00")
    assert detail_units["شريط"].is_default_sale is False
    assert detail_units["شريط"].is_default_purchase is True
    assert detail_units["شريط"].catalog_source == "catalog"

    history = container.catalog.price_history(actor, product_id)
    assert len(history) == 2
    assert {(row.unit_name, row.old_value, row.new_value) for row in history} == {
        ("علبة", "20.00", "25.00"),
        ("شريط", "150.00", "160.00"),
    }
    for row in history:
        assert row.date == res2.applied_at[:10]
        assert row.kind == "بيع"
        assert row.reference == row.unit_name
        assert row.supplier == ""
        assert row.user_name == "مدير النظام"
        assert row.source == "catalog"
        assert row.catalog_sequence == 2

    with container.db.read() as session:
        stored = list(
            session.scalars(select(ProductPriceHistory).order_by(ProductPriceHistory.id)).all()
        )
        assert len(stored) == 2
        for row in stored:
            assert row.product_id == product_id
            assert row.source == "catalog"
            assert row.catalog_sequence == 2
            assert row.changed_by == actor.user_id
            assert "pkg-002" in row.reason
            assert "(تسلسل 2)" in row.reason
        assert {(row.old_price, row.new_price) for row in stored} == {
            (Money("20.00"), Money("25.00")),
            (Money("150.00"), Money("160.00")),
        }


def test_manufacturer_adoption_update_and_conflicts(container: AppContainer, admin: object) -> None:
    actor = cast(Actor, admin)
    service = _sync(container)
    mfr1_id = _local_manufacturer(
        container, "شركة مفتاح مختلف", country="مصر", catalog_key="OTHER-KEY"
    )
    mfr2_id = _local_manufacturer(
        container,
        "شركة قديمة",
        country="مصر",
        catalog_key="MFR-002",
        catalog_source="catalog",
    )
    _local_manufacturer(container, "شركة الهدف الجديدة", country="مصر")

    pkg = catalog_package(
        sequence=1,
        manufacturers=(
            catalog_manufacturer("MFR-001", name="شركة مفتاح مختلف"),
            catalog_manufacturer("MFR-002", name="شركة الهدف الجديدة"),
            catalog_manufacturer("MFR-003", name="شركة جديدة"),
        ),
        drugs=(
            catalog_drug(
                "PC-A",
                name_ar="دواء أول",
                manufacturer_code="MFR-003",
                units=(
                    catalog_unit(
                        "علبة",
                        is_default_sale=True,
                        is_default_purchase=True,
                        barcodes=(catalog_barcode(1),),
                    ),
                ),
            ),
            catalog_drug(
                "PC-B",
                name_ar="دواء ثانٍ",
                manufacturer_code="MFR-003",
                units=(
                    catalog_unit(
                        "علبة",
                        is_default_sale=True,
                        is_default_purchase=True,
                        barcodes=(catalog_barcode(2),),
                    ),
                ),
            ),
        ),
    )
    signed = signed_catalog_package(pkg)
    before = _table_counts(container)
    preview = service.preview_package(actor, signed)
    assert [item.code for item in preview.conflicts] == [
        "manufacturer_name_conflict",
        "manufacturer_name_conflict",
    ]
    first, second = preview.conflicts
    assert "OTHER-KEY" in first.message
    assert "MFR-001" in first.message
    assert "شركة الهدف الجديدة" in second.message
    assert "مستخدم لشركة أخرى" in second.message
    assert second.code == "manufacturer_name_conflict"
    assert preview.summary.conflicts == 2
    assert preview.summary.manufacturers_create == 1
    assert preview.summary.products_create == 2
    assert preview.summary.products_conflict == 0
    assert [item.action for item in preview.manufacturers] == [
        "conflict",
        "conflict",
        "create",
    ]
    assert preview.manufacturers[0].manufacturer_id == mfr1_id
    assert preview.manufacturers[1].manufacturer_id == mfr2_id
    assert preview.manufacturers[2].manufacturer_id is None
    assert [item.action for item in preview.drugs] == ["create", "create"]
    assert all(item.conflict is False for item in preview.drugs)

    with pytest.raises(ValidationError) as exc:
        service.apply_package(
            actor,
            signed,
            plan_hash=preview.plan_hash,
            expected_sequence=preview.expected_last_sequence,
        )
    message = str(exc.value)
    assert message.startswith("لا يمكن تطبيق الحزمة لوجود تعارضات حاجزة:")
    assert "OTHER-KEY" in message
    assert "شركة الهدف الجديدة" in message
    assert _table_counts(container) == before
    assert _catalog_state(container) == (0, "")
    assert service.list_applied(actor) == []


def test_linked_product_updates_catalog_fields_and_preserves_local_data(
    container: AppContainer, admin: object
) -> None:
    actor = cast(Actor, admin)
    service = _sync(container)
    category_id = _add_category(container, "مسكنات")
    product_id = container.catalog.create_product(
        actor,
        ProductInput(
            name_ar="اسم محلي قديم",
            internal_code="LOC-1",
            category_id=category_id,
            base_unit_name="علبة",
            min_stock=Quantity("5"),
            retail_price=Money("22.00"),
            units=(
                UnitInput(
                    name_ar="عبوة محلية",
                    factor_to_base=Quantity("1"),
                    retail_price=Money("22.00"),
                    barcode="123456",
                    is_default_sale=True,
                    is_default_purchase=True,
                ),
            ),
            ingredients=(IngredientInput(name="باراسيتامول", strength="500 mg"),),
        ),
    )
    container.catalog.add_unit(
        actor,
        product_id,
        UnitInput(
            name_ar="عبوة محلية 2",
            factor_to_base=Quantity("2"),
            retail_price=Money("40.00"),
            barcode="123457",
        ),
    )
    stock_in(
        container,
        actor,
        product_id,
        qty="10",
        batch_no="LOC-B1",
        cost="10.00",
    )
    with container.db.write_transaction() as session:
        product = session.get(Product, product_id)
        assert product is not None
        product.catalog_global_code = "PC-001"
        product.is_active = False

    pkg = catalog_package(
        sequence=1,
        drugs=(
            catalog_drug(
                "PC-001",
                name_ar="اسم كتالوجي جديد",
                base_unit_name="علبة",
            ),
        ),
    )
    signed = signed_catalog_package(pkg)
    preview = service.preview_package(actor, signed)
    assert preview.conflicts == ()
    assert preview.requires_price_change is False
    assert preview.summary.manufacturers_create == 1
    assert preview.summary.products_update == 1
    assert preview.summary.products_create == 0
    assert preview.summary.units_create == 1
    assert preview.summary.units_update == 0
    assert preview.summary.units_removed == 0
    assert preview.summary.ingredients_added == 0
    assert preview.summary.ingredients_removed == 0
    assert preview.summary.barcodes_added == 1
    assert preview.summary.conflicts == 0
    drug_plan = preview.drugs[0]
    assert drug_plan.action == "update"
    assert drug_plan.product_id == product_id
    assert drug_plan.old_name_ar == "اسم محلي قديم"
    assert drug_plan.old_trade_status == "active"
    assert drug_plan.removed_units == ()
    assert drug_plan.ingredients_added == ()
    assert drug_plan.ingredients_removed == ()
    assert drug_plan.units[0].name_ar == "علبة"
    assert drug_plan.units[0].action == "create"
    assert drug_plan.units[0].barcodes_added == (catalog_barcode(1),)

    result = _apply(service, actor, signed, preview)
    assert result.created_manufacturer_count == 1
    assert result.updated_manufacturer_count == 0
    assert result.created_product_ids == ()
    assert result.updated_product_ids == (product_id,)

    detail = container.catalog.get_product(product_id, actor=actor)
    assert detail.name_ar == "اسم كتالوجي جديد"
    assert detail.name_en == "Paracetamol"
    assert detail.scientific_name == "Paracetamol"
    assert detail.form == "أقراص"
    assert detail.strength == "500 mg"
    assert detail.route == "فموي"
    assert detail.pack_size == "20 قرصًا"
    assert detail.atc_code == "N02BE01"
    assert detail.registration_no == "REG-001"
    assert detail.storage_conditions == "أقل من 30°م"
    assert detail.is_prescription is False
    assert detail.manufacturer == "الشركة المتحدة للأدوية"
    assert detail.manufacturer_id is not None
    assert detail.retail_price == Money("25.00")
    assert detail.trade_status == "active"
    assert detail.catalog_source == "catalog"
    assert detail.catalog_global_code == "PC-001"
    assert detail.catalog_sequence == 1
    assert detail.is_active is False
    assert detail.internal_code == "LOC-1"
    assert detail.category_id == category_id
    assert detail.category == "مسكنات"
    assert detail.min_stock == Quantity("5")
    assert detail.on_hand == Quantity("10")
    assert detail.cost_wac == Money("10.00")
    assert detail.base_unit_name == "علبة"

    units = {unit.name_ar: unit for unit in detail.units}
    assert set(units) == {"عبوة محلية", "عبوة محلية 2", "علبة"}
    assert units["عبوة محلية"].catalog_source == "local"
    assert units["عبوة محلية"].factor_to_base == Quantity("1")
    assert units["عبوة محلية"].retail_price == Money("22.00")
    assert units["عبوة محلية"].barcodes == ("123456",)
    assert units["عبوة محلية"].is_default_sale is True
    assert units["عبوة محلية 2"].catalog_source == "local"
    assert units["عبوة محلية 2"].factor_to_base == Quantity("2")
    assert units["عبوة محلية 2"].retail_price == Money("40.00")
    assert units["عبوة محلية 2"].barcodes == ("123457",)
    assert units["علبة"].catalog_source == "catalog"
    assert units["علبة"].factor_to_base == Quantity("1")
    assert units["علبة"].retail_price == Money("25.00")
    assert units["علبة"].barcodes == (catalog_barcode(1),)
    assert units["علبة"].is_default_sale is True
    assert units["علبة"].is_default_purchase is True
    barcodes = {row.barcode: row for row in detail.barcodes}
    assert set(barcodes) == {"123456", "123457", catalog_barcode(1)}
    assert barcodes["123456"].catalog_source == "local"
    assert barcodes["123456"].is_primary is True
    assert barcodes["123457"].catalog_source == "local"
    assert barcodes["123457"].is_primary is False
    assert barcodes[catalog_barcode(1)].catalog_source == "catalog"
    assert barcodes[catalog_barcode(1)].is_primary is False
    assert barcodes[catalog_barcode(1)].unit_name == "علبة"
    assert len(detail.ingredients) == 1
    assert detail.ingredients[0].name == "باراسيتامول"
    assert detail.ingredients[0].strength_text == "500 mg"
    assert detail.ingredients[0].catalog_source == "local"


def test_base_unit_change_is_blocked_for_linked_product(
    container: AppContainer, admin: object
) -> None:
    actor = cast(Actor, admin)
    service = _sync(container)
    product_id = _create_local_product(
        container,
        actor,
        name="دواء محلي",
        base_unit_name="عبوة",
        unit_name="عبوة محلية",
        barcode="123456",
    )
    _link_product(container, product_id, "PC-001")
    signed = signed_catalog_package(
        catalog_package(
            sequence=1,
            drugs=(
                catalog_drug(
                    "PC-001",
                    name_ar="اسم كتالوجي",
                    base_unit_name="علبة",
                ),
            ),
        )
    )
    before = _table_counts(container)
    preview = service.preview_package(actor, signed)
    assert len(preview.conflicts) == 1
    conflict = preview.conflicts[0]
    assert conflict.code == "base_unit_changed"
    assert conflict.global_code == "PC-001"
    assert conflict.product_id == product_id
    assert conflict.product_name == "دواء محلي"
    assert "ممنوع نهائيًا" in conflict.message
    assert "الوحدة الأساسية" in conflict.message
    assert "عبوة" in conflict.message
    assert "علبة" in conflict.message
    drug_plan = preview.drugs[0]
    assert drug_plan.action == "conflict"
    assert drug_plan.conflict is True
    assert drug_plan.product_id == product_id
    assert preview.summary.products_conflict == 1
    assert preview.summary.products_update == 0
    assert preview.summary.conflicts == 1

    with pytest.raises(ValidationError) as exc:
        service.apply_package(
            actor,
            signed,
            plan_hash=preview.plan_hash,
            expected_sequence=preview.expected_last_sequence,
        )
    assert "تعارضات حاجزة" in str(exc.value)
    assert "ممنوع نهائيًا" in str(exc.value)
    assert _table_counts(container) == before
    assert _catalog_state(container) == (0, "")
    detail = container.catalog.get_product(product_id, actor=actor)
    assert detail.base_unit_name == "عبوة"
    assert detail.catalog_source == "local"
    assert detail.name_ar == "دواء محلي"
    assert [unit.name_ar for unit in detail.units] == ["عبوة محلية"]
    assert [row.barcode for row in detail.barcodes] == ["123456"]


def test_units_barcodes_lifecycle_and_primary_reassignment(
    container: AppContainer, admin: object
) -> None:
    actor = cast(Actor, admin)
    service = _sync(container)
    pkg1 = catalog_package(
        sequence=1,
        drugs=(
            catalog_drug(
                "PC-U",
                name_ar="دواء الوحدات",
                units=(
                    catalog_unit(
                        "علبة",
                        factor_to_base="1",
                        retail_price="20.00",
                        is_default_sale=True,
                        barcodes=(catalog_barcode(1),),
                    ),
                    catalog_unit(
                        "شريط",
                        factor_to_base="10",
                        retail_price="150.00",
                        is_default_purchase=True,
                        barcodes=(catalog_barcode(2), catalog_barcode(3)),
                    ),
                ),
            ),
        ),
    )
    signed1 = signed_catalog_package(pkg1)
    preview1 = service.preview_package(actor, signed1)
    assert preview1.conflicts == ()
    res1 = _apply(service, actor, signed1, preview1)
    product_id = res1.created_product_ids[0]
    detail = container.catalog.get_product(product_id, actor=actor)
    assert {unit.name_ar for unit in detail.units} == {"علبة", "شريط"}
    assert [row.barcode for row in detail.barcodes if row.is_primary] == [catalog_barcode(1)]
    assert {row.barcode for row in detail.barcodes} == {
        catalog_barcode(1),
        catalog_barcode(2),
        catalog_barcode(3),
    }
    assert {row.unit_name for row in detail.barcodes if row.barcode != catalog_barcode(1)} == {
        "شريط"
    }

    pkg2 = catalog_package(
        sequence=2,
        package_id="pkg-002",
        drugs=(
            catalog_drug(
                "PC-U",
                name_ar="دواء الوحدات",
                units=(
                    catalog_unit(
                        "علبة",
                        factor_to_base="1",
                        retail_price="20.00",
                        is_default_sale=True,
                        barcodes=(catalog_barcode(1), catalog_barcode(2)),
                    ),
                    catalog_unit(
                        "كرتونة",
                        factor_to_base="100",
                        retail_price="1200.00",
                        is_default_purchase=True,
                        barcodes=(catalog_barcode(4),),
                    ),
                ),
            ),
        ),
    )
    signed2 = signed_catalog_package(pkg2)
    preview2 = service.preview_package(actor, signed2)
    assert preview2.conflicts == ()
    assert preview2.requires_price_change is False
    summary = preview2.summary
    assert summary.products_update == 1
    assert summary.units_create == 1
    assert summary.units_unchanged == 1
    assert summary.units_update == 0
    assert summary.units_removed == 1
    assert summary.barcodes_added == 1
    assert summary.barcodes_removed == 1
    assert summary.conflicts == 0
    drug_plan = preview2.drugs[0]
    assert drug_plan.action == "update"
    assert drug_plan.removed_units == ("شريط",)
    units_plan = {unit.name_ar: unit for unit in drug_plan.units}
    assert units_plan["علبة"].action == "unchanged"
    assert units_plan["علبة"].barcodes_added == (catalog_barcode(2),)
    assert units_plan["كرتونة"].action == "create"
    assert units_plan["كرتونة"].barcodes_added == (catalog_barcode(4),)

    res2 = _apply(service, actor, signed2, preview2)
    assert res2.updated_product_ids == (product_id,)
    detail = container.catalog.get_product(product_id, actor=actor)
    units = {unit.name_ar: unit for unit in detail.units}
    assert set(units) == {"علبة", "كرتونة"}
    assert set(units["علبة"].barcodes) == {
        catalog_barcode(1),
        catalog_barcode(2),
    }
    assert units["كرتونة"].barcodes == (catalog_barcode(4),)
    assert units["كرتونة"].catalog_source == "catalog"
    barcodes = {row.barcode: row for row in detail.barcodes}
    assert set(barcodes) == {
        catalog_barcode(1),
        catalog_barcode(2),
        catalog_barcode(4),
    }
    assert barcodes[catalog_barcode(1)].unit_name == "علبة"
    assert barcodes[catalog_barcode(1)].is_primary is True
    assert barcodes[catalog_barcode(2)].unit_name == "علبة"
    assert barcodes[catalog_barcode(2)].is_primary is False
    assert barcodes[catalog_barcode(4)].unit_name == "كرتونة"
    assert barcodes[catalog_barcode(4)].is_primary is False
    assert all(row.catalog_source == "catalog" for row in detail.barcodes)


def test_primary_barcode_reassignment(container: AppContainer, admin: object) -> None:
    actor = cast(Actor, admin)
    service = _sync(container)

    def _pkg(sequence: int, units: tuple[object, ...]) -> bytes:
        return signed_catalog_package(
            catalog_package(
                sequence=sequence,
                package_id=f"pkg-{sequence:03d}",
                drugs=(
                    catalog_drug(
                        "PC-P",
                        name_ar="دواء إعادة التعيين",
                        units=units,  # type: ignore[arg-type]
                    ),
                ),
            )
        )

    signed1 = _pkg(
        1,
        (
            catalog_unit(
                "علبة",
                retail_price="20.00",
                is_default_sale=True,
                barcodes=(catalog_barcode(1), catalog_barcode(2)),
            ),
            catalog_unit(
                "شريط",
                factor_to_base="10",
                retail_price="150.00",
                is_default_purchase=True,
                barcodes=(catalog_barcode(3),),
            ),
        ),
    )
    preview1 = service.preview_package(actor, signed1)
    res1 = _apply(service, actor, signed1, preview1)
    product_id = res1.created_product_ids[0]
    detail = container.catalog.get_product(product_id, actor=actor)
    assert [row.barcode for row in detail.barcodes if row.is_primary] == [catalog_barcode(1)]
    assert {row.barcode for row in detail.barcodes} == {
        catalog_barcode(1),
        catalog_barcode(2),
        catalog_barcode(3),
    }

    signed2 = _pkg(
        2,
        (
            catalog_unit(
                "علبة",
                retail_price="20.00",
                is_default_sale=True,
                barcodes=(catalog_barcode(2),),
            ),
            catalog_unit(
                "شريط",
                factor_to_base="10",
                retail_price="150.00",
                is_default_purchase=True,
                barcodes=(),
            ),
        ),
    )
    preview2 = service.preview_package(actor, signed2)
    assert preview2.conflicts == ()
    assert preview2.summary.barcodes_removed == 2
    assert preview2.summary.units_unchanged == 2
    assert preview2.summary.units_removed == 0
    assert preview2.drugs[0].removed_units == ()
    res2 = _apply(service, actor, signed2, preview2)
    assert res2.updated_product_ids == (product_id,)
    detail = container.catalog.get_product(product_id, actor=actor)
    assert set(unit.name_ar for unit in detail.units) == {"علبة", "شريط"}
    barcodes = {row.barcode: row for row in detail.barcodes}
    assert set(barcodes) == {catalog_barcode(2)}
    assert barcodes[catalog_barcode(2)].unit_name == "علبة"
    assert barcodes[catalog_barcode(2)].is_primary is True
    strip = next(unit for unit in detail.units if unit.name_ar == "شريط")
    assert strip.barcodes == ()

    signed3 = _pkg(
        3,
        (
            catalog_unit(
                "علبة",
                retail_price="20.00",
                is_default_sale=True,
                barcodes=(catalog_barcode(4), catalog_barcode(5)),
            ),
            catalog_unit(
                "شريط",
                factor_to_base="10",
                retail_price="150.00",
                is_default_purchase=True,
                barcodes=(),
            ),
        ),
    )
    preview3 = service.preview_package(actor, signed3)
    assert preview3.conflicts == ()
    assert preview3.summary.barcodes_added == 2
    assert preview3.summary.barcodes_removed == 1
    assert preview3.drugs[0].units[0].barcodes_added == (
        catalog_barcode(4),
        catalog_barcode(5),
    )
    _apply(service, actor, signed3, preview3)
    detail = container.catalog.get_product(product_id, actor=actor)
    assert set(unit.name_ar for unit in detail.units) == {"علبة", "شريط"}
    barcodes = {row.barcode: row for row in detail.barcodes}
    assert set(barcodes) == {catalog_barcode(4), catalog_barcode(5)}
    assert barcodes[catalog_barcode(4)].is_primary is True
    assert barcodes[catalog_barcode(5)].is_primary is False
    assert barcodes[catalog_barcode(4)].unit_name == "علبة"
    assert barcodes[catalog_barcode(5)].unit_name == "علبة"
    assert _catalog_state(container) == (3, "pkg-003")


@pytest.mark.parametrize(
    "scenario",
    [
        "new_product_barcode",
        "linked_local_barcode",
        "unit_source_collision",
        "barcode_local_collision",
    ],
)
def test_barcode_and_unit_source_conflicts(
    container: AppContainer, admin: object, scenario: str
) -> None:
    actor = cast(Actor, admin)
    service = _sync(container)

    if scenario == "new_product_barcode":
        a_id = _create_local_product(
            container,
            actor,
            name="دواء محلي أ",
            base_unit_name="علبة",
            unit_name="علبة",
            barcode=catalog_barcode(1),
        )
        package = catalog_package(sequence=1)
        expected_code = "barcode_conflict"
        expected_product_id = a_id
        expected_name = "دواء محلي أ"
        expected_text = (catalog_barcode(1), "دواء محلي أ")
    elif scenario == "linked_local_barcode":
        a_id = _create_local_product(
            container,
            actor,
            name="دواء محلي أ",
            base_unit_name="علبة",
            unit_name="علبة",
            barcode=catalog_barcode(2),
        )
        b_id = _create_local_product(
            container,
            actor,
            name="دواء محلي ب",
            base_unit_name="علبة",
            unit_name="عبوة محلية",
            barcode="123456",
        )
        _link_product(container, b_id, "PC-002")
        package = catalog_package(
            sequence=1,
            drugs=(
                catalog_drug(
                    "PC-002",
                    name_ar="دواء كتالوجي ب",
                    base_unit_name="علبة",
                    units=(
                        catalog_unit(
                            "علبة",
                            factor_to_base="1",
                            retail_price="25.00",
                            is_default_sale=True,
                            is_default_purchase=True,
                            barcodes=(catalog_barcode(2),),
                        ),
                    ),
                ),
            ),
        )
        expected_code = "barcode_conflict"
        expected_product_id = a_id
        expected_name = "دواء محلي أ"
        expected_text = (catalog_barcode(2), "دواء محلي أ")
    elif scenario == "unit_source_collision":
        product_id = _create_local_product(
            container,
            actor,
            name="دواء محلي",
            base_unit_name="علبة",
            unit_name="علبة",
            barcode="123456",
        )
        _link_product(container, product_id, "PC-001")
        package = catalog_package(
            sequence=1,
            drugs=(
                catalog_drug(
                    "PC-001",
                    name_ar="اسم كتالوجي",
                    base_unit_name="علبة",
                ),
            ),
        )
        expected_code = "unit_source_collision"
        expected_product_id = product_id
        expected_name = "دواء محلي"
        expected_text = ("علبة", "وحدة محلية")
    else:
        product_id = _create_local_product(
            container,
            actor,
            name="دواء محلي",
            base_unit_name="قرص",
            unit_name="قرص",
            barcode="123456",
        )
        container.catalog.add_unit(
            actor,
            product_id,
            UnitInput(
                name_ar="عبوة محلية",
                factor_to_base=Quantity("2"),
                retail_price=Money("40.00"),
                barcode=catalog_barcode(1),
            ),
        )
        _link_product(container, product_id, "PC-001")
        package = catalog_package(
            sequence=1,
            drugs=(
                catalog_drug(
                    "PC-001",
                    name_ar="اسم كتالوجي",
                    base_unit_name="قرص",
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
            ),
        )
        expected_code = "barcode_local_collision"
        expected_product_id = product_id
        expected_name = "دواء محلي"
        expected_text = (catalog_barcode(1), "باركود محلي")

    signed = signed_catalog_package(package)
    before = _table_counts(container)
    preview = service.preview_package(actor, signed)
    assert preview.conflicts, scenario
    conflict = next(item for item in preview.conflicts if item.code == expected_code)
    assert conflict.global_code in {"PC-001", "PC-002"}
    assert conflict.product_id == expected_product_id
    assert conflict.product_name == expected_name
    assert all(text in conflict.message for text in expected_text)
    drug_plan = preview.drugs[0]
    assert drug_plan.action == "conflict"
    assert drug_plan.conflict is True
    assert preview.summary.products_conflict == 1
    assert preview.summary.products_create == 0
    assert preview.summary.products_update == 0
    assert preview.summary.conflicts == len(preview.conflicts)

    with pytest.raises(ValidationError) as exc:
        service.apply_package(
            actor,
            signed,
            plan_hash=preview.plan_hash,
            expected_sequence=preview.expected_last_sequence,
        )
    assert "تعارضات حاجزة" in str(exc.value)
    assert _table_counts(container) == before
    assert _catalog_state(container) == (0, "")
    assert service.list_applied(actor) == []

    if scenario == "unit_source_collision":
        detail = container.catalog.get_product(product_id, actor=actor)
        assert detail.catalog_source == "local"
        assert detail.name_ar == "دواء محلي"
        assert [unit.name_ar for unit in detail.units] == ["علبة"]
        assert detail.units[0].catalog_source == "local"
        assert detail.units[0].retail_price == Money("22.00")
        assert detail.units[0].factor_to_base == Quantity("1")
        assert detail.barcodes[0].barcode == "123456"
        assert detail.barcodes[0].is_primary is True
        assert detail.barcodes[0].catalog_source == "local"
    elif scenario == "barcode_local_collision":
        detail = container.catalog.get_product(product_id, actor=actor)
        assert detail.catalog_source == "local"
        assert {unit.name_ar for unit in detail.units} == {"قرص", "عبوة محلية"}
        units = {unit.name_ar: unit for unit in detail.units}
        assert units["عبوة محلية"].catalog_source == "local"
        assert units["عبوة محلية"].barcodes == (catalog_barcode(1),)
        assert units["قرص"].barcodes == ("123456",)
        barcodes = {row.barcode: row for row in detail.barcodes}
        assert barcodes[catalog_barcode(1)].unit_name == "عبوة محلية"
        assert barcodes[catalog_barcode(1)].catalog_source == "local"
        assert barcodes[catalog_barcode(1)].is_primary is False
    elif scenario == "linked_local_barcode":
        detail_b = container.catalog.get_product(b_id, actor=actor)
        assert detail_b.catalog_source == "local"
        assert detail_b.name_ar == "دواء محلي ب"
        assert [unit.name_ar for unit in detail_b.units] == ["عبوة محلية"]
        assert [row.barcode for row in detail_b.barcodes] == ["123456"]
    else:
        detail_a = container.catalog.get_product(a_id, actor=actor)
        assert detail_a.name_ar == "دواء محلي أ"
        assert detail_a.catalog_source == "local"
        assert [row.barcode for row in detail_a.barcodes] == [catalog_barcode(1)]


@pytest.mark.parametrize(
    "scenario",
    ["local_barcode", "sale_item", "purchase_item", "price_history"],
)
def test_obsolete_unit_referenced_blocks_removal(
    container: AppContainer, admin: object, scenario: str
) -> None:
    from pharmadesk.infrastructure.persistence.session import local_today_iso

    actor = cast(Actor, admin)
    service = _sync(container)
    pkg1 = catalog_package(
        sequence=1,
        drugs=(
            catalog_drug(
                "PC-OBS",
                name_ar="دواء وحدات قديمة",
                units=(
                    catalog_unit(
                        "علبة",
                        factor_to_base="1",
                        retail_price="20.00",
                        is_default_sale=True,
                        barcodes=(catalog_barcode(1),),
                    ),
                    catalog_unit(
                        "شريط",
                        factor_to_base="10",
                        retail_price="150.00",
                        is_default_purchase=True,
                        barcodes=(catalog_barcode(2),),
                    ),
                ),
            ),
        ),
    )
    signed1 = signed_catalog_package(pkg1)
    preview1 = service.preview_package(actor, signed1)
    res1 = _apply(service, actor, signed1, preview1)
    product_id = res1.created_product_ids[0]
    detail = container.catalog.get_product(product_id, actor=actor)
    strip_unit = next(unit for unit in detail.units if unit.name_ar == "شريط")

    if scenario == "local_barcode":
        container.catalog.add_barcode(
            actor,
            product_id=product_id,
            unit_id=strip_unit.id,
            code="123458",
        )
        expected_ref = "باركود"
    elif scenario == "sale_item":
        stock_in(container, actor, product_id, qty="10", batch_no="S-1", cost="10.00")
        open_shift(container, actor)
        cart = container.pos.new_cart()
        scan_outcome = container.pos.scan(actor, cart, catalog_barcode(2), Quantity("1"))
        assert scan_outcome.added is True
        sale_result = container.sales.post_sale(
            actor, cart, payment_type="cash", tendered=Money("500")
        )
        assert sale_result.sale_id > 0
        expected_ref = "بنود بيع"
    elif scenario == "purchase_item":
        supplier_id = add_supplier(container, actor)
        invoice_id = container.purchasing.create_purchase(
            actor,
            supplier_id=supplier_id,
            invoice_date=local_today_iso(container.clock),
            items=[
                PurchaseLineInput(
                    product_id=product_id,
                    unit_id=strip_unit.id,
                    qty_units=Quantity("1"),
                    unit_cost=Money("15.00"),
                    batch_no="OBS-1",
                    expiry_date="2030-12-31",
                )
            ],
            auto_post=True,
        )
        assert invoice_id > 0
        expected_ref = "بنود شراء"
    else:
        pkg2 = catalog_package(
            sequence=2,
            package_id="pkg-002",
            drugs=(
                catalog_drug(
                    "PC-OBS",
                    name_ar="دواء وحدات قديمة",
                    units=(
                        catalog_unit(
                            "علبة",
                            factor_to_base="1",
                            retail_price="20.00",
                            is_default_sale=True,
                            barcodes=(catalog_barcode(1),),
                        ),
                        catalog_unit(
                            "شريط",
                            factor_to_base="10",
                            retail_price="160.00",
                            is_default_purchase=True,
                            barcodes=(catalog_barcode(2),),
                        ),
                    ),
                ),
            ),
        )
        signed2 = signed_catalog_package(pkg2)
        preview2 = service.preview_package(actor, signed2)
        assert preview2.requires_price_change is True
        assert preview2.conflicts == ()
        _apply(service, actor, signed2, preview2)
        assert _catalog_state(container) == (2, "pkg-002")
        expected_ref = "سجل الأسعار"

    next_sequence = 2 if scenario != "price_history" else 3
    expected_state = (1, "pkg-001") if scenario != "price_history" else (2, "pkg-002")
    pkg_next = catalog_package(
        sequence=next_sequence,
        package_id=f"pkg-{next_sequence:03d}",
        drugs=(
            catalog_drug(
                "PC-OBS",
                name_ar="دواء وحدات قديمة",
                units=(
                    catalog_unit(
                        "علبة",
                        factor_to_base="1",
                        retail_price="20.00",
                        is_default_sale=True,
                        barcodes=(catalog_barcode(1),),
                    ),
                ),
            ),
        ),
    )
    signed_next = signed_catalog_package(pkg_next)
    before = _table_counts(container)
    preview_next = service.preview_package(actor, signed_next)
    assert len(preview_next.conflicts) == 1
    conflict = preview_next.conflicts[0]
    assert conflict.code == "obsolete_unit_referenced"
    assert conflict.global_code == "PC-OBS"
    assert conflict.product_id == product_id
    assert "شريط" in conflict.message
    assert expected_ref in conflict.message
    assert conflict.message.startswith("لا يمكن حذف الوحدة القديمة «شريط»")
    drug_plan = preview_next.drugs[0]
    assert drug_plan.action == "conflict"
    assert drug_plan.conflict is True
    assert drug_plan.removed_units == ()
    assert preview_next.summary.units_removed == 0
    assert preview_next.summary.conflicts == 1

    with pytest.raises(ValidationError) as exc:
        service.apply_package(
            actor,
            signed_next,
            plan_hash=preview_next.plan_hash,
            expected_sequence=preview_next.expected_last_sequence,
        )
    assert "تعارضات حاجزة" in str(exc.value)
    assert "شريط" in str(exc.value)
    assert _table_counts(container) == before
    assert _catalog_state(container) == expected_state
    current = container.catalog.get_product(product_id, actor=actor)
    units = {unit.name_ar: unit for unit in current.units}
    assert set(units) == {"علبة", "شريط"}
    assert catalog_barcode(2) in units["شريط"].barcodes
    assert catalog_barcode(2) in {row.barcode for row in current.barcodes}


def test_omitting_unreferenced_catalog_unit_removes_it_safely(
    container: AppContainer, admin: object
) -> None:
    actor = cast(Actor, admin)
    service = _sync(container)
    pkg1 = catalog_package(
        sequence=1,
        drugs=(
            catalog_drug(
                "PC-OBS",
                name_ar="دواء وحدات",
                units=(
                    catalog_unit(
                        "علبة",
                        factor_to_base="1",
                        retail_price="20.00",
                        is_default_sale=True,
                        barcodes=(catalog_barcode(1),),
                    ),
                    catalog_unit(
                        "شريط",
                        factor_to_base="10",
                        retail_price="150.00",
                        is_default_purchase=True,
                        barcodes=(catalog_barcode(2),),
                    ),
                ),
            ),
        ),
    )
    signed1 = signed_catalog_package(pkg1)
    preview1 = service.preview_package(actor, signed1)
    product_id = _apply(service, actor, signed1, preview1).created_product_ids[0]

    pkg2 = catalog_package(
        sequence=2,
        package_id="pkg-002",
        drugs=(
            catalog_drug(
                "PC-OBS",
                name_ar="دواء وحدات",
                units=(
                    catalog_unit(
                        "علبة",
                        factor_to_base="1",
                        retail_price="20.00",
                        is_default_sale=True,
                        barcodes=(catalog_barcode(1),),
                    ),
                ),
            ),
        ),
    )
    signed2 = signed_catalog_package(pkg2)
    preview2 = service.preview_package(actor, signed2)
    assert preview2.conflicts == ()
    assert preview2.summary.units_removed == 1
    assert preview2.summary.barcodes_removed == 1
    assert preview2.summary.units_update == 1
    assert preview2.summary.units_unchanged == 0
    assert preview2.summary.price_changes == 0
    assert preview2.summary.products_update == 1
    drug_plan = preview2.drugs[0]
    assert drug_plan.removed_units == ("شريط",)
    units_plan = {unit.name_ar: unit for unit in drug_plan.units}
    assert units_plan["علبة"].action == "update"
    res2 = _apply(service, actor, signed2, preview2)
    assert res2.updated_product_ids == (product_id,)
    detail = container.catalog.get_product(product_id, actor=actor)
    assert [unit.name_ar for unit in detail.units] == ["علبة"]
    assert [row.barcode for row in detail.barcodes] == [catalog_barcode(1)]
    assert detail.barcodes[0].is_primary is True
    assert _catalog_state(container) == (2, "pkg-002")


def test_ingredients_lifecycle(container: AppContainer, admin: object) -> None:
    actor = cast(Actor, admin)
    service = _sync(container)
    pkg1 = catalog_package(
        sequence=1,
        drugs=(
            catalog_drug(
                "PC-ING",
                name_ar="دواء المواد",
                ingredients=(
                    catalog_ingredient("باراسيتامول", "500 mg"),
                    catalog_ingredient("كافيين", "65 mg"),
                ),
            ),
        ),
    )
    signed1 = signed_catalog_package(pkg1)
    preview1 = service.preview_package(actor, signed1)
    assert preview1.conflicts == ()
    assert preview1.drugs[0].ingredients_added == (
        "باراسيتامول 500 mg",
        "كافيين 65 mg",
    )
    assert preview1.summary.ingredients_added == 2
    res1 = _apply(service, actor, signed1, preview1)
    product_id = res1.created_product_ids[0]
    detail = container.catalog.get_product(product_id, actor=actor)
    assert [(item.name, item.strength_text) for item in detail.ingredients] == [
        ("باراسيتامول", "500 mg"),
        ("كافيين", "65 mg"),
    ]
    assert all(item.catalog_source == "catalog" for item in detail.ingredients)

    pkg2 = catalog_package(
        sequence=2,
        package_id="pkg-002",
        drugs=(
            catalog_drug(
                "PC-ING",
                name_ar="دواء المواد",
                ingredients=(
                    catalog_ingredient("كافيين", "100 mg"),
                    catalog_ingredient("باراسيتامول", "500 mg"),
                    catalog_ingredient("إيبوبروفين", "200 mg"),
                ),
            ),
        ),
    )
    signed2 = signed_catalog_package(pkg2)
    preview2 = service.preview_package(actor, signed2)
    assert preview2.conflicts == ()
    plan2 = preview2.drugs[0]
    assert plan2.action == "update"
    assert plan2.ingredients_added == (
        "كافيين 100 mg",
        "إيبوبروفين 200 mg",
    )
    assert plan2.ingredients_removed == ("كافيين 65 mg",)
    assert preview2.summary.ingredients_added == 2
    assert preview2.summary.ingredients_removed == 1
    res2 = _apply(service, actor, signed2, preview2)
    assert res2.updated_product_ids == (product_id,)
    detail = container.catalog.get_product(product_id, actor=actor)
    assert [(item.name, item.strength_text) for item in detail.ingredients] == [
        ("كافيين", "100 mg"),
        ("باراسيتامول", "500 mg"),
        ("إيبوبروفين", "200 mg"),
    ]
    assert all(item.catalog_source == "catalog" for item in detail.ingredients)

    pkg3 = catalog_package(
        sequence=3,
        package_id="pkg-003",
        drugs=(
            catalog_drug(
                "PC-ING",
                name_ar="دواء المواد",
                ingredients=(catalog_ingredient("باراسيتامول", "500 mg"),),
            ),
        ),
    )
    signed3 = signed_catalog_package(pkg3)
    preview3 = service.preview_package(actor, signed3)
    assert preview3.conflicts == ()
    plan3 = preview3.drugs[0]
    assert plan3.ingredients_added == ()
    assert plan3.ingredients_removed == (
        "كافيين 100 mg",
        "إيبوبروفين 200 mg",
    )
    assert preview3.summary.ingredients_added == 0
    assert preview3.summary.ingredients_removed == 2
    _apply(service, actor, signed3, preview3)
    detail = container.catalog.get_product(product_id, actor=actor)
    assert [(item.name, item.strength_text) for item in detail.ingredients] == [
        ("باراسيتامول", "500 mg")
    ]
    assert _catalog_state(container) == (3, "pkg-003")


def test_local_ingredients_satisfied_and_preserved(container: AppContainer, admin: object) -> None:
    actor = cast(Actor, admin)
    service = _sync(container)
    product_id = container.catalog.create_product(
        actor,
        ProductInput(
            name_ar="دواء محلي",
            base_unit_name="علبة",
            retail_price=Money("22.00"),
            units=(
                UnitInput(
                    name_ar="عبوة محلية",
                    factor_to_base=Quantity("1"),
                    retail_price=Money("22.00"),
                    barcode="123456",
                    is_default_sale=True,
                    is_default_purchase=True,
                ),
            ),
            ingredients=(
                IngredientInput(name="باراسيتامول", strength="500 mg"),
                IngredientInput(name="كافيين", strength="65 mg"),
            ),
        ),
    )
    _link_product(container, product_id, "PC-ING")
    signed = signed_catalog_package(
        catalog_package(
            sequence=1,
            drugs=(
                catalog_drug(
                    "PC-ING",
                    name_ar="دواء المواد",
                    base_unit_name="علبة",
                    ingredients=(
                        catalog_ingredient("باراسيتامول", "500 mg"),
                        catalog_ingredient("إيبوبروفين", "200 mg"),
                    ),
                ),
            ),
        )
    )
    preview = service.preview_package(actor, signed)
    assert preview.conflicts == ()
    drug_plan = preview.drugs[0]
    assert drug_plan.action == "update"
    assert drug_plan.ingredients_added == ("إيبوبروفين 200 mg",)
    assert drug_plan.ingredients_removed == ()
    assert preview.summary.ingredients_added == 1
    assert preview.summary.ingredients_removed == 0
    result = _apply(service, actor, signed, preview)
    assert result.updated_product_ids == (product_id,)
    detail = container.catalog.get_product(product_id, actor=actor)
    ingredients = {(item.name, item.strength_text): item for item in detail.ingredients}
    assert set(ingredients) == {
        ("باراسيتامول", "500 mg"),
        ("كافيين", "65 mg"),
        ("إيبوبروفين", "200 mg"),
    }
    assert ingredients[("باراسيتامول", "500 mg")].catalog_source == "local"
    assert ingredients[("كافيين", "65 mg")].catalog_source == "local"
    assert ingredients[("إيبوبروفين", "200 mg")].catalog_source == "catalog"


def test_skipped_global_codes_leave_local_products_untouched(
    container: AppContainer, admin: object
) -> None:
    actor = cast(Actor, admin)
    service = _sync(container)
    local_id = _create_local_product(
        container,
        actor,
        name="أموكسيسيلين محلي",
        base_unit_name="علبة",
        unit_name="عبوة محلية",
        barcode="123456",
        price="30.00",
    )
    _link_product(container, local_id, "PC-002")
    pkg = catalog_package(
        sequence=1,
        skipped_global_codes=("PC-002",),
        drugs=(
            catalog_drug(
                "PC-001",
                name_ar="دواء مكتمل",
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
                name_ar="أموكسيسيلين كتالوجي",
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
    signed = signed_catalog_package(pkg)
    before = _table_counts(container)
    preview = service.preview_package(actor, signed)
    assert preview.skipped_global_codes == ("PC-002",)
    assert preview.conflicts == ()
    assert preview.requires_price_change is False
    assert preview.summary.products_create == 1
    assert preview.summary.products_skipped == 1
    assert preview.summary.products_update == 0
    assert preview.summary.products_conflict == 0
    assert preview.summary.units_create == 1
    assert preview.summary.barcodes_added == 1
    assert preview.summary.conflicts == 0
    plans = {item.global_code: item for item in preview.drugs}
    assert plans["PC-001"].action == "create"
    assert plans["PC-001"].skipped is False
    assert plans["PC-002"].action == "skip"
    assert plans["PC-002"].skipped is True
    assert plans["PC-002"].conflict is False
    assert plans["PC-002"].product_id == local_id
    assert plans["PC-002"].units == ()

    result = _apply(service, actor, signed, preview)
    assert result.package_id == "pkg-001"
    assert result.sequence == 1
    assert result.skipped_global_codes == ("PC-002",)
    assert len(result.created_product_ids) == 1
    assert result.created_product_ids[0] != local_id
    assert result.updated_product_ids == ()
    created_id = result.created_product_ids[0]
    created = container.catalog.get_product(created_id, actor=actor)
    assert created.name_ar == "دواء مكتمل"
    assert created.catalog_global_code == "PC-001"
    assert created.catalog_source == "catalog"
    assert [unit.name_ar for unit in created.units] == ["علبة"]
    assert [row.barcode for row in created.barcodes] == [catalog_barcode(1)]

    local = container.catalog.get_product(local_id, actor=actor)
    assert local.name_ar == "أموكسيسيلين محلي"
    assert local.catalog_source == "local"
    assert local.catalog_global_code == "PC-002"
    assert local.catalog_sequence is None
    assert local.retail_price == Money("30.00")
    assert [unit.name_ar for unit in local.units] == ["عبوة محلية"]
    assert local.units[0].catalog_source == "local"
    assert local.units[0].retail_price == Money("30.00")
    assert local.units[0].barcodes == ("123456",)
    assert [row.barcode for row in local.barcodes] == ["123456"]
    assert local.barcodes[0].is_primary is True
    assert local.barcodes[0].catalog_source == "local"
    assert local.ingredients == ()
    after = _table_counts(container)
    assert after["products"] == before["products"] + 1
    assert after["manufacturers"] == before["manufacturers"] + 1
    assert after["product_units"] == before["product_units"] + 1
    assert after["barcodes"] == before["barcodes"] + 1
    assert after["product_price_history"] == 0
    assert _catalog_state(container) == (1, "pkg-001")

    rows = service.list_applied(actor)
    assert len(rows) == 1
    assert rows[0].drug_count == 2
    assert rows[0].skipped_count == 1
    assert rows[0].created_product_count == 1
    assert json.loads(rows[0].summary_json) == asdict(preview.summary)
    with container.db.read() as session:
        audit = session.scalar(select(AuditLog).where(AuditLog.action == "catalogue.sync.apply"))
        assert audit is not None
        after_json = json.loads(audit.after_json or "{}")
        assert after_json["skipped_global_codes"] == ["PC-002"]
        assert after_json["summary"] == asdict(preview.summary)
        assert after_json["summary"]["products_skipped"] == 1


def test_trade_status_guards_block_sales_and_purchases_but_allow_returns(
    container: AppContainer, admin: object
) -> None:
    from pharmadesk.infrastructure.persistence.session import local_today_iso

    actor = cast(Actor, admin)
    service = _sync(container)
    pkg1 = catalog_package(
        sequence=1,
        drugs=(
            catalog_drug(
                "PC-TR",
                name_ar="دواء المتابعة",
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
        ),
    )
    signed1 = signed_catalog_package(pkg1)
    preview1 = service.preview_package(actor, signed1)
    res1 = _apply(service, actor, signed1, preview1)
    product_id = res1.created_product_ids[0]
    detail = container.catalog.get_product(product_id, actor=actor)
    unit_id = detail.units[0].id

    supplier_id = add_supplier(container, actor, name="شركة الشراء")
    stock_invoice_id = stock_in(
        container,
        actor,
        product_id,
        qty="20",
        batch_no="TR-B1",
        cost="10.00",
        supplier_id=supplier_id,
    )
    open_shift(container, actor)
    cart = container.pos.new_cart()
    scan_outcome = container.pos.scan(actor, cart, catalog_barcode(1), Quantity("2"))
    assert scan_outcome.added is True
    sale_active = container.sales.post_sale(actor, cart, payment_type="cash", tendered=Money("500"))
    assert sale_active.sale_id > 0
    detail = container.catalog.get_product(product_id, actor=actor)
    assert detail.on_hand == Quantity("18")
    active_match = container.catalog.find_by_barcode(catalog_barcode(1), actor=actor)
    cart_active = container.pos.new_cart()
    assert container.pos.scan(actor, cart_active, catalog_barcode(1), Quantity("1")).added is True
    draft_invoice_id = container.purchasing.create_purchase(
        actor,
        supplier_id=supplier_id,
        invoice_date=local_today_iso(container.clock),
        items=[
            PurchaseLineInput(
                product_id=product_id,
                unit_id=unit_id,
                qty_units=Quantity("10"),
                unit_cost=Money("10.00"),
                batch_no="DRAFT-1",
                expiry_date="2030-12-31",
            )
        ],
        auto_post=False,
    )
    assert draft_invoice_id > 0

    def _status_package(sequence: int, status: str) -> bytes:
        return signed_catalog_package(
            catalog_package(
                sequence=sequence,
                package_id=f"pkg-{sequence:03d}",
                drugs=(
                    catalog_drug(
                        "PC-TR",
                        name_ar="دواء المتابعة",
                        trade_status=status,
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
                ),
            )
        )

    signed2 = _status_package(2, "suspended")
    preview2 = service.preview_package(actor, signed2)
    assert preview2.conflicts == ()
    assert preview2.requires_price_change is False
    assert preview2.summary.price_changes == 0
    assert preview2.summary.products_update == 1
    drug_plan2 = preview2.drugs[0]
    assert drug_plan2.action == "update"
    assert drug_plan2.trade_status == "suspended"
    assert drug_plan2.old_trade_status == "active"
    _apply(service, actor, signed2, preview2)
    detail = container.catalog.get_product(product_id, actor=actor)
    assert detail.trade_status == "suspended"
    assert detail.is_active is True
    assert detail.on_hand == Quantity("18")
    assert _catalog_state(container) == (2, "pkg-002")

    batches = container.inventory.list_batches(actor=actor, product_id=product_id)
    assert batches
    with pytest.raises(NotFoundError):
        container.pos.scan(actor, container.pos.new_cart(), catalog_barcode(1), Quantity("1"))
    with pytest.raises(ValidationError) as exc:
        container.pos.add_match(actor, container.pos.new_cart(), active_match, Quantity("1"))
    assert "لا يمكن بيع الصنف" in str(exc.value)
    assert "دواء المتابعة" in str(exc.value)
    assert "موقوف مؤقتًا" in str(exc.value)
    with pytest.raises(ValidationError) as exc:
        container.pos.add_product(
            actor, container.pos.new_cart(), product_id=product_id, quantity=Quantity("1")
        )
    assert "لا يمكن بيع الصنف" in str(exc.value)
    assert "موقوف مؤقتًا" in str(exc.value)
    with pytest.raises(ValidationError) as exc:
        container.sales.post_sale(actor, cart_active, payment_type="cash", tendered=Money("500"))
    assert "لا يمكن بيع الصنف" in str(exc.value)
    assert "موقوف مؤقتًا" in str(exc.value)

    all_rows = container.catalog.search_products(actor=actor)
    assert product_id in [row.id for row in all_rows]
    suspended_row = next(row for row in all_rows if row.id == product_id)
    assert suspended_row.trade_status == "suspended"
    assert suspended_row.catalog_source == "catalog"
    with_text = container.catalog.search_products(actor=actor, text="دواء المتابعة")
    assert product_id in [row.id for row in with_text]
    suspended_rows = container.catalog.search_products(actor=actor, trade_status="suspended")
    assert product_id in [row.id for row in suspended_rows]
    active_rows = container.catalog.search_products(actor=actor, trade_status="active")
    assert product_id not in [row.id for row in active_rows]
    assert container.catalog.quick_search(actor=actor, text="دواء المتابعة") == []
    with pytest.raises(NotFoundError):
        container.catalog.find_by_barcode(catalog_barcode(1), actor=actor)

    invoices_before = container.purchasing.list_invoices(actor=actor)
    with pytest.raises(ValidationError) as exc:
        container.purchasing.create_purchase(
            actor,
            supplier_id=supplier_id,
            invoice_date=local_today_iso(container.clock),
            items=[
                PurchaseLineInput(
                    product_id=product_id,
                    unit_id=unit_id,
                    qty_units=Quantity("5"),
                    unit_cost=Money("10.00"),
                    batch_no="SUSP-1",
                    expiry_date="2030-12-31",
                )
            ],
            auto_post=True,
        )
    assert "لا يمكن شراء الصنف" in str(exc.value)
    assert "دواء المتابعة" in str(exc.value)
    assert "موقوف مؤقتًا" in str(exc.value)
    assert len(container.purchasing.list_invoices(actor=actor)) == len(invoices_before)
    with pytest.raises(ValidationError) as exc:
        container.purchasing.post_invoice(actor, draft_invoice_id)
    assert "لا يمكن شراء الصنف" in str(exc.value)
    assert "موقوف مؤقتًا" in str(exc.value)
    drafts = container.purchasing.list_invoices(actor=actor, status="draft")
    assert draft_invoice_id in [row.id for row in drafts]

    sale_detail = container.sales.get_sale(sale_active.sale_id, actor=actor)
    sale_line_id = sale_detail.lines[0].id
    return_sale_id = container.sales.return_sale(
        actor,
        sale_id=sale_active.sale_id,
        lines=[
            ReturnLineInput(
                sale_item_id=sale_line_id,
                qty_units=Quantity("1"),
                disposition="restock",
                inspection_reference="INSP-TR-1",
            )
        ],
        refund_mode="cash",
        reason="مرتجع صنف موقوف",
    )
    assert return_sale_id > 0
    detail = container.catalog.get_product(product_id, actor=actor)
    assert detail.on_hand == Quantity("19")
    purchase_detail = container.purchasing.get_invoice(stock_invoice_id, actor=actor)
    purchase_line_id = purchase_detail.lines[0].id
    return_purchase_id = container.purchasing.create_return(
        actor,
        invoice_id=stock_invoice_id,
        lines=[(purchase_line_id, Quantity("1"))],
        reason="مرتجع شراء صنف موقوف",
    )
    assert return_purchase_id > 0
    detail = container.catalog.get_product(product_id, actor=actor)
    assert detail.on_hand == Quantity("18")

    signed3 = _status_package(3, "withdrawn")
    preview3 = service.preview_package(actor, signed3)
    assert preview3.conflicts == ()
    assert preview3.requires_price_change is False
    drug_plan3 = preview3.drugs[0]
    assert drug_plan3.trade_status == "withdrawn"
    assert drug_plan3.old_trade_status == "suspended"
    _apply(service, actor, signed3, preview3)
    detail = container.catalog.get_product(product_id, actor=actor)
    assert detail.trade_status == "withdrawn"
    assert detail.is_active is True
    assert detail.on_hand == Quantity("18")
    assert _catalog_state(container) == (3, "pkg-003")
    assert container.inventory.list_batches(actor=actor, product_id=product_id)

    with pytest.raises(NotFoundError):
        container.pos.scan(actor, container.pos.new_cart(), catalog_barcode(1), Quantity("1"))
    with pytest.raises(ValidationError) as exc:
        container.pos.add_match(actor, container.pos.new_cart(), active_match, Quantity("1"))
    assert "لا يمكن بيع الصنف" in str(exc.value)
    assert "مسحوب من التداول" in str(exc.value)
    with pytest.raises(ValidationError) as exc:
        container.pos.add_product(
            actor, container.pos.new_cart(), product_id=product_id, quantity=Quantity("1")
        )
    assert "لا يمكن بيع الصنف" in str(exc.value)
    assert "مسحوب من التداول" in str(exc.value)
    with pytest.raises(ValidationError) as exc:
        container.sales.post_sale(actor, cart_active, payment_type="cash", tendered=Money("500"))
    assert "لا يمكن بيع الصنف" in str(exc.value)
    assert "مسحوب من التداول" in str(exc.value)
    with pytest.raises(ValidationError) as exc:
        container.purchasing.create_purchase(
            actor,
            supplier_id=supplier_id,
            invoice_date=local_today_iso(container.clock),
            items=[
                PurchaseLineInput(
                    product_id=product_id,
                    unit_id=unit_id,
                    qty_units=Quantity("5"),
                    unit_cost=Money("10.00"),
                    batch_no="WD-1",
                    expiry_date="2030-12-31",
                )
            ],
            auto_post=True,
        )
    assert "لا يمكن شراء الصنف" in str(exc.value)
    assert "مسحوب من التداول" in str(exc.value)

    second_return_sale_id = container.sales.return_sale(
        actor,
        sale_id=sale_active.sale_id,
        lines=[
            ReturnLineInput(
                sale_item_id=sale_line_id,
                qty_units=Quantity("1"),
                disposition="restock",
                inspection_reference="INSP-TR-2",
            )
        ],
        refund_mode="cash",
        reason="مرتجع ثانٍ صنف مسحوب",
    )
    assert second_return_sale_id > 0
    detail = container.catalog.get_product(product_id, actor=actor)
    assert detail.on_hand == Quantity("19")
    second_return_purchase_id = container.purchasing.create_return(
        actor,
        invoice_id=stock_invoice_id,
        lines=[(purchase_line_id, Quantity("1"))],
        reason="مرتجع شراء ثانٍ صنف مسحوب",
    )
    assert second_return_purchase_id > 0
    detail = container.catalog.get_product(product_id, actor=actor)
    assert detail.on_hand == Quantity("18")

    local_id = _create_local_product(
        container,
        actor,
        name="منتج محلي للتصفية",
        base_unit_name="علبة",
        unit_name="علبة محلية",
        barcode="999123",
    )

    def _ids(**kwargs: str) -> set[int]:
        return {row.id for row in container.catalog.search_products(actor=actor, **kwargs)}

    assert _ids(catalog_source="local") == {local_id}
    assert _ids(catalog_source="catalog") == {product_id}
    assert _ids(catalog_source="all") == {local_id, product_id}
    assert _ids(catalog_source="") == {local_id, product_id}
    assert _ids(trade_status="active") == {local_id}
    assert _ids(trade_status="suspended") == set()
    assert _ids(trade_status="withdrawn") == {product_id}
    assert _ids(trade_status="all") == {local_id, product_id}
    assert _ids(trade_status="", catalog_source="catalog") == {product_id}
    assert _ids(trade_status="", catalog_source="local") == {local_id}
    with pytest.raises(ValidationError) as exc:
        container.catalog.search_products(actor=actor, catalog_source="bogus")
    assert str(exc.value) == "مرشح مصدر الكتالوج غير صالح"
    with pytest.raises(ValidationError) as exc:
        container.catalog.search_products(actor=actor, trade_status="bogus")
    assert str(exc.value) == "مرشح حالة التداول غير صالح"


def test_online_client_fetches_signed_packages_and_service_applies_in_order(
    container: AppContainer, admin: object
) -> None:
    actor = cast(Actor, admin)
    pkg1 = catalog_package(
        sequence=1,
        drugs=(
            catalog_drug(
                "PC-001",
                name_ar="دواء أول",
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
        ),
    )
    pkg2 = catalog_package(
        sequence=2,
        package_id="pkg-002",
        drugs=(
            catalog_drug(
                "PC-002",
                name_ar="دواء ثانٍ",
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
        ),
    )
    signed1 = signed_catalog_package(pkg1)
    signed2 = signed_catalog_package(pkg2)
    sha1 = hashlib.sha256(signed1).hexdigest()
    sha2 = hashlib.sha256(signed2).hexdigest()
    base = "https://catalog.example.test"
    manifest_payload = {
        "format": "pharmadesk.catalog.manifest/1",
        "latest_sequence": 2,
        "packages": [
            {
                "package_id": "pkg-001",
                "sequence": 1,
                "key_id": CATALOG_KEY_ID,
                "sha256": sha1,
                "size_bytes": len(signed1),
                "url": "/v1/catalog/packages/pkg-001.pdcat",
            },
            {
                "package_id": "pkg-002",
                "sequence": 2,
                "key_id": CATALOG_KEY_ID,
                "sha256": sha2,
                "size_bytes": len(signed2),
                "url": "/v1/catalog/packages/pkg-002.pdcat",
            },
        ],
    }
    calls: list[tuple[str, float]] = []

    def transport(url: str, timeout: float) -> tuple[int, bytes]:
        calls.append((url, timeout))
        if url.startswith(f"{base}/v1/catalog/manifest?since="):
            return 200, json.dumps(manifest_payload, ensure_ascii=False).encode("utf-8")
        if url == f"{base}/v1/catalog/packages/pkg-001.pdcat":
            return 200, signed1
        if url == f"{base}/v1/catalog/packages/pkg-002.pdcat":
            return 200, signed2
        return 404, b""

    client = HttpCatalogClient(
        base_url="https://catalog.example.test/", timeout=5.0, transport=transport
    )
    assert client.enabled is True
    assert client.base_url == base
    assert client.timeout == 5.0

    manifest = client.manifest(since_sequence=0)
    assert manifest.latest_sequence == 2
    assert [ref.sequence for ref in manifest.packages] == [1, 2]
    assert [ref.package_id for ref in manifest.packages] == ["pkg-001", "pkg-002"]
    assert manifest.packages[0].key_id == CATALOG_KEY_ID
    assert manifest.packages[0].sha256 == sha1
    assert manifest.packages[0].size_bytes == len(signed1)
    assert manifest.packages[0].url == "/v1/catalog/packages/pkg-001.pdcat"
    assert manifest.packages[1].sha256 == sha2
    assert calls[-1] == (f"{base}/v1/catalog/manifest?since=0", 5.0)

    assert client.manifest(since_sequence=2).packages == ()
    assert client.manifest(since_sequence=2).latest_sequence == 2
    only_second = client.manifest(since_sequence=1)
    assert [ref.sequence for ref in only_second.packages] == [2]

    calls.clear()
    downloaded = client.fetch_packages(since_sequence=0)
    assert [item.ref.sequence for item in downloaded] == [1, 2]
    assert downloaded[0].data == signed1
    assert downloaded[1].data == signed2
    assert downloaded[0].sha256 == sha1
    assert downloaded[1].sha256 == sha2
    assert [url for url, _ in calls] == [
        f"{base}/v1/catalog/manifest?since=0",
        f"{base}/v1/catalog/packages/pkg-001.pdcat",
        f"{base}/v1/catalog/packages/pkg-002.pdcat",
    ]

    calls.clear()
    only_two = client.fetch_packages(since_sequence=1)
    assert [item.ref.package_id for item in only_two] == ["pkg-002"]
    assert only_two[0].data == signed2
    assert [url for url, _ in calls] == [
        f"{base}/v1/catalog/manifest?since=1",
        f"{base}/v1/catalog/packages/pkg-002.pdcat",
    ]

    service = _sync(container, online=client)
    assert service.online is client
    status = service.status(actor)
    assert status.online_enabled is True
    assert status.online_base_url == base
    assert status.keyring_key_ids == (CATALOG_KEY_ID,)
    assert status.last_sequence == 0

    applied_results = []
    for item in downloaded:
        preview = service.preview_package(actor, item.data)
        assert preview.sequence == item.ref.sequence
        assert preview.package_id == item.ref.package_id
        assert preview.key_id == item.ref.key_id
        assert preview.conflicts == ()
        applied_results.append(
            service.apply_package(
                actor,
                item.data,
                plan_hash=preview.plan_hash,
                expected_sequence=preview.expected_last_sequence,
            )
        )
    assert [res.sequence for res in applied_results] == [1, 2]
    assert _catalog_state(container) == (2, "pkg-002")
    assert [row.sequence for row in service.list_applied(actor)] == [2, 1]
    products = container.catalog.search_products(actor=actor)
    assert sorted(row.name_ar for row in products) == ["دواء أول", "دواء ثانٍ"]
    status = service.status(actor)
    assert status.applied_package_count == 2
    assert status.next_sequence == 3

    disabled = HttpCatalogClient()
    assert disabled.enabled is False
    assert disabled.base_url == ""
    with pytest.raises(CatalogOnlineDisabledError):
        disabled.manifest()
    with pytest.raises(CatalogOnlineDisabledError):
        disabled.fetch_packages()
    with pytest.raises(CatalogOnlineDisabledError):
        disabled.download_package(downloaded[0].ref)
    assert isinstance(CatalogOnlineDisabledError("x"), CatalogOnlineError)
    service_disabled = CatalogSyncService(
        container.db, container.clock, keyring=catalog_keyring(), online=disabled
    )
    status_disabled = service_disabled.status(actor)
    assert status_disabled.online_enabled is True
    assert status_disabled.online_base_url == DEFAULT_CATALOG_URL.rstrip("/")
    with pytest.raises(CatalogOnlineError):
        HttpCatalogClient(base_url="http://insecure.example.test")


def test_container_reads_catalog_keyring_and_online_url_from_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CATALOG_PUBLIC_KEYS", raising=False)
    monkeypatch.delenv("CATALOG_SYNC_URL", raising=False)
    empty_paths = WorkspacePaths.development(tmp_path / "env_empty")
    empty_paths.ensure_directories()
    app = AppContainer.create(empty_paths)
    try:
        admin = app.create_initial_admin(
            full_name="مدير النظام", username="admin", password="StrongPass1"
        )
        assert app.catalog_keyring.key_ids == ("catalog-2026",)
        assert app.catalog_online.enabled is False
        assert app.catalog_online.base_url == ""
        assert app.catalog_sync.keyring is app.catalog_keyring
        assert app.catalog_sync.online is app.catalog_online
        status = app.catalog_sync.status(admin)
        assert status.keyring_key_ids == ("catalog-2026",)
        assert status.online_enabled is True
        assert status.online_base_url == DEFAULT_CATALOG_URL.rstrip("/")
    finally:
        app.close()

    monkeypatch.setenv("CATALOG_PUBLIC_KEYS", f"{CATALOG_KEY_ID}={CATALOG_PUBLIC_KEY.hex()}")
    monkeypatch.setenv("CATALOG_SYNC_URL", "https://sync.example.test/")
    configured_paths = WorkspacePaths.development(tmp_path / "env_configured")
    configured_paths.ensure_directories()
    configured = AppContainer.create(configured_paths)
    try:
        admin = configured.create_initial_admin(
            full_name="مدير النظام", username="admin", password="StrongPass1"
        )
        assert configured.catalog_keyring.key_ids == (CATALOG_KEY_ID,)
        assert configured.catalog_keyring.public_key(CATALOG_KEY_ID) == CATALOG_PUBLIC_KEY
        assert configured.catalog_online.base_url == "https://sync.example.test"
        assert configured.catalog_online.enabled is True
        assert configured.catalog_sync.keyring is configured.catalog_keyring
        assert configured.catalog_sync.online is configured.catalog_online
        status = configured.catalog_sync.status(admin)
        assert status.keyring_key_ids == (CATALOG_KEY_ID,)
        assert status.online_enabled is True
        assert status.online_base_url == "https://sync.example.test"
        assert status.last_sequence == 0
        preview = configured.catalog_sync.preview_package(admin, signed_catalog_package())
        assert preview.package_id == "pkg-001"
        assert preview.key_id == CATALOG_KEY_ID
        assert preview.conflicts == ()
        assert preview.summary.products_create == 1
    finally:
        configured.close()

    monkeypatch.setenv("CATALOG_PUBLIC_KEYS", "bad")
    bad_key_paths = WorkspacePaths.development(tmp_path / "env_bad_key")
    bad_key_paths.ensure_directories()
    with pytest.raises(CatalogKeyError):
        AppContainer.create(bad_key_paths)

    monkeypatch.setenv("CATALOG_PUBLIC_KEYS", f"{CATALOG_KEY_ID}={CATALOG_PUBLIC_KEY.hex()}")
    monkeypatch.setenv("CATALOG_SYNC_URL", "http://insecure.example.test")
    bad_url_paths = WorkspacePaths.development(tmp_path / "env_bad_url")
    bad_url_paths.ensure_directories()
    with pytest.raises(CatalogOnlineError):
        AppContainer.create(bad_url_paths)
