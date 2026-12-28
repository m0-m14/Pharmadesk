"""Phase 7E benchmark: isolated catalogue, before/after timings, SQL counts.

The script never opens the real pharmacy database.  It builds a throw-away
workspace under ``.tmp/phase7-bench`` and seeds a realistic catalogue through the
same application services the UI uses, then measures:

* ``quick_search`` (live POS search) at three catalogue sizes;
* the previous single-``ilike`` query shape on the same data (before/after);
* dashboard, replenishment, reports and the POS FEFO preview;
* SQL statement counts, to prove search cost does not grow with the catalogue.

Run:  .venv\\Scripts\\python.exe scripts\\bench_phase7.py
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import statistics
import sys
import time
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("PYTHONUTF8", "1")
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from sqlalchemy import event, or_, select  # noqa: E402

from pharmadesk.application.dto import (  # noqa: E402
    IngredientInput,
    ProductInput,
    PurchaseLineInput,
    UnitInput,
)
from pharmadesk.application.stock_queries import sellable_by_products  # noqa: E402
from pharmadesk.bootstrap.container import AppContainer  # noqa: E402
from pharmadesk.bootstrap.paths import WorkspacePaths  # noqa: E402
from pharmadesk.domain.cart import Cart  # noqa: E402
from pharmadesk.domain.drug import normalize_ingredient  # noqa: E402
from pharmadesk.domain.money import Money  # noqa: E402
from pharmadesk.domain.quantity import Quantity  # noqa: E402
from pharmadesk.domain.text import normalize_digits  # noqa: E402
from pharmadesk.infrastructure.persistence.models import (  # noqa: E402
    Barcode,
    Batch,
    Product,
    ProductIngredient,
    ProductUnit,
)

DATA_ROOT = ROOT / ".tmp" / "phase7-bench"
RESULT_FILE = DATA_ROOT / "phase7_bench_results.json"

ARABIC_BASES: tuple[tuple[str, str], ...] = (
    ("أموكسيسيلين", "Amoxicillin"),
    ("باراسيتامول", "Paracetamol"),
    ("إيبوبروفين", "Ibuprofen"),
    ("سيتريزين", "Cetirizine"),
    ("ميتفورمين", "Metformin"),
    ("أوميبرازول", "Omeprazole"),
    ("أزيثرومايسين", "Azithromycin"),
    ("فيتامين سي", "Vitamin C"),
    ("ديكلوفيناك", "Diclofenac"),
    ("لوراتادين", "Loratadine"),
)
BRANDS_AR = ("نوفا", "الدلتا", "النيل", "الشفاء", "المصرية")
BRANDS_EN = ("Nova", "Delta", "Nile", "Shifa", "Egypharm")
STRENGTHS = ("125", "250", "500", "1000")
FORMS = ("أقراص", "كبسولات", "شراب")


def ean13(body: str) -> str:
    """Build a valid EAN-13 from a 12-digit body (same rule as the domain)."""
    from pharmadesk.domain.barcode import ean13_check_digit

    assert len(body) == 12
    return body + ean13_check_digit(body)


def product_barcode(index: int) -> str:
    return ean13(f"6280{index:08d}")


def measure(fn: Callable[[], Any], repeats: int) -> dict[str, float]:
    fn()
    timings: list[float] = []
    for _ in range(repeats):
        started = time.perf_counter()
        fn()
        timings.append((time.perf_counter() - started) * 1000)
    timings.sort()
    p95_index = min(len(timings) - 1, int(len(timings) * 0.95))
    return {
        "median_ms": round(statistics.median(timings), 2),
        "p95_ms": round(timings[p95_index], 2),
        "runs": len(timings),
    }


class StatementCounter:
    def __init__(self, app: AppContainer) -> None:
        self._engine = app.db.engine
        self.count = 0

    def _before(self, *_args: Any, **_kwargs: Any) -> None:
        self.count += 1

    def __enter__(self) -> StatementCounter:
        event.listen(self._engine, "before_cursor_execute", self._before)
        return self

    def __exit__(self, *_exc: object) -> None:
        event.remove(self._engine, "before_cursor_execute", self._before)


def count_statements(app: AppContainer, fn: Callable[[], Any]) -> int:
    with StatementCounter(app) as counter:
        fn()
    return counter.count


# --------------------------------------------------------------- legacy search
def _legacy_rank(product: Product, cleaned: str, barcode_ids: set[int]) -> int:
    lowered = cleaned.casefold()
    if product.id in barcode_ids:
        return 0
    if (product.internal_code or "").strip().casefold() == lowered:
        return 1
    if product.name_ar.strip().casefold() == lowered:
        return 2
    if product.name_ar.strip().casefold().startswith(lowered):
        return 3
    if product.name_en.strip().casefold().startswith(lowered):
        return 3
    return 4


def legacy_quick_search(catalog: Any, text: str, limit: int = 8) -> list[int]:
    """Reproduce the pre-Phase-7 query shape on the same data."""
    cleaned = normalize_digits(text).strip()
    if not cleaned:
        return []
    limit = max(1, min(limit, 20))
    like = f"%{cleaned}%"
    ingredient_key = normalize_ingredient(cleaned)
    with catalog._db.read() as session:
        ingredient_ids: list[int] = []
        if ingredient_key:
            ingredient_ids = list(
                session.scalars(
                    select(ProductIngredient.product_id)
                    .where(ProductIngredient.normalized_name.like(f"%{ingredient_key}%"))
                    .distinct()
                ).all()
            )
        barcode_ids = set(
            session.scalars(select(Barcode.product_id).where(Barcode.barcode == cleaned)).all()
        )
        exact_matches = session.scalars(
            select(Product).where(
                Product.is_active.is_(True),
                or_(
                    Product.internal_code.ilike(cleaned),
                    Product.name_ar.ilike(cleaned),
                    Product.id.in_(barcode_ids),
                    Product.id.in_(ingredient_ids),
                ),
            )
        ).all()
        candidates: dict[int, Product] = {product.id: product for product in exact_matches}
        for product in session.scalars(
            select(Product)
            .where(
                Product.is_active.is_(True),
                or_(
                    Product.name_ar.ilike(like),
                    Product.name_en.ilike(like),
                    Product.scientific_name.ilike(like),
                    Product.internal_code.ilike(like),
                    Product.id.in_(barcode_ids),
                    Product.id.in_(ingredient_ids),
                ),
            )
            .limit(limit * 5)
        ).all():
            candidates.setdefault(product.id, product)
        products = list(candidates.values())
        products.sort(key=lambda item: (_legacy_rank(item, cleaned, barcode_ids), item.name_ar))
        products = products[:limit]
        product_ids = [product.id for product in products]
        session.scalars(
            select(ProductUnit)
            .where(ProductUnit.product_id.in_(product_ids))
            .order_by(ProductUnit.is_default_sale.desc(), ProductUnit.id)
        ).all()
        catalog._primary_barcode_map(session, product_ids)
        sellable_by_products(session, product_ids, catalog._clock.today().isoformat())
        catalog._ingredient_summary_map(session, product_ids)
        return product_ids


# ----------------------------------------------------------------- seed helpers
def build_container() -> tuple[AppContainer, Any]:
    if DATA_ROOT.exists():
        shutil.rmtree(DATA_ROOT)
    DATA_ROOT.mkdir(parents=True)
    paths = WorkspacePaths.development(DATA_ROOT)
    paths.ensure_directories()
    app = AppContainer.create(paths)
    admin = app.create_initial_admin(
        full_name="مدير القياس", username="admin", password="StrongPass1"
    )
    return app, admin


def add_products(app: AppContainer, actor: Any, start: int, stop: int) -> list[int]:
    created: list[int] = []
    for index in range(start, stop):
        arabic, scientific = ARABIC_BASES[index % len(ARABIC_BASES)]
        strength = STRENGTHS[index % len(STRENGTHS)]
        brand_ar = BRANDS_AR[index % len(BRANDS_AR)]
        brand_en = BRANDS_EN[index % len(BRANDS_EN)]
        form = FORMS[index % len(FORMS)]
        name_ar = f"{arabic} {strength} مجم {brand_ar}"
        name_en = f"{scientific} {strength}mg {brand_en}"
        barcode = product_barcode(index)
        min_stock = "20" if index % 10 == 0 else "10"
        price = f"{15 + (index % 40)}.00"
        product_id = app.catalog.create_product(
            actor,
            ProductInput(
                name_ar=name_ar,
                name_en=name_en,
                scientific_name=scientific,
                form=form,
                strength=f"{strength} مجم",
                internal_code=f"P{index:06d}",
                base_unit_name="علبة",
                min_stock=Quantity(min_stock),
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
                ingredients=(IngredientInput(name=scientific, strength=f"{strength} mg"),),
            ),
        )
        created.append(product_id)
    return created


def stock_products(
    app: AppContainer,
    actor: Any,
    product_ids: list[int],
    suppliers: list[int],
    *,
    chunk: int = 200,
) -> None:
    today = app.clock.today()
    with app.db.read() as session:
        unit_by_product = {
            int(unit.product_id): int(unit.id)
            for unit in session.scalars(
                select(ProductUnit).where(ProductUnit.product_id.in_(product_ids))
            )
        }
    for offset in range(0, len(product_ids), chunk):
        block = product_ids[offset : offset + chunk]
        lines = []
        for product_id in block:
            index = product_id - 1
            if index % 200 == 0:
                expiry = (today - timedelta(days=60)).isoformat()
            elif index % 25 == 0:
                expiry = (today + timedelta(days=45)).isoformat()
            else:
                expiry = "2029-12-31"
            qty = "4" if index % 10 == 0 else "60"
            lines.append(
                PurchaseLineInput(
                    product_id=product_id,
                    unit_id=unit_by_product[product_id],
                    qty_units=Quantity(qty),
                    unit_cost=Money("10.00"),
                    batch_no=f"B-{product_id:06d}",
                    expiry_date=expiry,
                )
            )
        app.purchasing.create_purchase(
            actor,
            supplier_id=suppliers[(offset // chunk) % len(suppliers)],
            invoice_date=(today - timedelta(days=(offset // chunk) % 20)).isoformat(),
            items=lines,
            auto_post=True,
        )
    # A second, earlier batch for the first 40 products so FEFO really splits.
    if product_ids and product_ids[0] == 1:
        with app.db.read() as session:
            unit_by_product = {
                int(unit.product_id): int(unit.id)
                for unit in session.scalars(
                    select(ProductUnit).where(ProductUnit.product_id.in_(product_ids[:40]))
                )
            }
        app.purchasing.create_purchase(
            actor,
            supplier_id=suppliers[0],
            invoice_date=(today - timedelta(days=40)).isoformat(),
            items=[
                PurchaseLineInput(
                    product_id=product_id,
                    unit_id=unit_by_product[product_id],
                    qty_units=Quantity("10"),
                    unit_cost=Money("10.00"),
                    batch_no=f"EARLY-{product_id:06d}",
                    expiry_date=(today + timedelta(days=120)).isoformat(),
                )
                for product_id in product_ids[:40]
            ],
            auto_post=True,
        )


def sell_products(app: AppContainer, actor: Any, count: int, barcodes: list[str]) -> int:
    sold = 0
    window = min(300, len(barcodes))
    for sale_index in range(count):
        first = (sale_index * 2) % window
        picks = [first + 1, first + 2]
        if any(pick % 10 == 0 or pick % 200 == 0 for pick in picks):
            continue
        if any(pick >= len(barcodes) for pick in picks):
            continue
        cart = app.pos.new_cart()
        for pick in picks:
            app.pos.scan(actor, cart, barcodes[pick], Quantity("1"))
        app.sales.post_sale(actor, cart, payment_type="cash", tendered=Money("1000"))
        sold += 1
    return sold


# ---------------------------------------------------------------------- bench
def run(products: int, sales: int, repeats: int) -> dict[str, Any]:
    started = time.perf_counter()
    app, actor = build_container()
    today = app.clock.today()
    suppliers = [
        app.purchasing.create_supplier(
            actor,
            name=f"مورد القياس {index + 1}",
            lead_time_days=(0, 7, 14, 21, 30)[index % 5],
        )
        for index in range(5)
    ]
    from tests.support import open_shift

    results: dict[str, Any] = {
        "dataset": {"products": products, "sales_requested": sales},
        "search_scaling": {},
        "before_after": {},
        "screens": {},
        "statement_counts": {},
        "seeding_seconds": None,
        "total_seconds": None,
    }

    stages = sorted({max(50, products // 8), max(100, products // 2), products})
    created: list[int] = []
    for stage in stages:
        new_ids = add_products(app, actor, len(created), stage)
        created.extend(new_ids)
        stock_products(app, actor, new_ids, suppliers)
        search_cases = {
            "barcode": product_barcode(max(1, stage // 2)),
            "stored_exact": "أموكسيسيلين",
            "one_word_folded": "اموكسيسيلين",
            "two_words_reordered": "500 ايبوبروفين",
            "no_match": "زززززز",
        }
        stage_results: dict[str, Any] = {"quick_search": {}, "legacy": {}}
        for name, query in search_cases.items():
            stage_results["quick_search"][name] = {
                **measure(lambda q=query: app.catalog.quick_search(actor=actor, text=q), repeats),
                "statements": count_statements(
                    app, lambda q=query: app.catalog.quick_search(actor=actor, text=q)
                ),
                "hits": len(app.catalog.quick_search(actor=actor, text=query)),
            }
            stage_results["legacy"][name] = {
                **measure(
                    lambda q=query: legacy_quick_search(app.catalog, q),
                    repeats,
                ),
                "statements": count_statements(
                    app, lambda q=query: legacy_quick_search(app.catalog, q)
                ),
                "hits": len(legacy_quick_search(app.catalog, query)),
            }
        results["search_scaling"][str(stage)] = stage_results

    # ------------------------------------------------------------------ sales
    open_shift(app, actor, opening_float="5000")
    barcodes = [product_barcode(index) for index in range(products)]
    results["dataset"]["sales_posted"] = sell_products(app, actor, sales, barcodes)
    results["seeding_seconds"] = round(time.perf_counter() - started, 2)

    # ------------------------------------------------------- before / after
    for name, _query in search_cases.items():
        new = results["search_scaling"][str(products)]["quick_search"][name]
        old = results["search_scaling"][str(products)]["legacy"][name]
        results["before_after"][name] = {
            "before_median_ms": old["median_ms"],
            "after_median_ms": new["median_ms"],
            "before_statements": old["statements"],
            "after_statements": new["statements"],
            "hits_before": old["hits"],
            "hits_after": new["hits"],
        }

    # ------------------------------------------------------------ POS cart
    cart: Cart = app.pos.new_cart()
    picked = 0
    for index in range(1, min(products, 400)):
        if index % 10 == 0 or index % 200 == 0:
            continue
        if app.pos.scan(actor, cart, barcodes[index], Quantity("1")).added:
            picked += 1
        if picked >= 20:
            break

    def legacy_line_queries() -> None:
        with app.db.read() as session:
            for item in cart.items:
                session.scalars(
                    select(Batch).where(
                        Batch.product_id == item.product_id,
                        Batch.status == "active",
                        Batch.qty_on_hand_base > Quantity.zero(),
                    )
                ).all()

    results["before_after"]["pos_cart_batches"] = {
        "lines": len(cart.items),
        "before_median_ms": measure(legacy_line_queries, repeats)["median_ms"],
        "before_statements": count_statements(app, legacy_line_queries),
        "after_median_ms": measure(lambda: app.pos.cart_batch_plan(actor, cart), repeats)[
            "median_ms"
        ],
        "after_statements": count_statements(app, lambda: app.pos.cart_batch_plan(actor, cart)),
    }

    # --------------------------------------------------------------- screens
    date_from = (today - timedelta(days=29)).isoformat()
    date_to = today.isoformat()
    screens: dict[str, Callable[[], Any]] = {
        "dashboard.operations": lambda: app.dashboard.operations(
            actor, date_from=date_from, date_to=date_to
        ),
        "replenishment.plan": lambda: app.replenishment.plan(actor),
        "reports.sales_30d": lambda: app.reports.sales_report(
            actor, date_from=date_from, date_to=date_to
        ),
        "reports.stock": lambda: app.reports.stock_report(actor),
        "reports.expiry_90d": lambda: app.reports.expiry_report(actor, days=90),
        "catalog.search_products": lambda: app.catalog.search_products(actor=actor, text=""),
        "catalog.search_products_two_words": lambda: app.catalog.search_products(
            actor=actor, text="500 باراسيتامول", limit=200
        ),
        "pos.quick_search_typical": lambda: app.catalog.quick_search(
            actor=actor, text="باراسيتامول 500"
        ),
    }
    for name, fn in screens.items():
        results["screens"][name] = measure(fn, repeats)
        results["statement_counts"][name] = count_statements(app, fn)

    dashboard = app.dashboard.operations(actor, date_from=date_from, date_to=date_to)
    plan = app.replenishment.plan(actor)
    results["dataset"].update(
        {
            "units": products,
            "low_stock_rows": dashboard.stock.low_stock_count,
            "expiring_rows": dashboard.stock.expiring_count,
            "expired_rows": dashboard.stock.expired_count,
            "reorder_suggestions": len(plan.rows),
            "cart_lines_measured": len(cart.items),
        }
    )
    results["total_seconds"] = round(time.perf_counter() - started, 2)
    app.close()
    return results


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--products", type=int, default=2000)
    parser.add_argument("--sales", type=int, default=300)
    parser.add_argument("--repeats", type=int, default=5)
    args = parser.parse_args()

    results = run(args.products, args.sales, args.repeats)
    RESULT_FILE.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")

    print("Phase 7E benchmark")
    print(json.dumps(results["dataset"], ensure_ascii=False, indent=2))
    print("\nSearch scaling (median ms / statements):")
    for stage, data in results["search_scaling"].items():
        print(f"  products={stage}")
        for name in data["quick_search"]:
            new = data["quick_search"][name]
            old = data["legacy"][name]
            print(
                f"    {name:22} new {new['median_ms']:7.2f} ms / {new['statements']:2d} SQL"
                f"   old {old['median_ms']:8.2f} ms / {old['statements']:2d} SQL"
            )
    print("\nBefore/after at final size:")
    for name, data in results["before_after"].items():
        print(f"  {name}: {data}")
    print("\nScreens (median ms / statements):")
    for name, data in results["screens"].items():
        print(
            f"  {name:34} {data['median_ms']:8.2f} ms  "
            f"p95 {data['p95_ms']:8.2f} ms  {results['statement_counts'][name]:3d} SQL"
        )
    print(f"\nSeeding: {results['seeding_seconds']} s — total: {results['total_seconds']} s")
    print(f"Results: {RESULT_FILE}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
