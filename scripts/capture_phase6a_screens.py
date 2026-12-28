"""Capture Phase 6A UI evidence (offscreen) at three common resolutions."""

from __future__ import annotations

import os
import sys
from datetime import timedelta
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("PYTHONUTF8", "1")

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from PySide6.QtCore import QSize  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402
from tests.support import add_product, add_supplier, make_ean13, open_shift  # noqa: E402

from pharmadesk.application.dto import PurchaseLineInput  # noqa: E402
from pharmadesk.bootstrap.container import AppContainer  # noqa: E402
from pharmadesk.bootstrap.paths import WorkspacePaths  # noqa: E402
from pharmadesk.domain.money import Money  # noqa: E402
from pharmadesk.domain.quantity import Quantity  # noqa: E402
from pharmadesk.ui.main_window import MainWindow  # noqa: E402
from pharmadesk.ui.theme import apply_theme  # noqa: E402
from pharmadesk.ui.widgets import select_table_row  # noqa: E402

OUT = ROOT / ".tmp" / "screenshots_6a"
OUT.mkdir(parents=True, exist_ok=True)
DATA = ROOT / ".tmp" / "screenshots_6a_data"
if DATA.exists():
    import shutil

    shutil.rmtree(DATA)
DATA.mkdir(parents=True)

paths = WorkspacePaths.development(DATA)
paths.ensure_directories()
container = AppContainer.create(paths)
admin = container.create_initial_admin(
    full_name="مدير النظام", username="admin", password="StrongPass1"
)
open_shift(container, admin, opening_float="1000")

supplier_a = add_supplier(container, admin, name="شركة النيل للأدوية")
supplier_b = add_supplier(container, admin, name="مخازن الدلتا الطبية")
product = add_product(container, admin, barcode=make_ean13("622100000001"), price="25.00")
product_two = add_product(
    container, admin, name="أموكسيسيلين شراب 250 مجم", barcode="AMOX-SYR-60", price="45.00"
)
unit = next(
    u for u in container.catalog.get_product(product, actor=admin).units if u.is_default_sale
)
unit_two = next(
    u for u in container.catalog.get_product(product_two, actor=admin).units if u.is_default_sale
)
today = container.clock.today()

day = lambda offset: (today + timedelta(days=offset)).isoformat()  # noqa: E731

invoice_ids = []
for offset, qty, cost, due_offset, batch in (
    (-40, "60", "10.00", -30, "NILE-OLD"),
    (-8, "40", "10.50", 12, "NILE-NEW"),
):
    invoice_ids.append(
        container.purchasing.create_purchase(
            admin,
            supplier_id=supplier_a,
            invoice_date=day(offset),
            items=[
                PurchaseLineInput(
                    product_id=product,
                    unit_id=unit.id,
                    qty_units=Quantity(qty),
                    unit_cost=Money(cost),
                    batch_no=batch,
                    expiry_date="2031-12-31",
                )
            ],
            due_date=day(due_offset),
            supplier_invoice_no=f"NILE-{abs(offset)}",
            notes="توريد أدوية",
        )
    )
first_invoice = container.purchasing.create_purchase(
    admin,
    supplier_id=supplier_a,
    invoice_date=day(-2),
    items=[
        PurchaseLineInput(
            product_id=product_two,
            unit_id=unit_two.id,
            qty_units=Quantity("12"),
            unit_cost=Money("30.00"),
            batch_no="AMX-01",
            expiry_date="2030-06-30",
        )
    ],
    due_date=day(20),
    supplier_invoice_no="NILE-SYR-9",
    paid_at_purchase=Money("100.00"),
    payment_method="cash",
    payment_reference="CASH-6A",
    notes="شراب — مدفوع جزئيًا عند الشراء",
)
container.purchasing.pay_supplier(
    admin,
    supplier_id=supplier_a,
    amount=Money("150.00"),
    method="transfer",
    reference="BANK-2026-11",
    manual_allocations=[(invoice_ids[0], Money("150.00"))],
    notes="تحويل بنكي",
)
container.purchasing.create_purchase(
    admin,
    supplier_id=supplier_b,
    invoice_date=day(-15),
    items=[
        PurchaseLineInput(
            product_id=product,
            unit_id=unit.id,
            qty_units=Quantity("30"),
            unit_cost=Money("11.00"),
            batch_no="DELTA-01",
            expiry_date="2032-01-31",
        )
    ],
    due_date=day(5),
    supplier_invoice_no="DLT-77",
)

app = QApplication.instance() or QApplication([])
from PySide6.QtGui import QFontDatabase  # noqa: E402

for font_file in ("segoeui.ttf", "segoeuib.ttf", "arial.ttf"):
    QFontDatabase.addApplicationFont(str(Path("C:/Windows/Fonts") / font_file))
apply_theme(app)
window = MainWindow(container)
window.show()
window.open_page("suppliers")
page = window.current_page()
select_table_row(page.table, 0)
app.processEvents()

sizes = (QSize(1366, 768), QSize(1536, 864), QSize(1920, 1080))
for size in sizes:
    window.resize(size)
    app.processEvents()
    for mode in ("expanded", "compact", "hidden"):
        window._apply_sidebar_mode(mode, animate=False, persist=False)
        app.processEvents()
        target = OUT / f"suppliers_{size.width()}x{size.height()}_{mode}.png"
        assert window.grab().save(str(target)), target
        print("saved", target.name, "stack", window.stack.width(), "x", window.stack.height())

# Extra: the statement tab and the aging dialog for the same supplier.
window.resize(QSize(1536, 864))
window._apply_sidebar_mode("expanded", animate=False, persist=False)
page.tabs.setCurrentIndex(2)
app.processEvents()
target = OUT / "supplier_statement_1536x864_expanded.png"
assert window.grab().save(str(target)), target
print("saved", target.name)

page.tabs.setCurrentIndex(1)
app.processEvents()
target = OUT / "supplier_payments_1536x864_expanded.png"
assert window.grab().save(str(target)), target
print("saved", target.name)

window.close()
container.close()
print("done", first_invoice)
