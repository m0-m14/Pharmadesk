"""Phase 8 performance probe: large catalogue, measured service latencies.

Creates an isolated workspace under ``.tmp`` (never the real database), bulk
seeds a realistic 10,000-product catalogue with one unit, one barcode, one batch
and one stock movement each, then times the operations a pharmacy touches at the
counter and in reports.

Run:
    .venv\\Scripts\\python.exe scripts\\phase8_perf_probe.py --products 10000

The JSON result is written to ``.tmp/phase8_perf.json``.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
import statistics
import time
from pathlib import Path

from pharmadesk.application.permissions import Actor
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.bootstrap.paths import WorkspacePaths
from pharmadesk.domain.barcode import ean13_check_digit
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.domain.text import fold_search_text

PROJECT_ROOT = Path(__file__).resolve().parents[1]
RESULT_PATH = PROJECT_ROOT / ".tmp" / "phase8_perf.json"


def _ean13(index: int) -> str:
    body = f"6280000{index:05d}"
    return body + ean13_check_digit(body)


def _bulk_seed(path: Path, products: int, today: str) -> None:
    money_cost = Money("10.00").to_storage()
    money_retail = Money("25.00").to_storage()
    qty = Quantity("100").to_storage()
    min_stock = Quantity("5").to_storage()
    now = f"{today}T00:00:00.000Z"

    product_rows = []
    unit_rows = []
    barcode_rows = []
    batch_rows = []
    movement_rows = []
    for index in range(1, products + 1):
        pid = index
        name_ar = f"صنف اختبار {index}"
        name_en = f"Test Item {index}"
        product_rows.append(
            (
                pid,
                f"P{pid:025d}",
                f"CODE{pid:07d}",
                name_ar,
                name_en,
                "Paracetamol",
                "أقراص",
                "500 مجم",
                "علبة",
                0,
                "",
                "",
                "",
                "",
                "",
                fold_search_text(name_ar),
                fold_search_text(name_en),
                fold_search_text("Paracetamol"),
                "",
                "standard",
                min_stock,
                1,
                money_cost,
                money_retail,
                qty,
                now,
                now,
            )
        )
        unit_rows.append((pid, pid, "علبة", Quantity("1").to_storage(), money_retail, 1, 1))
        barcode_rows.append((pid, _ean13(index), pid, pid, "EAN13", 1, now))
        batch_rows.append(
            (
                pid,
                f"B{pid:025d}",
                pid,
                f"BATCH-{pid}",
                "2031-12-31",
                now,
                None,
                None,
                money_cost,
                qty,
                qty,
                "active",
                "",
                now,
            )
        )
        movement_rows.append(
            (
                pid,
                f"M{pid:025d}",
                now,
                today,
                pid,
                pid,
                qty,
                money_cost,
                "purchase",
                "seed",
                None,
                "",
                1,
                None,
            )
        )

    connection = sqlite3.connect(str(path))
    try:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA synchronous=OFF")
        with connection:
            connection.executemany(
                "INSERT INTO products (id, uid, internal_code, name_ar, name_en, "
                "scientific_name, form, strength, base_unit_name, is_prescription, "
                "route, pack_size, atc_code, registration_no, storage_conditions, "
                "search_name_ar, search_name_en, search_scientific, search_code, "
                "tax_category, min_stock_base, is_active, cost_wac, retail_price, "
                "on_hand_base, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
                "?, ?, ?, ?, ?, ?, ?)",
                product_rows,
            )
            connection.executemany(
                "INSERT INTO product_units (id, product_id, name_ar, factor_to_base, "
                "retail_price, is_default_sale, is_default_purchase) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                unit_rows,
            )
            connection.executemany(
                "INSERT INTO barcodes (id, barcode, product_id, unit_id, symbology, "
                "is_primary, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                barcode_rows,
            )
            connection.executemany(
                "INSERT INTO batches (id, uid, product_id, batch_no, expiry_date, "
                "received_at, supplier_id, purchase_item_id, unit_cost_base, "
                "qty_received_base, qty_on_hand_base, status, location, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                batch_rows,
            )
            connection.executemany(
                "INSERT INTO stock_movements (id, uid, ts, business_date, product_id, "
                "batch_id, qty_delta_base, unit_cost_base, movement_type, ref_type, "
                "ref_id, reason, user_id, shift_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                movement_rows,
            )
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        connection.close()


def _timed(callable_, repeats: int = 3) -> dict[str, float]:
    samples: list[float] = []
    for _ in range(repeats):
        started = time.perf_counter()
        callable_()
        samples.append((time.perf_counter() - started) * 1000.0)
    return {
        "min_ms": round(min(samples), 2),
        "median_ms": round(statistics.median(samples), 2),
        "max_ms": round(max(samples), 2),
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--products", type=int, default=10_000)
    parser.add_argument("--repeats", type=int, default=3)
    args = parser.parse_args()

    root = PROJECT_ROOT / ".tmp" / "phase8-perf"
    if root.exists():
        shutil.rmtree(root)
    paths = WorkspacePaths.development(root)
    paths.ensure_directories()

    app = AppContainer.create(paths)
    try:
        owner = app.create_initial_admin(
            full_name="مدير قياس الأداء", username="perf-admin", password="StrongPass1"
        )
        today = app.clock.today()
        app.db.close()
        _bulk_seed(paths.data / "pharmadesk.db", args.products, today)
    finally:
        app.close()

    app = AppContainer.create(paths)
    try:
        owner = app.auth.authenticate("perf-admin", "StrongPass1")
        assert isinstance(owner, Actor)

        def _pos_open() -> None:
            app.catalog.search_products(actor=owner, limit=50)

        def _pos_scan() -> None:
            cart = app.pos.new_cart()
            app.pos.scan(owner, cart, _ean13(args.products), Quantity("1"))

        def _search_arabic() -> None:
            rows = app.catalog.quick_search(
                actor=owner, text=f"صنف اختبار {args.products}", limit=8
            )
            assert rows

        def _search_barcode() -> None:
            rows = app.catalog.quick_search(actor=owner, text=_ean13(args.products), limit=8)
            assert rows

        def _stock_report() -> None:
            rows = app.reports.stock_report(owner)
            assert len(rows) == args.products

        def _dashboard() -> None:
            app.reports.dashboard(actor=owner)

        def _low_stock() -> None:
            app.reports.low_stock_report(owner)

        result = {
            "products": args.products,
            "repeats": args.repeats,
            "pos_open_initial_list": _timed(_pos_open, args.repeats),
            "pos_scan_by_barcode": _timed(_pos_scan, args.repeats),
            "quick_search_arabic": _timed(_search_arabic, args.repeats),
            "quick_search_barcode": _timed(_search_barcode, args.repeats),
            "stock_report_all_products": _timed(_stock_report, args.repeats),
            "dashboard": _timed(_dashboard, args.repeats),
            "low_stock_report": _timed(_low_stock, args.repeats),
            "integrity_check": _timed(lambda: app.inventory.integrity_check(actor=owner), 1),
        }
        RESULT_PATH.parent.mkdir(parents=True, exist_ok=True)
        RESULT_PATH.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps({key: value for key, value in result.items()}, ensure_ascii=True))
        return 0
    finally:
        app.close()


if __name__ == "__main__":
    raise SystemExit(main())
