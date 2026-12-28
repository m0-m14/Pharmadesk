"""End-to-end: builder snapshot + delta packages apply through CatalogSyncService."""

from __future__ import annotations

import csv
import hashlib
from pathlib import Path
from typing import cast

from catalog_builder.builder import build_catalog
from catalog_builder.spreadsheet import REQUIRED_COLUMNS
from sqlalchemy import select
from tests.support import CATALOG_KEY_ID, CATALOG_SEED, catalog_barcode, catalog_keyring

from pharmadesk.application.catalog_online import parse_manifest
from pharmadesk.application.catalog_sync_service import CatalogSyncService
from pharmadesk.application.permissions import Actor
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.domain.money import Money
from pharmadesk.infrastructure.persistence.models import (
    CatalogAppliedPackage,
    CatalogState,
    Product,
)


def _row(global_code: str, *, barcode: str, **overrides: str) -> dict[str, str]:
    row = {
        "global_code": global_code,
        "name_ar": f"دواء {global_code}",
        "name_en": f"Drug {global_code}",
        "trade_status": "active",
        "manufacturer": "شركة الاختبار للأدوية",
        "form": "أقراص",
        "strength": "500 mg",
        "ingredients": "باراسيتامول 500 mg",
        "unit_code": "BOX",
        "unit_name_ar": "علبة",
        "factor_to_base": "1",
        "is_base": "true",
        "retail_price": "25.00",
        "barcode": barcode,
    }
    row.update(overrides)
    return row


def _write_csv(path: Path, rows: list[dict[str, str]]) -> Path:
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle, lineterminator="\r\n")
        writer.writerow(list(REQUIRED_COLUMNS))
        for row in rows:
            writer.writerow([row.get(column, "") for column in REQUIRED_COLUMNS])
    return path


def _product_details(container: AppContainer, actor: Actor) -> dict[str, object]:
    with container.db.read() as session:
        products = list(session.scalars(select(Product).order_by(Product.id)).all())
    result: dict[str, object] = {}
    for product in products:
        detail = container.catalog.get_product(product.id, actor=actor)
        result[detail.catalog_global_code] = detail
    return result


