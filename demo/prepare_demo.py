"""Create a brand-new Demo database with synthetic Egyptian pharmacy data.

This script never copies, opens or reads the development database.  It builds
an empty database inside the requested demo workspace (``demo/.devdata`` by
default) through the normal application startup path, then seeds industrial-only
data: fictional names, synthetic EAN-13 barcodes, clearly fake pharmacy
identity, and no patient/personal data.

Every date in the seed is derived from the application clock at run time, so the
same seed produces a demo that is valid on any day: batches expire in the future
and the opening shift carries the local business date.
"""

from __future__ import annotations

import argparse
import hashlib
import sys
from datetime import date, timedelta
from pathlib import Path

DEMO_ROOT = Path(__file__).resolve().parent
PROJECT_ROOT = DEMO_ROOT.parent
DEV_DATA = (PROJECT_ROOT / ".devdata").resolve()
DEV_DATABASE = (DEV_DATA / "data" / "pharmadesk.db").resolve()

ADMIN_USERNAME = "demo_admin"
ADMIN_PASSWORD = "Demo#Admin2026"
CASHIER_USERNAME = "demo_cashier"
CASHIER_PASSWORD = "Demo#Cashier2026"

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

#: Explicitly fake identity.  The word "تجريبي" and the ``DEMO-`` prefixes make
#: it impossible to mistake these values for a real licence or tax number.
DEMO_IDENTITY: dict[str, object] = {
    "pharmacy.name": "صيدلية النور — عرض تجريبي",
    "pharmacy.phone": "0100 000 0000",
    "pharmacy.address": "شارع 100 — حي العرض التجريبي — مدينة افتراضية",
    "pharmacy.license_no": "DEMO-LIC-0000",
    "pharmacy.tax_id": "DEMO-TAX-0000",
    "receipt.footer": "بيانات عرض تجريبي — ليست فاتورة ضريبية",
}

CATEGORIES: tuple[str, ...] = (
    "مسكنات وخوافض حرارة",
    "مضادات حيوية",
    "جهاز هضمي",
    "فيتامينات ومكملات",
    "أدوية تنفسية",
    "أدوية مزمنة",
    "مستلزمات وعناية",
)

MANUFACTURERS: tuple[tuple[str, str], ...] = (
    ("مختبرات النور الدوائية — عرض تجريبي", "مصر"),
    ("شركة الدلتا للأدوية — عرض تجريبي", "مصر"),
    ("مصنع الوادي الطبي — عرض تجريبي", "مصر"),
    ("شركة الأمل للمستحضرات — عرض تجريبي", "مصر"),
    ("مورد المستلزمات الطبية التجريبي", "مصر"),
)

