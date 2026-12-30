"""Frozen build acceptance probe — build-only, never installed or shipped.

This executable is compiled with the same interpreter, dependencies and
PyInstaller settings as PharmaDesk.exe.  It exercises first-run administrator
creation, the real login dialog, a cash sale, logout and a screenshot of the
Arabic RTL login screen against a temporary production root selected through
the standard ``PROGRAMDATA`` environment variable.

It refuses to run when ``PROGRAMDATA`` points at the machine's real
``C:\\ProgramData``.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

APP_VERSION = "0.1.0"
ACCEPT_ADMIN = "accept_admin"
ACCEPT_PASSWORD = "Accept#Pass2026"


def _production_root() -> Path:
    raw = os.environ.get("PROGRAMDATA")
    if not raw:
        raise RuntimeError("PROGRAMDATA is not set; the acceptance probe needs an isolated root")
    root = Path(raw).resolve()
    if root == Path(os.environ.get("SYSTEMROOT", r"C:\Windows")).parent / "ProgramData":
        raise RuntimeError("refusing to run the acceptance probe against the real ProgramData")
    return root / "PharmaDesk"


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication
    from sqlalchemy import func, select

    import pharmadesk.ui.login as login_module
    from pharmadesk.application.dto import ProductInput, PurchaseLineInput, UnitInput
    from pharmadesk.bootstrap.paths import WorkspacePaths
    from pharmadesk.bootstrap.runtime import configure_webengine_cache
    from pharmadesk.bootstrap.startup import initialize_application
    from pharmadesk.domain.barcode import ean13_check_digit
    from pharmadesk.domain.money import Money
    from pharmadesk.domain.quantity import Quantity
    from pharmadesk.infrastructure.persistence.models import Barcode, Sale
    from pharmadesk.infrastructure.persistence.session import local_today_iso
    from pharmadesk.ui.login import LoginDialog
    from pharmadesk.ui.responsive import configure_high_dpi
    from pharmadesk.ui.theme import apply_theme

    root = _production_root()
    paths = WorkspacePaths.production(root)
    paths.ensure_directories()

    configure_high_dpi()
    app = QApplication([sys.argv[0]])
    apply_theme(app)
    rtl = app.layoutDirection() == Qt.LayoutDirection.RightToLeft
    container = initialize_application(paths)
    configure_webengine_cache(paths)

    # The first-run dialog shows a modal success message.  The acceptance probe
    # must not block on it; production code is unchanged.
    login_module.info = lambda *_args, **_kwargs: None

    first_run = container.is_first_run()
    dialog = LoginDialog(container)
    if first_run:
        dialog.full_name.setText("مدير Acceptance")
    dialog.username.setText(ACCEPT_ADMIN)
    dialog.password.setText(ACCEPT_PASSWORD)
    dialog.confirm.setText(ACCEPT_PASSWORD)
    dialog.show()
    app.processEvents()
    screenshot = paths.logs / "acceptance-login.png"
    dialog.grab().save(str(screenshot))
    dialog._submit()
    if dialog.actor is None:
        raise RuntimeError("login dialog did not establish an actor")
    login_ok = container.actor is not None
    dialog.close()

    def sale_count() -> int:
        with container.db.read() as session:
            return int(session.scalar(select(func.count()).select_from(Sale)) or 0)

    sales_before = sale_count()
    with container.db.read() as session:
        barcode_row = session.scalar(select(Barcode.barcode).limit(1))

    if barcode_row is None:
        body = "622100000001"
        barcode = body + ean13_check_digit(body)
        unit = UnitInput(
            name_ar="علبة",
            factor_to_base=Quantity("1"),
            retail_price=Money("25"),
            barcode=barcode,
            is_default_sale=True,
            is_default_purchase=True,
        )
        category_id = container.catalog.create_category(container.actor, "مسكنات")
        product_id = container.catalog.create_product(
            container.actor,
            ProductInput(
                name_ar="باراسيتامول 500 مجم",
                scientific_name="Paracetamol",
                form="أقراص",
                strength="500 مجم",
                base_unit_name="علبة",
                min_stock=Quantity("5"),
                retail_price=Money("25"),
                units=(unit,),
                category_id=category_id,
            ),
        )
        supplier_id = container.purchasing.create_supplier(
            container.actor, name="مورد تجريبي", phone="", address="", notes=""
        )
        detail = container.catalog.get_product(product_id, actor=container.actor)
        purchase_unit = next(item for item in detail.units if item.is_default_purchase)
        container.purchasing.create_purchase(
            container.actor,
            supplier_id=supplier_id,
            invoice_date=local_today_iso(container.clock),
            items=[
                PurchaseLineInput(
                    product_id=product_id,
                    unit_id=purchase_unit.id,
                    qty_units=Quantity("20"),
                    unit_cost=Money("15"),
                    batch_no="B-ACCEPT-1",
                    expiry_date="2035-01-01",
                )
            ],
            supplier_invoice_no="ACCEPT-PO-1",
            notes="",
        )
    else:
        barcode = str(barcode_row)

    if container.cash.current_shift(actor=container.actor) is None:
        container.cash.open_shift(container.actor, opening_float=Money("500"))
    cart = container.pos.new_cart()
    container.pos.scan(container.actor, cart, barcode, Quantity("1"))
    sale = container.sales.post_sale(
        container.actor, cart, payment_type="cash", tendered=Money("50")
    )
    sales_after = sale_count()

    container.logout()
    logout_ok = container.actor is None
    container.close()

    print(
        json.dumps(
            {
                "schema": "pharmadesk.acceptance/1",
                "app_version": APP_VERSION,
                "frozen": bool(getattr(sys, "frozen", False)),
                "executable": sys.executable,
                "production_root": str(root),
                "database": str(paths.data / "pharmadesk.db"),
                "first_run": first_run,
                "rtl": rtl,
                "login_ok": login_ok,
                "logout_ok": logout_ok,
                "sale_id": sale.sale_id,
                "sales_before": sales_before,
                "sales_after": sales_after,
                "screenshot": str(screenshot),
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