def test_builder_snapshot_and_delta_apply_cleanly_through_catalog_sync(
    container: AppContainer, admin: object, tmp_path: Path
) -> None:
    actor = cast(Actor, admin)
    service = CatalogSyncService(container.db, container.clock, keyring=catalog_keyring())
    container.catalog_sync = service

    snapshot_rows = [
        _row(
            "D-001",
            barcode=catalog_barcode(201),
            name_ar="دواء ألف",
            manufacturer="شركة ألف",
            retail_price="10.00",
            ingredients="باراسيتامول 500 mg",
        ),
        _row(
            "D-001",
            barcode=catalog_barcode(202),
            name_ar="دواء ألف",
            manufacturer="شركة ألف",
            retail_price="2.50",
            ingredients="باراسيتامول 500 mg",
            unit_code="STRIP",
            unit_name_ar="شريط",
            factor_to_base="10",
            is_base="false",
        ),
        _row(
            "D-002",
            barcode=catalog_barcode(203),
            name_ar="دواء باء",
            manufacturer="شركة باء",
            retail_price="20.00",
        ),
        _row(
            "D-003",
            barcode=catalog_barcode(204),
            name_ar="دواء جيم",
            manufacturer="شركة جيم",
            retail_price="30.00",
        ),
    ]
    snapshot_csv = _write_csv(tmp_path / "catalog-v1.csv", snapshot_rows)
    snapshot_path = tmp_path / "dist" / "packages" / "catalog-0001.pdcat"
    manifest_path = tmp_path / "dist" / "manifest.json"

    snapshot = build_catalog(
        snapshot_csv,
        kind="snapshot",
        key_id=CATALOG_KEY_ID,
        seed=CATALOG_SEED,
        output_path=snapshot_path,
        manifest_path=manifest_path,
        created_at="2026-12-28T12:00:00Z",
    )
    assert snapshot.written
    assert snapshot.package_bytes is not None
    manifest1 = parse_manifest(manifest_path.read_bytes())
    assert manifest1.latest_sequence == 1
    assert manifest1.packages[0].sha256 == hashlib.sha256(
        snapshot_path.read_bytes()
    ).hexdigest()
    assert manifest1.packages[0].size_bytes == snapshot_path.stat().st_size

    preview1 = service.preview_file(actor, snapshot_path)
    assert preview1.conflicts == ()
    assert preview1.expected_last_sequence == 0
    assert preview1.package_id == "catalog-0001"
    assert preview1.sequence == 1
    assert preview1.summary.products_create == 3
    assert preview1.summary.manufacturers_create == 3
    result1 = service.apply_file(
        actor,
        snapshot_path,
        plan_hash=preview1.plan_hash,
        expected_sequence=preview1.expected_last_sequence,
    )
    assert result1.sequence == 1
    assert result1.package_id == "catalog-0001"
    assert len(result1.created_product_ids) == 3
    assert (service.status(actor).last_sequence, service.status(actor).last_package_id) == (
        1,
        "catalog-0001",
    )

    details1 = _product_details(container, actor)
    assert set(details1) == {"D-001", "D-002", "D-003"}
    d001 = details1["D-001"]
    assert d001.name_ar == "دواء ألف"  # type: ignore[attr-defined]
    assert d001.trade_status == "active"  # type: ignore[attr-defined]
    assert d001.retail_price == Money("10.00")  # type: ignore[attr-defined]
    assert len(d001.units) == 2  # type: ignore[attr-defined]
    assert [unit.name_ar for unit in d001.units] == ["علبة", "شريط"]  # type: ignore[attr-defined]
    assert d001.units[1].retail_price == Money("2.50")  # type: ignore[attr-defined]
    d001_id = d001.id  # type: ignore[attr-defined]
    d003_id = details1["D-003"].id  # type: ignore[attr-defined]

    delta_rows = [
        {**snapshot_rows[0], "retail_price": "12.50"},
        snapshot_rows[1],
        {**snapshot_rows[2], "trade_status": "suspended"},
        snapshot_rows[3],
        _row(
            "D-004",
            barcode=catalog_barcode(205),
            name_ar="دواء دال",
            manufacturer="شركة دال",
            retail_price="40.00",
        ),
    ]
    delta_csv = _write_csv(tmp_path / "catalog-v2.csv", delta_rows)
    delta_path = tmp_path / "dist" / "packages" / "catalog-0002.pdcat"
    delta = build_catalog(
        delta_csv,
        kind="delta",
        base_path=snapshot_path,
        key_id=CATALOG_KEY_ID,
        seed=CATALOG_SEED,
        output_path=delta_path,
        manifest_path=manifest_path,
        created_at="2026-12-29T12:00:00Z",
    )
    assert delta.written
    assert delta.sequence == 2
    assert delta.added_global_codes == ("D-004",)
    assert delta.updated_global_codes == ("D-001", "D-002")
    assert [drug.global_code for drug in delta.package.drugs] == [
        "D-001",
        "D-002",
        "D-004",
    ]
    assert sorted(manufacturer.name for manufacturer in delta.package.manufacturers) == [
        "شركة ألف",
        "شركة باء",
        "شركة دال",
    ]

    manifest2 = parse_manifest(manifest_path.read_bytes())
    assert manifest2.latest_sequence == 2
    assert [item.sequence for item in manifest2.packages] == [1, 2]
    assert manifest2.packages[1].sha256 == hashlib.sha256(delta_path.read_bytes()).hexdigest()
    assert manifest2.packages[1].size_bytes == delta_path.stat().st_size
    assert manifest2.packages[1].url == "/v1/catalog/packages/catalog-0002.pdcat"

    preview2 = service.preview_file(actor, delta_path)
    assert preview2.conflicts == ()
    assert preview2.expected_last_sequence == 1
    assert preview2.package_id == "catalog-0002"
    assert preview2.sequence == 2
    assert preview2.requires_price_change is True
    assert preview2.summary.products_create == 1
    assert preview2.summary.products_update == 2
    assert preview2.summary.price_changes == 1
    assert len(preview2.drugs) == 3

    result2 = service.apply_file(
        actor,
        delta_path,
        plan_hash=preview2.plan_hash,
        expected_sequence=preview2.expected_last_sequence,
    )
    assert result2.sequence == 2
    assert result2.package_id == "catalog-0002"
    assert len(result2.created_product_ids) == 1
    assert set(result2.updated_product_ids) == {
        d001_id,
        details1["D-002"].id,  # type: ignore[attr-defined]
    }
    assert d003_id not in result2.updated_product_ids
    assert d003_id not in result2.created_product_ids
    assert service.status(actor).last_sequence == 2
    assert service.status(actor).last_package_id == "catalog-0002"
    with container.db.read() as session:
        state = session.get(CatalogState, 1)
        assert state is not None
        assert (state.last_sequence, state.last_package_id) == (2, "catalog-0002")
        applied = list(
            session.scalars(
                select(CatalogAppliedPackage).order_by(CatalogAppliedPackage.sequence)
            ).all()
        )
        assert [row.sequence for row in applied] == [1, 2]
        assert [row.package_id for row in applied] == ["catalog-0001", "catalog-0002"]

    details2 = _product_details(container, actor)
    assert set(details2) == {"D-001", "D-002", "D-003", "D-004"}
    d001_after = details2["D-001"]
    assert d001_after.retail_price == Money("12.50")  # type: ignore[attr-defined]
    assert d001_after.units[0].retail_price == Money("12.50")  # type: ignore[attr-defined]
    assert d001_after.units[1].retail_price == Money("2.50")  # type: ignore[attr-defined]
    assert details2["D-002"].trade_status == "suspended"  # type: ignore[attr-defined]
    assert details2["D-003"].trade_status == "active"  # type: ignore[attr-defined]
    assert details2["D-003"].retail_price == Money("30.00")  # type: ignore[attr-defined]
    assert details2["D-004"].name_ar == "دواء دال"  # type: ignore[attr-defined]
    assert details2["D-004"].retail_price == Money("40.00")  # type: ignore[attr-defined]