# name, scientific, form, strength, price, EAN-13 body, min_stock,
# category index, manufacturer index, route, atc, pack_size, storage
PRODUCTS: tuple[tuple[str, str, str, str, str, str, str, int, int, str, str, str, str], ...] = (
    (
        "باراسيتامول 500 مجم أقراص",
        "Paracetamol",
        "أقراص",
        "500 مجم",
        "25.00",
        "622100000001",
        "10",
        0,
        0,
        "فموي",
        "N02BE01",
        "20 قرص",
        "يحفظ في مكان جاف بعيدًا عن الضوء",
    ),
    (
        "أموكسيسيلين 500 مجم كبسولات",
        "Amoxicillin",
        "كبسولات",
        "500 مجم",
        "48.00",
        "622100000002",
        "10",
        1,
        1,
        "فموي",
        "J01CA04",
        "16 كبسولة",
        "يحفظ في مكان جاف",
    ),
    (
        "إيبوبروفين 400 مجم أقراص",
        "Ibuprofen",
        "أقراص",
        "400 مجم",
        "30.00",
        "622100000003",
        "10",
        0,
        1,
        "فموي",
        "M01AE01",
        "20 قرص",
        "يحفظ في مكان جاف بعيدًا عن الضوء",
    ),
    (
        "أوميبرازول 20 مجم كبسولات",
        "Omeprazole",
        "كبسولات",
        "20 مجم",
        "55.00",
        "622100000004",
        "8",
        2,
        2,
        "فموي",
        "A02BC01",
        "14 كبسولة",
        "يحفظ في مكان جاف",
    ),
    (
        "ميتفورمين 500 مجم أقراص",
        "Metformin",
        "أقراص",
        "500 مجم",
        "42.00",
        "622100000005",
        "10",
        5,
        3,
        "فموي",
        "A10BA02",
        "30 قرص",
        "يحفظ في مكان جاف",
    ),
    (
        "فيتامين د3 5000 وحدة أقراص",
        "Cholecalciferol",
        "أقراص",
        "5000 IU",
        "75.00",
        "622100000006",
        "5",
        3,
        0,
        "فموي",
        "A11CC05",
        "30 قرص",
        "يحفظ في مكان جاف",
    ),
    (
        "محلول معالجة الجفاف أكياس",
        "Oral Rehydration Salts",
        "أكياس",
        "20.5 جم",
        "12.00",
        "622100000007",
        "20",
        2,
        4,
        "فموي",
        "A07CA",
        "10 أكياس",
        "يحفظ في مكان جاف",
    ),
    (
        "شراب كحة للأطفال 120 مل",
        "Cough Syrup",
        "شراب",
        "120 مل",
        "38.00",
        "622100000008",
        "8",
        4,
        2,
        "فموي",
        "R05CA",
        "زجاجة 120 مل",
        "يحفظ في مكان بارد وجاف",
    ),
    (
        "قطرات عين مرطبة 10 مل",
        "Eye Drops",
        "قطرات",
        "10 مل",
        "28.00",
        "622100000009",
        "6",
        6,
        3,
        "موضعي",
        "S01XA20",
        "زجاجة 10 مل",
        "يحفظ في مكان بارد",
    ),
    (
        "كريم مرطب 50 جم",
        "Moisturizing Cream",
        "كريم",
        "50 جم",
        "35.00",
        "622100000010",
        "6",
        6,
        3,
        "موضعي",
        "D02AC",
        "أنبوب 50 جم",
        "يحفظ في مكان جاف",
    ),
    (
        "جهاز قياس حرارة رقمي",
        "Digital Thermometer",
        "جهاز",
        "-",
        "120.00",
        "622100000011",
        "3",
        6,
        4,
        "-",
        "",
        "جهاز واحد",
        "يحفظ في مكان جاف",
    ),
    (
        "كمامات طبية 50 قطعة",
        "Medical Masks",
        "علبة",
        "50 قطعة",
        "20.00",
        "622100000012",
        "10",
        6,
        4,
        "-",
        "",
        "علبة 50 قطعة",
        "يحفظ في مكان جاف",
    ),
    (
        "لوراتادين 10 مجم أقراص",
        "Loratadine",
        "أقراص",
        "10 مجم",
        "32.00",
        "622100000013",
        "8",
        4,
        0,
        "فموي",
        "R06AX13",
        "20 قرص",
        "يحفظ في مكان جاف",
    ),
    (
        "سالبوتامول بخاخ 100 ميكروجرام",
        "Salbutamol",
        "بخاخ",
        "100 mcg",
        "65.00",
        "622100000014",
        "6",
        4,
        1,
        "استنشاقي",
        "R03AC02",
        "200 جرعة",
        "يحفظ بعيدًا عن الحرارة",
    ),
    (
        "أموكسيسيلين/كلافولانيك 625 مجم",
        "Amoxicillin/Clavulanic acid",
        "أقراص",
        "625 مجم",
        "95.00",
        "622100000015",
        "8",
        1,
        1,
        "فموي",
        "J01CR02",
        "14 قرص",
        "يحفظ في مكان جاف",
    ),
    (
        "أوميبرازول 40 مجم كبسولات",
        "Omeprazole",
        "كبسولات",
        "40 مجم",
        "80.00",
        "622100000016",
        "6",
        2,
        2,
        "فموي",
        "A02BC01",
        "14 كبسولة",
        "يحفظ في مكان جاف",
    ),
    (
        "سيتيريزين 10 مجم أقراص",
        "Cetirizine",
        "أقراص",
        "10 مجم",
        "28.00",
        "622100000017",
        "8",
        4,
        0,
        "فموي",
        "R06AE07",
        "20 قرص",
        "يحفظ في مكان جاف",
    ),
    (
        "مرهم مضاد حيوي 15 جم",
        "Fusidic acid",
        "مرهم",
        "15 جم",
        "22.00",
        "622100000018",
        "5",
        6,
        3,
        "موضعي",
        "D06AX09",
        "أنبوب 15 جم",
        "يحفظ في مكان بارد",
    ),
    (
        "محلول مطهر 500 مل",
        "Antiseptic Solution",
        "محلول",
        "500 مل",
        "30.00",
        "622100000019",
        "5",
        6,
        4,
        "موضعي",
        "D08AX",
        "زجاجة 500 مل",
        "يحفظ بعيدًا عن الضوء",
    ),
    (
        "شاش طبي معقم 10x10 سم",
        "Sterile Gauze",
        "ضمادة",
        "10x10 سم",
        "15.00",
        "622100000020",
        "10",
        6,
        4,
        "-",
        "",
        "عبوة 10 قطع",
        "يحفظ في مكان جاف",
    ),
)

