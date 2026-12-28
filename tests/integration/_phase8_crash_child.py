"""Child process used by Phase 8 failure-recovery tests.

The process opens the isolated workspace, attaches a SQLite statement hook and
executes one real service transaction.  When the hook sees the requested
statement it terminates the process immediately with :func:`os._exit`, which
models a power cut: no ``COMMIT``, no Python cleanup, no flush of application
state.  The parent test then re-opens the database and proves the whole
transaction rolled back.

Usage:
    python _phase8_crash_child.py <workspace-root> <sale|purchase|payment> <marker> [key]
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from sqlalchemy import event, func, select

from pharmadesk.application.dto import PurchaseLineInput
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.bootstrap.paths import WorkspacePaths
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.infrastructure.persistence.models import Product, Supplier

CRASH_EXIT_CODE = 77


def main() -> int:
    if len(sys.argv) not in (4, 5):
        return 64
    root = Path(sys.argv[1])
    operation = sys.argv[2]
    marker = sys.argv[3].upper()
    idempotency_key = sys.argv[4] if len(sys.argv) == 5 else None

    paths = WorkspacePaths.development(root)
    app = AppContainer.create(paths)
    try:
        actor = app.auth.authenticate("admin", "StrongPass1")

        def _crash_hook(
            _conn: object,
            _cursor: object,
            statement: str,
            _parameters: object,
            _context: object,
            _executemany: object,
        ) -> None:
            if marker in statement.upper():
                os._exit(CRASH_EXIT_CODE)

        event.listen(app.db.engine, "before_cursor_execute", _crash_hook)

        if operation == "sale":
            with app.db.read() as session:
                product_id = int(session.scalar(select(func.min(Product.id))) or 0)
            detail = app.catalog.get_product(product_id, actor=actor)
            barcode = next(
                unit.barcodes[0] for unit in detail.units if unit.barcodes and unit.is_default_sale
            )
            cart = app.pos.new_cart()
            app.pos.scan(actor, cart, barcode, Quantity("1"))
            app.sales.post_sale(actor, cart, payment_type="cash", tendered=Money("1000"))
        elif operation == "purchase":
            with app.db.read() as session:
                product_id = int(session.scalar(select(func.min(Product.id))) or 0)
                supplier_id = int(session.scalar(select(func.min(Supplier.id))) or 0)
            detail = app.catalog.get_product(product_id, actor=actor)
            unit = next(unit for unit in detail.units if unit.is_default_purchase)
            app.purchasing.create_purchase(
                actor,
                supplier_id=supplier_id,
                invoice_date=app.clock.today(),
                supplier_invoice_no="CRASH-PUR-1",
                items=[
                    PurchaseLineInput(
                        product_id=product_id,
                        unit_id=unit.id,
                        qty_units=Quantity("5"),
                        unit_cost=Money("10.00"),
                        batch_no="CRASH-BATCH",
                        expiry_date="2031-12-31",
                    )
                ],
                idempotency_key=idempotency_key,
            )
        elif operation == "payment":
            with app.db.read() as session:
                supplier_id = int(session.scalar(select(func.min(Supplier.id))) or 0)
            app.purchasing.pay_supplier(
                actor,
                supplier_id=supplier_id,
                amount=Money("10.00"),
                method="cash",
                idempotency_key="phase8-crash-payment",
            )
        else:
            return 64
        return 0
    finally:
        app.close()


if __name__ == "__main__":
    raise SystemExit(main())