SUPPLIERS: tuple[tuple[str, str, str], ...] = (
    ("شركة النيل للتوزيع الدوائي — عرض تجريبي", "0100 000 0101", "القاهرة — منطقة صناعية تجريبية"),
    ("مخازن الدلتا الطبية — عرض تجريبي", "0100 000 0102", "المنصورة — منطقة تجريبية"),
    ("شركة الشفاء للتوريدات — عرض تجريبي", "0100 000 0103", "الإسكندرية — منطقة تجريبية"),
)

CUSTOMERS: tuple[tuple[str, str, str | None], ...] = (
    ("صيدلية النموذج — عميل آجل (تجريبي)", "0110 000 0101", "5000"),
    ("مركز الرعاية التجريبي — عميل آجل", "0110 000 0102", "3000"),
    ("شركة الرعاية المنزلية — عميل آجل", "0110 000 0103", "2000"),
    ("عميل نقدي تجريبي", "", None),
)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest().upper()


def _expiry(today: date, days: int) -> str:
    return (today + timedelta(days=days)).isoformat()


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Seed the isolated PharmaDesk demo database.")
    parser.add_argument(
        "--workspace",
        type=Path,
        default=DEMO_ROOT,
        help="Demo workspace root (defaults to this script's folder).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    from pharmadesk.application.dto import ProductInput, PurchaseLineInput, UnitInput
    from pharmadesk.bootstrap.paths import WorkspacePaths, is_within
    from pharmadesk.bootstrap.startup import initialize_application
    from pharmadesk.domain.barcode import ean13_check_digit
    from pharmadesk.domain.money import Money
    from pharmadesk.domain.quantity import Quantity
    from pharmadesk.infrastructure.persistence.session import local_today_iso

    args = _parse_args(argv)
    workspace = args.workspace.resolve()

    if workspace == PROJECT_ROOT or is_within(workspace, PROJECT_ROOT):
        print(
            "[PREPARE][ABORT] workspace must be below the project root, "
            f"not a parent of it: {workspace}",
            file=sys.stderr,
        )
        return 2
    if workspace == DEV_DATA or is_within(DEV_DATA, workspace):
        print(
            f"[PREPARE][ABORT] workspace points at the development data folder: {workspace}",
            file=sys.stderr,
        )
        return 2
    if not workspace.is_dir():
        print(f"[PREPARE][ABORT] workspace does not exist: {workspace}", file=sys.stderr)
        return 2

    paths = WorkspacePaths.development(workspace)
    db_path = (paths.data / "pharmadesk.db").resolve()

    if not is_within(workspace, db_path):
        print(
            f"[PREPARE][ABORT] database would escape the demo workspace: {db_path}", file=sys.stderr
        )
        return 2
    if db_path == DEV_DATABASE:
        print("[PREPARE][ABORT] database path equals the development database", file=sys.stderr)
        return 2
    if db_path.exists():
        print(
            f"[PREPARE][ABORT] demo database already exists; refusing to overwrite: {db_path}",
            file=sys.stderr,
        )
        return 2

    print(f"[PREPARE] workspace : {workspace}")
    print(f"[PREPARE] target db : {db_path}")
    print("[PREPARE] creating a new empty database via the normal startup path")

    container = initialize_application(paths)
    try:
        if container.db.path.resolve() != db_path:
            print("[PREPARE][ABORT] runtime database path mismatch", file=sys.stderr)
            return 2
        if not container.is_first_run():
            print("[PREPARE][ABORT] the new database is not empty", file=sys.stderr)
            return 2
        today = container.clock.today()

        admin = container.create_initial_admin(
            full_name="مدير العرض التجريبي", username=ADMIN_USERNAME, password=ADMIN_PASSWORD
        )

        container.settings.update(admin, dict(DEMO_IDENTITY))

        # -------------------------------------------------- categories/trades
        category_ids = [container.catalog.create_category(admin, name) for name in CATEGORIES]
        manufacturer_ids = [
            container.catalog.create_manufacturer(admin, name, country)
            for name, country in MANUFACTURERS
        ]

        # ---------------------------------------------------------- suppliers
        supplier_ids = [
            container.purchasing.create_supplier(
                admin,
                name=name,
                phone=phone,
                address=address,
                notes="مورد تجريبي للعرض — بيانات صناعية",
            )
            for name, phone, address in SUPPLIERS
        ]

        # ----------------------------------------------------------- products
        product_ids: list[int] = []
        for (
            name,
            scientific,
            form,
            strength,
            price,
            body,
            min_stock,
            category_index,
            manufacturer_index,
            route,
            atc,
            pack_size,
            storage,
        ) in PRODUCTS:
            barcode = body + ean13_check_digit(body)
            unit = UnitInput(
                name_ar="علبة",
                factor_to_base=Quantity("1"),
                retail_price=Money(price),
                barcode=barcode,
                is_default_sale=True,
                is_default_purchase=True,
            )
            product_ids.append(
                container.catalog.create_product(
                    admin,
                    ProductInput(
                        name_ar=name,
                        scientific_name=scientific,
                        form=form,
                        strength=strength,
                        base_unit_name="علبة",
                        min_stock=Quantity(min_stock),
                        retail_price=Money(price),
                        units=(unit,),
                        category_id=category_ids[category_index],
                        manufacturer_id=manufacturer_ids[manufacturer_index],
                        route=route,
                        atc_code=atc,
                        pack_size=pack_size,
                        storage_conditions=storage,
                    ),
                )
            )

        # ------------------------------------------------------------ batches
        def purchase(
            supplier_id: int,
            invoice_no: str,
            lines: list[tuple[int, str, str, str, int]],
        ) -> int:
            items = []
            for index, qty, cost, batch_no, expiry_days in lines:
                detail = container.catalog.get_product(product_ids[index], actor=admin)
                unit = next(unit for unit in detail.units if unit.is_default_purchase)
                items.append(
                    PurchaseLineInput(
                        product_id=product_ids[index],
                        unit_id=unit.id,
                        qty_units=Quantity(qty),
                        unit_cost=Money(cost),
                        batch_no=batch_no,
                        expiry_date=_expiry(today, expiry_days),
                    )
                )
            return container.purchasing.create_purchase(
                admin,
                supplier_id=supplier_id,
                invoice_date=local_today_iso(container.clock),
                items=items,
                supplier_invoice_no=invoice_no,
                notes="فاتورة شراء تجريبية — بيانات صناعية",
            )

        purchase(
            supplier_ids[0],
            "DEMO-PO-0001",
            [
                (0, "60", "15.00", "B-2601", 240),
                (1, "50", "30.00", "B-2602", 300),
                (2, "80", "18.00", "B-2603", 420),
            ],
        )
        purchase(
            supplier_ids[0],
            "DEMO-PO-0002",
            [
                (0, "40", "16.00", "B-2604", 620),
                (3, "40", "35.00", "B-2605", 365),
                (4, "100", "26.00", "B-2606", 540),
                (5, "30", "50.00", "B-2607", 720),
            ],
        )
        purchase(
            supplier_ids[1],
            "DEMO-PO-0003",
            [
                (6, "120", "7.00", "B-2608", 300),
                # Near-expiry batch: FEFO and the expiry worklist must show it.
                (7, "12", "24.00", "B-2614", 34),
                (8, "48", "17.00", "B-2609", 420),
                (9, "50", "22.00", "B-2610", 540),
                (10, "15", "80.00", "B-2612", 900),
                (11, "200", "12.00", "B-2613", 900),
            ],
        )
        purchase(
            supplier_ids[1],
            "DEMO-PO-0004",
            [
                (12, "35", "20.00", "B-2615", 450),
                (13, "20", "42.00", "B-2616", 600),
                (14, "30", "62.00", "B-2617", 300),
            ],
        )
        purchase(
            supplier_ids[2],
            "DEMO-PO-0005",
            [
                (15, "25", "55.00", "B-2618", 540),
                (16, "40", "18.00", "B-2619", 365),
                (17, "40", "16.00", "B-2620", 240),
                (18, "25", "14.00", "B-2621", 450),
                (19, "60", "9.00", "B-2622", 600),
            ],
        )
        # A second near-expiry batch, 75 days out, to make the 90-day worklist
        # show more than one row without duplicating a product.
        purchase(
            supplier_ids[1],
            "DEMO-PO-0006",
            [(12, "10", "21.00", "B-2623", 75)],
        )

        # ---------------------------------------------------------- customers
        for name, phone, limit in CUSTOMERS:
            container.customers.create_customer(
                admin,
                name=name,
                phone=phone,
                credit_limit=Money(limit) if limit is not None else None,
                notes="عميل تجريبي للعرض — بيانات وهمية",
            )

        # ------------------------------------------------------- second user
        temporary_password = "Temp#Cashier01"
        container.auth.create_user(
            admin,
            username=CASHIER_USERNAME,
            full_name="كاشير العرض التجريبي",
            password=temporary_password,
            role_code="CASHIER",
        )
        temporary = container.auth.authenticate(CASHIER_USERNAME, temporary_password)
        container.auth.change_own_password(temporary, temporary_password, CASHIER_PASSWORD)

        # -------------------------------------------------------- open shift
        container.cash.open_shift(admin, opening_float=Money("500"))
        shift = container.cash.current_shift(actor=admin)
        expected_date = local_today_iso(container.clock)
        if shift is None:
            print("[PREPARE][ABORT] the demo shift was not opened", file=sys.stderr)
            return 2
        if shift.business_date != expected_date:
            print(
                f"[PREPARE][ABORT] shift date {shift.business_date} != today {expected_date}",
                file=sys.stderr,
            )
            return 2

        batches = container.inventory.list_batches(actor=admin, limit=5000)
        stock_rows = container.reports.stock_report(actor=admin)

        print("[PREPARE] seeded industrial data:")
        print(f"  products      : {len(product_ids)}")
        print(f"  categories    : {len(category_ids)}")
        print(f"  manufacturers : {len(manufacturer_ids)}")
        print(f"  suppliers     : {len(supplier_ids)}")
        print(f"  customers     : {len(CUSTOMERS)}")
        print(f"  batches       : {len(batches)}")
        print(f"  stock rows    : {len(stock_rows)}")
        print(f"  users         : 2 ({ADMIN_USERNAME}, {CASHIER_USERNAME})")
        print(f"  shift         : {shift.business_date} (open, 500.00)")
        print(f"  pharmacy      : {DEMO_IDENTITY['pharmacy.name']}")
        print(f"  admin         : {ADMIN_USERNAME} / {ADMIN_PASSWORD}")
        print(f"  cashier       : {CASHIER_USERNAME} / {CASHIER_PASSWORD}")
    finally:
        container.close()

    print(f"[PREPARE] demo database sha256: {_sha256(db_path)}")
    print("[PREPARE] done")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
