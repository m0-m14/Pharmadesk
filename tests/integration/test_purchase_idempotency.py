"""Purchase idempotency: one request key, one invoice, one set of side effects.

A repeated attempt with the same key must return the original invoice and must
not add a second invoice, purchase line, batch, stock movement, supplier ledger
entry, supplier payment/allocation, cash movement or audit row.  A different key
is a different request and must work normally.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import date
from pathlib import Path

import pytest
from PySide6.QtWidgets import QDialog
from sqlalchemy import text
from tests.support import add_product, add_supplier, make_ean13, open_shift

from pharmadesk.application.dto import PurchaseLineInput
from pharmadesk.application.errors import ConflictError, ValidationError
from pharmadesk.application.permissions import Actor
from pharmadesk.application.purchasing_service import (
    LEGACY_PURCHASE_ATTEMPT_KEY,
    PURCHASE_ATTEMPT_PREFIX,
    PurchasingService,
    purchase_request_fingerprint,
)
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.bootstrap.paths import WorkspacePaths
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.infrastructure.persistence.models import AppMeta
from pharmadesk.infrastructure.persistence.session import Database, local_today_iso
from pharmadesk.ui.pages.purchases import NewPurchaseDialog

BUSINESS_TABLES = (
    "purchase_invoices",
    "purchase_items",
    "batches",
    "stock_movements",
    "supplier_ledger",
    "supplier_payments",
    "supplier_payment_allocations",
    "cash_movements",
    "audit_log",
)


def _app(container: object) -> AppContainer:
    assert isinstance(container, AppContainer)
    return container


def _actor(admin: object) -> Actor:
    assert isinstance(admin, Actor)
    return admin


def _database_path(workspace: WorkspacePaths) -> Path:
    return workspace.data / "pharmadesk.db"


def _counts(path: Path) -> dict[str, int]:
    connection = sqlite3.connect(str(path))
    try:
        return {
            table: int(connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
            for table in BUSINESS_TABLES
        }
    finally:
        connection.close()


def _attempt_record(path: Path, fingerprint: str) -> dict[str, object] | None:
    """Read the per-fingerprint attempt row straight from ``app_meta``."""
    connection = sqlite3.connect(str(path))
    try:
        row = connection.execute(
            "SELECT value FROM app_meta WHERE key = ?",
            (f"{PURCHASE_ATTEMPT_PREFIX}{fingerprint}",),
        ).fetchone()
    finally:
        connection.close()
    return json.loads(row[0]) if row is not None else None


def _meta_row(path: Path, key: str) -> dict[str, object] | None:
    connection = sqlite3.connect(str(path))
    try:
        row = connection.execute("SELECT value FROM app_meta WHERE key = ?", (key,)).fetchone()
    finally:
        connection.close()
    return json.loads(row[0]) if row is not None else None


def _purchase_line(app: AppContainer, actor: Actor, product_id: int) -> PurchaseLineInput:
    detail = app.catalog.get_product(product_id, actor=actor)
    unit = next(unit for unit in detail.units if unit.is_default_purchase)
    return PurchaseLineInput(
        product_id=product_id,
        unit_id=unit.id,
        qty_units=Quantity("5"),
        unit_cost=Money("10.00"),
        batch_no="IDEM-BATCH",
        expiry_date="2031-12-31",
    )


def _supplier_balance(app: AppContainer, actor: Actor, supplier_id: int) -> Money:
    return next(
        row.balance for row in app.purchasing.list_suppliers(actor=actor) if row.id == supplier_id
    )


def _purchase_request(
    app: AppContainer,
    actor: Actor,
    supplier_id: int,
    product_id: int,
    *,
    qty: str = "5",
    batch_no: str = "IDEM-BATCH",
    supplier_invoice_no: str = "",
) -> tuple[str, dict[str, object]]:
    """Build the fingerprint and the matching ``create_purchase`` arguments."""
    template = _purchase_line(app, actor, product_id)
    line = PurchaseLineInput(
        product_id=product_id,
        unit_id=template.unit_id,
        qty_units=Quantity(qty),
        unit_cost=template.unit_cost,
        batch_no=batch_no,
        expiry_date=template.expiry_date,
    )
    invoice_date = local_today_iso(app.clock)
    fingerprint = purchase_request_fingerprint(
        supplier_id=supplier_id,
        invoice_date=invoice_date,
        items=[line],
        supplier_invoice_no=supplier_invoice_no,
    )
    kwargs: dict[str, object] = {
        "supplier_id": supplier_id,
        "invoice_date": invoice_date,
        "items": [line],
        "supplier_invoice_no": supplier_invoice_no,
    }
    return fingerprint, kwargs


def _fill_purchase_dialog(
    qtbot: object,
    app: AppContainer,
    actor: Actor,
    supplier_id: int,
    product_id: int,
    *,
    supplier_invoice_no: str = "",
) -> NewPurchaseDialog:
    dialog = NewPurchaseDialog(app)
    qtbot.addWidget(dialog)  # type: ignore[attr-defined]
    index = dialog.supplier.findData(supplier_id)
    assert index >= 0
    dialog.supplier.setCurrentIndex(index)
    dialog.lines.append((_purchase_line(app, actor, product_id), "صنف", "وحدة"))
    dialog.supplier_invoice.setText(supplier_invoice_no)
    return dialog


def _dialog_request(
    dialog: NewPurchaseDialog,
) -> tuple[str, dict[str, object]]:
    """Mirror exactly what ``NewPurchaseDialog.on_accept`` sends to the service."""
    items = [line for line, _, _ in dialog.lines]
    invoice_date = dialog.invoice_date.iso()
    due_date = dialog.due_date.iso() if dialog.due_enabled.isChecked() else None
    payment_method = str(dialog.payment_method.currentData())
    fingerprint = purchase_request_fingerprint(
        supplier_id=int(dialog.supplier.currentData()),
        invoice_date=invoice_date,
        items=items,
        discount_total=dialog.discount.money(),
        supplier_invoice_no=dialog.supplier_invoice.text(),
        notes=dialog.notes.text(),
        auto_post=dialog.auto_post.isChecked(),
        due_date=due_date,
        paid_at_purchase=dialog.paid_at_purchase.money(),
        payment_method=payment_method,
        payment_reference=dialog.payment_reference.text(),
    )
    kwargs: dict[str, object] = {
        "supplier_id": int(dialog.supplier.currentData()),
        "invoice_date": invoice_date,
        "items": items,
        "discount_total": dialog.discount.money(),
        "supplier_invoice_no": dialog.supplier_invoice.text(),
        "notes": dialog.notes.text(),
        "auto_post": dialog.auto_post.isChecked(),
        "due_date": due_date,
        "paid_at_purchase": dialog.paid_at_purchase.money(),
        "payment_method": payment_method,
        "payment_reference": dialog.payment_reference.text(),
    }
    return fingerprint, kwargs


def test_same_key_posts_exactly_once_with_no_repeated_side_effects(
    container: object, admin: object, workspace: object
) -> None:
    assert isinstance(workspace, WorkspacePaths)
    app = _app(container)
    owner = _actor(admin)
    supplier_id = add_supplier(app, owner, name="مورد منع التكرار")
    product_id = add_product(app, owner, barcode=make_ean13("628000000201"))
    shift_id = open_shift(app, owner)
    path = _database_path(workspace)
    line = _purchase_line(app, owner, product_id)
    before = _counts(path)
    cash_before = app.sales.expected_cash_for_shift(shift_id, actor=owner)

    kwargs = {
        "supplier_id": supplier_id,
        "invoice_date": local_today_iso(app.clock),
        "items": [line],
        "paid_at_purchase": Money("4.00"),
        "payment_method": "cash",
        "idempotency_key": "retry-purchase-key-1",
    }
    first = app.purchasing.create_purchase(owner, **kwargs)
    after_first = _counts(path)
    second = app.purchasing.create_purchase(owner, **kwargs)
    after_second = _counts(path)

    assert first == second
    assert after_first == after_second
    # Receiving the invoice and the paid-at-purchase deposit each write one
    # supplier ledger entry and one audit row; everything else is a single row.
    assert after_second["purchase_invoices"] == before["purchase_invoices"] + 1
    assert after_second["purchase_items"] == before["purchase_items"] + 1
    assert after_second["batches"] == before["batches"] + 1
    assert after_second["stock_movements"] == before["stock_movements"] + 1
    assert after_second["supplier_ledger"] == before["supplier_ledger"] + 2
    assert after_second["supplier_payments"] == before["supplier_payments"] + 1
    assert (
        after_second["supplier_payment_allocations"] == before["supplier_payment_allocations"] + 1
    )
    assert after_second["cash_movements"] == before["cash_movements"] + 1
    assert after_second["audit_log"] == before["audit_log"] + 3
    assert _supplier_balance(app, owner, supplier_id) == Money("46.00")
    assert app.sales.expected_cash_for_shift(shift_id, actor=owner) == cash_before - Money("4.00")
    with app.db.read() as session:
        key = session.execute(
            text("SELECT idempotency_key FROM purchase_invoices WHERE id = :id"),
            {"id": first},
        ).scalar()
    assert key == "retry-purchase-key-1"


def test_different_keys_create_independent_invoices(
    container: object, admin: object, workspace: object
) -> None:
    assert isinstance(workspace, WorkspacePaths)
    app = _app(container)
    owner = _actor(admin)
    supplier_id = add_supplier(app, owner, name="مورد مفتاحين")
    product_id = add_product(app, owner, barcode=make_ean13("628000000202"))
    path = _database_path(workspace)
    line = _purchase_line(app, owner, product_id)
    before = _counts(path)

    first = app.purchasing.create_purchase(
        owner,
        supplier_id=supplier_id,
        invoice_date=local_today_iso(app.clock),
        items=[line],
        idempotency_key="distinct-key-a",
    )
    second = app.purchasing.create_purchase(
        owner,
        supplier_id=supplier_id,
        invoice_date=local_today_iso(app.clock),
        items=[line],
        idempotency_key="distinct-key-b",
    )
    after = _counts(path)

    assert first != second
    assert after["purchase_invoices"] == before["purchase_invoices"] + 2
    assert after["purchase_items"] == before["purchase_items"] + 2
    assert after["stock_movements"] == before["stock_movements"] + 2


def test_missing_key_keeps_the_previous_behaviour(
    container: object, admin: object, workspace: object
) -> None:
    assert isinstance(workspace, WorkspacePaths)
    app = _app(container)
    owner = _actor(admin)
    supplier_id = add_supplier(app, owner, name="مورد بلا مفتاح")
    product_id = add_product(app, owner, barcode=make_ean13("628000000203"))
    path = _database_path(workspace)
    line = _purchase_line(app, owner, product_id)
    before = _counts(path)

    first = app.purchasing.create_purchase(
        owner,
        supplier_id=supplier_id,
        invoice_date=local_today_iso(app.clock),
        items=[line],
    )
    second = app.purchasing.create_purchase(
        owner,
        supplier_id=supplier_id,
        invoice_date=local_today_iso(app.clock),
        items=[line],
    )
    after = _counts(path)

    assert first != second
    assert after["purchase_invoices"] == before["purchase_invoices"] + 2


def test_replaying_a_key_returns_the_existing_draft_without_posting(
    container: object, admin: object, workspace: object
) -> None:
    assert isinstance(workspace, WorkspacePaths)
    app = _app(container)
    owner = _actor(admin)
    supplier_id = add_supplier(app, owner, name="مورد مسودة")
    product_id = add_product(app, owner, barcode=make_ean13("628000000204"))
    path = _database_path(workspace)
    line = _purchase_line(app, owner, product_id)
    before = _counts(path)

    kwargs = {
        "supplier_id": supplier_id,
        "invoice_date": local_today_iso(app.clock),
        "items": [line],
        "auto_post": False,
        "idempotency_key": "draft-key",
    }
    first = app.purchasing.create_purchase(owner, **kwargs)
    second = app.purchasing.create_purchase(owner, **kwargs)

    assert first == second
    assert _counts(path) == before | {
        "purchase_invoices": before["purchase_invoices"] + 1,
        "purchase_items": before["purchase_items"] + 1,
        "audit_log": before["audit_log"] + 1,
    }
    detail = app.purchasing.get_invoice(first, actor=owner)
    assert detail.status == "draft"


def test_same_key_with_a_different_payload_is_rejected_without_writes(
    container: object, admin: object, workspace: object
) -> None:
    assert isinstance(workspace, WorkspacePaths)
    app = _app(container)
    owner = _actor(admin)
    supplier_id = add_supplier(app, owner, name="مورد حمولة مختلفة")
    product_id = add_product(app, owner, barcode=make_ean13("628000000205"))
    path = _database_path(workspace)
    line = _purchase_line(app, owner, product_id)
    before = _counts(path)

    first = app.purchasing.create_purchase(
        owner,
        supplier_id=supplier_id,
        invoice_date=local_today_iso(app.clock),
        items=[line],
        idempotency_key="payload-key",
    )
    after_first = _counts(path)
    changed = PurchaseLineInput(
        product_id=line.product_id,
        unit_id=line.unit_id,
        qty_units=Quantity("99"),
        unit_cost=line.unit_cost,
        batch_no="OTHER-BATCH",
        expiry_date=line.expiry_date,
    )
    with pytest.raises(ConflictError, match="بيانات مختلفة"):
        app.purchasing.create_purchase(
            owner,
            supplier_id=supplier_id,
            invoice_date=local_today_iso(app.clock),
            items=[changed],
            idempotency_key="payload-key",
        )
    after_conflict = _counts(path)

    # The conflict is detected before any write: nothing new, nothing altered.
    assert after_conflict == after_first
    assert after_first["purchase_invoices"] == before["purchase_invoices"] + 1
    detail = app.purchasing.get_invoice(first, actor=owner)
    assert detail.lines[0].qty_base == Quantity("5")


def test_key_longer_than_the_column_is_rejected(
    container: object, admin: object, workspace: object
) -> None:
    assert isinstance(workspace, WorkspacePaths)
    app = _app(container)
    owner = _actor(admin)
    supplier_id = add_supplier(app, owner, name="مورد مفتاح طويل")
    product_id = add_product(app, owner, barcode=make_ean13("628000000206"))
    line = _purchase_line(app, owner, product_id)

    with pytest.raises(ValidationError):
        app.purchasing.create_purchase(
            owner,
            supplier_id=supplier_id,
            invoice_date=local_today_iso(app.clock),
            items=[line],
            idempotency_key="x" * 121,
        )


def test_concurrent_requests_with_the_same_key_create_one_invoice(
    container: object, admin: object, workspace: object
) -> None:
    assert isinstance(workspace, WorkspacePaths)
    app = _app(container)
    owner = _actor(admin)
    supplier_id = add_supplier(app, owner, name="مورد تزامن")
    product_id = add_product(app, owner, barcode=make_ean13("628000000207"))
    path = _database_path(workspace)
    line = _purchase_line(app, owner, product_id)
    before = _counts(path)

    workers = 6
    barrier = threading.Barrier(workers)
    ids: list[int] = []
    errors: list[str] = []
    lock = threading.Lock()

    def _worker() -> None:
        db = Database(path)
        try:
            service = PurchasingService(db)
            barrier.wait()
            invoice_id = service.create_purchase(
                owner,
                supplier_id=supplier_id,
                invoice_date=local_today_iso(db.clock),
                items=[line],
                idempotency_key="shared-concurrent-key",
            )
        except BaseException as exc:
            with lock:
                errors.append(repr(exc))
        else:
            with lock:
                ids.append(invoice_id)
        finally:
            db.close()

    threads = [threading.Thread(target=_worker) for _ in range(workers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    assert len(ids) == workers
    assert len(set(ids)) == 1
    after = _counts(path)
    assert after == before | {
        "purchase_invoices": before["purchase_invoices"] + 1,
        "purchase_items": before["purchase_items"] + 1,
        "batches": before["batches"] + 1,
        "stock_movements": before["stock_movements"] + 1,
        "supplier_ledger": before["supplier_ledger"] + 1,
        "audit_log": before["audit_log"] + 2,
    }


def test_concurrent_requests_with_distinct_keys_all_succeed(
    container: object, admin: object, workspace: object
) -> None:
    assert isinstance(workspace, WorkspacePaths)
    app = _app(container)
    owner = _actor(admin)
    supplier_id = add_supplier(app, owner, name="مورد تزامن مفاتيح")
    product_id = add_product(app, owner, barcode=make_ean13("628000000208"))
    path = _database_path(workspace)
    line = _purchase_line(app, owner, product_id)
    before = _counts(path)

    workers = 4
    barrier = threading.Barrier(workers)
    ids: list[int] = []
    errors: list[str] = []
    lock = threading.Lock()

    def _worker(index: int) -> None:
        db = Database(path)
        try:
            service = PurchasingService(db)
            barrier.wait()
            invoice_id = service.create_purchase(
                owner,
                supplier_id=supplier_id,
                invoice_date=local_today_iso(db.clock),
                items=[line],
                idempotency_key=f"distinct-concurrent-{index}",
            )
        except BaseException as exc:
            with lock:
                errors.append(repr(exc))
        else:
            with lock:
                ids.append(invoice_id)
        finally:
            db.close()

    threads = [threading.Thread(target=_worker, args=(index,)) for index in range(workers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    assert len(set(ids)) == workers
    after = _counts(path)
    assert after["purchase_invoices"] == before["purchase_invoices"] + workers
    assert after["stock_movements"] == before["stock_movements"] + workers
    assert after["supplier_ledger"] == before["supplier_ledger"] + workers


def test_database_constraint_rejects_a_duplicate_key(
    container: object, admin: object, workspace: object
) -> None:
    """The uniqueness guard exists in SQLite itself, not only in the service."""
    assert isinstance(workspace, WorkspacePaths)
    app = _app(container)
    owner = _actor(admin)
    supplier_id = add_supplier(app, owner, name="مورد قيد قاعدة البيانات")
    product_id = add_product(app, owner, barcode=make_ean13("628000000209"))
    path = _database_path(workspace)
    line = _purchase_line(app, owner, product_id)
    invoice_id = app.purchasing.create_purchase(
        owner,
        supplier_id=supplier_id,
        invoice_date=local_today_iso(app.clock),
        items=[line],
        idempotency_key="db-constraint-key",
    )

    connection = sqlite3.connect(str(path))
    try:
        definition = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'index' "
            "AND name = 'ux_purchase_invoices_idempotency'"
        ).fetchone()
        assert definition is not None
        assert "WHERE idempotency_key IS NOT NULL" in str(definition[0])
        with pytest.raises(sqlite3.IntegrityError, match="idempotency_key"):
            connection.execute(
                "INSERT INTO purchase_invoices ("
                "uid, doc_no, supplier_id, supplier_invoice_no, idempotency_key, "
                "invoice_date, due_date, subtotal, discount_total, tax_total, total, "
                "paid_total, paid_at_purchase, paid_at_purchase_method, "
                "paid_at_purchase_reference, status, posted_by, posted_at, notes, created_at"
                ") SELECT 'duplicate-uid', 'PUR-DUP', supplier_id, supplier_invoice_no, "
                "idempotency_key, invoice_date, due_date, subtotal, discount_total, tax_total, "
                "total, paid_total, paid_at_purchase, paid_at_purchase_method, "
                "paid_at_purchase_reference, status, posted_by, posted_at, notes, created_at "
                "FROM purchase_invoices WHERE id = ?",
                (invoice_id,),
            )
    finally:
        connection.close()


def test_attempts_are_independent_per_fingerprint(container: object, admin: object) -> None:
    app = _app(container)
    owner = _actor(admin)
    supplier_id = add_supplier(app, owner, name="مورد بصمة معلقة")
    product_id = add_product(app, owner, barcode=make_ean13("628000000210"))
    fingerprint, _ = _purchase_request(app, owner, supplier_id, product_id)
    other_fingerprint, _ = _purchase_request(app, owner, supplier_id, product_id, qty="7")

    first = app.purchasing.claim_purchase_idempotency(fingerprint)
    assert app.purchasing.claim_purchase_idempotency(fingerprint).key == first.key

    # A different payload gets its own record and never inherits the first key.
    second = app.purchasing.claim_purchase_idempotency(other_fingerprint)
    assert second.key != first.key
    # Returning to the first payload finds its own untouched record again; the
    # second claim did not replace or erase it.
    assert app.purchasing.claim_purchase_idempotency(fingerprint).key == first.key
    assert app.purchasing.claim_purchase_idempotency(other_fingerprint).key == second.key


def test_acknowledging_the_result_starts_a_fresh_attempt(container: object, admin: object) -> None:
    app = _app(container)
    owner = _actor(admin)
    supplier_id = add_supplier(app, owner, name="مورد إقرار النتيجة")
    product_id = add_product(app, owner, barcode=make_ean13("628000000211"))
    fingerprint, kwargs = _purchase_request(app, owner, supplier_id, product_id)

    first_claim = app.purchasing.claim_purchase_idempotency(fingerprint)
    invoice_id = app.purchasing.create_purchase(owner, idempotency_key=first_claim.key, **kwargs)
    app.purchasing.acknowledge_purchase_result(fingerprint, first_claim.key, invoice_id)

    second_claim = app.purchasing.claim_purchase_idempotency(fingerprint)
    assert second_claim.key != first_claim.key
    assert second_claim.invoice_id is None

    # Acknowledging an older key must never erase the newer attempt.
    app.purchasing.acknowledge_purchase_result(fingerprint, first_claim.key, invoice_id)
    assert app.purchasing.claim_purchase_idempotency(fingerprint).key == second_claim.key


def test_start_new_purchase_is_explicit_and_scoped(container: object, admin: object) -> None:
    app = _app(container)
    owner = _actor(admin)
    supplier_id = add_supplier(app, owner, name="مورد عملية جديدة")
    product_id = add_product(app, owner, barcode=make_ean13("628000000215"))
    fingerprint, kwargs = _purchase_request(app, owner, supplier_id, product_id)
    other_fingerprint, _ = _purchase_request(app, owner, supplier_id, product_id, qty="7")

    other_claim = app.purchasing.claim_purchase_idempotency(other_fingerprint)
    claim = app.purchasing.claim_purchase_idempotency(fingerprint)
    invoice_id = app.purchasing.create_purchase(owner, idempotency_key=claim.key, **kwargs)

    # Another payload has its own record and must not delete a result that does
    # not belong to it (and a different window cannot acknowledge it either).
    app.purchasing.start_new_purchase(other_fingerprint)
    assert app.purchasing.claim_purchase_idempotency(fingerprint).invoice_id == invoice_id
    assert app.purchasing.claim_purchase_idempotency(other_fingerprint).key == other_claim.key
    app.purchasing.acknowledge_purchase_result(other_fingerprint, claim.key, invoice_id)
    assert app.purchasing.claim_purchase_idempotency(fingerprint).invoice_id == invoice_id
    assert app.purchasing.claim_purchase_idempotency(other_fingerprint).key == other_claim.key

    # The explicit new operation discards the recovered result and starts over,
    # without reusing the old key or touching the other payload.
    app.purchasing.start_new_purchase(fingerprint)
    fresh = app.purchasing.claim_purchase_idempotency(fingerprint)
    assert fresh.key != claim.key
    assert fresh.invoice_id is None
    assert app.purchasing.claim_purchase_idempotency(other_fingerprint).key == other_claim.key


def test_fingerprint_is_stable_across_format_only_differences(
    container: object, admin: object
) -> None:
    app = _app(container)
    owner = _actor(admin)
    supplier_id = add_supplier(app, owner, name="مورد تطبيع")
    product_id = add_product(app, owner, barcode=make_ean13("628000000212"))
    line = _purchase_line(app, owner, product_id)
    reformatted = PurchaseLineInput(
        product_id=line.product_id,
        unit_id=line.unit_id,
        qty_units=Quantity("5.000"),
        unit_cost=Money("10"),
        batch_no="  IDEM-BATCH  ",
        expiry_date=date(2031, 12, 31),
    )

    first = purchase_request_fingerprint(
        supplier_id=supplier_id,
        invoice_date=date(2031, 1, 1),
        items=[line],
        supplier_invoice_no=" INV-1 ",
        notes="  ملاحظة  ",
        payment_reference="  REF-1  ",
    )
    second = purchase_request_fingerprint(
        supplier_id=supplier_id,
        invoice_date="2031-01-01",
        items=[reformatted],
        supplier_invoice_no="INV-1",
        notes="ملاحظة",
        payment_reference="REF-1",
    )
    assert first == second

    # Payment method is irrelevant when nothing is paid at purchase...
    assert purchase_request_fingerprint(
        supplier_id=supplier_id, invoice_date="2031-01-01", items=[line], payment_method="cash"
    ) == purchase_request_fingerprint(
        supplier_id=supplier_id, invoice_date="2031-01-01", items=[line], payment_method="card"
    )
    # ...and decisive when it is.
    assert purchase_request_fingerprint(
        supplier_id=supplier_id,
        invoice_date="2031-01-01",
        items=[line],
        paid_at_purchase=Money("1.00"),
        payment_method="cash",
    ) != purchase_request_fingerprint(
        supplier_id=supplier_id,
        invoice_date="2031-01-01",
        items=[line],
        paid_at_purchase=Money("1.00"),
        payment_method="card",
    )


def test_committed_purchase_survives_a_restart_and_recovers_its_result(
    container: object, admin: object, workspace: object
) -> None:
    """COMMIT succeeded, the process died before the user saw the result.

    The completed attempt is written inside the invoice transaction, so after a
    restart the claim hands back the committed invoice instead of a new key.
    """
    assert isinstance(workspace, WorkspacePaths)
    app = _app(container)
    owner = _actor(admin)
    supplier_id = add_supplier(app, owner, name="مورد إعادة التشغيل")
    product_id = add_product(app, owner, barcode=make_ean13("628000000213"))
    path = _database_path(workspace)
    fingerprint, kwargs = _purchase_request(app, owner, supplier_id, product_id)

    claim = app.purchasing.claim_purchase_idempotency(fingerprint)
    first = app.purchasing.create_purchase(owner, idempotency_key=claim.key, **kwargs)
    after_commit = _counts(path)
    with app.db.read() as session:
        record = session.get(AppMeta, f"{PURCHASE_ATTEMPT_PREFIX}{fingerprint}")
        assert record is not None
        stored = json.loads(record.value)
    assert stored["state"] == "completed"
    assert stored["key"] == claim.key
    assert stored["invoice_id"] == first

    restarted = AppContainer.create(workspace)
    try:
        restarted.login("admin", "StrongPass1")
        # Signing in writes its own audit row; take the baseline after it.
        after_restart = _counts(path)
        recovered = restarted.purchasing.claim_purchase_idempotency(fingerprint)
        after_claim = _counts(path)
    finally:
        restarted.close()

    assert recovered.key == claim.key
    assert recovered.invoice_id == first
    assert recovered.doc_no
    assert after_claim == after_restart
    assert after_claim["purchase_invoices"] == after_commit["purchase_invoices"]
    assert after_claim["stock_movements"] == after_commit["stock_movements"]


def test_ui_recovers_a_committed_result_after_restart_and_starts_explicitly_anew(
    qtbot: object, container: object, admin: object, workspace: object, monkeypatch: object
) -> None:
    """The dialog recovers the committed invoice, or starts anew on request."""
    assert isinstance(workspace, WorkspacePaths)
    app = _app(container)
    owner = _actor(admin)
    supplier_id = add_supplier(app, owner, name="مورد واجهة الاستعادة")
    product_id = add_product(app, owner, barcode=make_ean13("628000000214"))
    path = _database_path(workspace)
    before = _counts(path)

    first_dialog = _fill_purchase_dialog(
        qtbot, app, owner, supplier_id, product_id, supplier_invoice_no="UI-1"
    )
    fingerprint, kwargs = _dialog_request(first_dialog)
    claim = app.purchasing.claim_purchase_idempotency(fingerprint)
    committed = app.purchasing.create_purchase(owner, idempotency_key=claim.key, **kwargs)
    # The result was committed but never shown: the process dies here.
    first_dialog.reject()

    restarted = AppContainer.create(workspace)
    try:
        new_owner = restarted.login("admin", "StrongPass1")
        after_login = _counts(path)

        monkeypatch.setattr(  # type: ignore[attr-defined]
            "pharmadesk.ui.pages.purchases.confirm", lambda *args, **kwargs: True
        )
        retry = _fill_purchase_dialog(
            qtbot, restarted, new_owner, supplier_id, product_id, supplier_invoice_no="UI-1"
        )
        retry.on_accept()

        assert retry.saved is True
        assert retry.recovered_invoice_id == committed
        assert retry.saved_key == claim.key
        assert retry.result() == QDialog.DialogCode.Accepted
        assert _counts(path) == after_login

        # The explicit answer "start a new purchase" clears the recovered
        # result and writes a genuinely new invoice.
        monkeypatch.setattr(  # type: ignore[attr-defined]
            "pharmadesk.ui.pages.purchases.confirm", lambda *args, **kwargs: False
        )
        fresh = _fill_purchase_dialog(
            qtbot, restarted, new_owner, supplier_id, product_id, supplier_invoice_no="UI-1"
        )
        fresh.on_accept()

        assert fresh.saved is True
        assert fresh.recovered_invoice_id is None
        assert _counts(path)["purchase_invoices"] == after_login["purchase_invoices"] + 1
    finally:
        restarted.close()

    after = _counts(path)
    assert after["purchase_invoices"] == before["purchase_invoices"] + 2
    detail = app.purchasing.get_invoice(committed, actor=owner)
    assert detail.lines[0].qty_base == Quantity("5")


def test_concurrent_claims_share_one_key_and_one_completed_result(
    container: object, admin: object, workspace: object
) -> None:
    """Two windows claiming the same request must agree on one key and one row.

    A single window is modal, but a second app instance may run the same
    request.  ``claim`` takes the write lock, so the pending record is created
    once and every window receives the same key.
    """
    assert isinstance(workspace, WorkspacePaths)
    app = _app(container)
    owner = _actor(admin)
    supplier_id = add_supplier(app, owner, name="مورد تزامن الحجز")
    product_id = add_product(app, owner, barcode=make_ean13("628000000216"))
    path = _database_path(workspace)
    fingerprint, kwargs = _purchase_request(app, owner, supplier_id, product_id)

    workers = 4
    barrier = threading.Barrier(workers)
    keys: list[str] = []
    errors: list[str] = []
    lock = threading.Lock()

    def _worker() -> None:
        db = Database(path)
        try:
            service = PurchasingService(db)
            barrier.wait()
            claim = service.claim_purchase_idempotency(fingerprint)
        except BaseException as exc:
            with lock:
                errors.append(repr(exc))
        else:
            with lock:
                keys.append(claim.key)
        finally:
            db.close()

    threads = [threading.Thread(target=_worker) for _ in range(workers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    assert len(keys) == workers
    assert len(set(keys)) == 1
    shared_key = keys[0]

    invoice_id = app.purchasing.create_purchase(owner, idempotency_key=shared_key, **kwargs)
    recovered = app.purchasing.claim_purchase_idempotency(fingerprint)
    assert recovered.key == shared_key
    assert recovered.invoice_id == invoice_id
    # The other window's save resolves to the committed invoice, not a new one.
    assert app.purchasing.create_purchase(owner, idempotency_key=shared_key, **kwargs) == invoice_id


def test_two_instances_different_purchases_keep_results_and_side_effects(
    container: object, admin: object, workspace: object
) -> None:
    """Two app instances interleave the exact order of the concurrency review.

    A and B claim different payloads before either commits.  Each fingerprint
    owns its own ``app_meta`` row, so committing or acknowledging A can never
    replace, erase or reuse B's attempt (and vice versa).
    """
    assert isinstance(workspace, WorkspacePaths)
    app = _app(container)
    owner = _actor(admin)
    supplier_a = add_supplier(app, owner, name="مورد التزامن أ")
    supplier_b = add_supplier(app, owner, name="مورد التزامن ب")
    product_a = add_product(app, owner, barcode=make_ean13("628000000217"))
    product_b = add_product(app, owner, barcode=make_ean13("628000000218"))
    path = _database_path(workspace)

    second = AppContainer.create(workspace)
    try:
        actor_b = second.login("admin", "StrongPass1")
        # Logins write audit rows; take the baseline after both are connected.
        before = _counts(path)
        fingerprint_a, kwargs_a = _purchase_request(
            app,
            owner,
            supplier_a,
            product_a,
            qty="3",
            batch_no="CONC-A",
            supplier_invoice_no="A-1",
        )
        fingerprint_b, kwargs_b = _purchase_request(
            second,
            actor_b,
            supplier_b,
            product_b,
            qty="7",
            batch_no="CONC-B",
            supplier_invoice_no="B-1",
        )
        assert fingerprint_a != fingerprint_b

        # 1-2: both windows reserve their own distinct attempt.
        claim_a = app.purchasing.claim_purchase_idempotency(fingerprint_a)
        claim_b = second.purchasing.claim_purchase_idempotency(fingerprint_b)
        assert claim_a.key != claim_b.key
        assert claim_a.invoice_id is None
        assert claim_b.invoice_id is None

        # 3-4: A commits, then B commits.
        invoice_a = app.purchasing.create_purchase(owner, idempotency_key=claim_a.key, **kwargs_a)
        invoice_b = second.purchasing.create_purchase(
            actor_b, idempotency_key=claim_b.key, **kwargs_b
        )
        after_commits = _counts(path)

        assert invoice_a != invoice_b
        assert after_commits["purchase_invoices"] == before["purchase_invoices"] + 2
        assert after_commits["purchase_items"] == before["purchase_items"] + 2
        assert after_commits["batches"] == before["batches"] + 2
        assert after_commits["stock_movements"] == before["stock_movements"] + 2
        assert after_commits["supplier_ledger"] == before["supplier_ledger"] + 2
        assert after_commits["supplier_payments"] == before["supplier_payments"]
        assert (
            after_commits["supplier_payment_allocations"] == before["supplier_payment_allocations"]
        )
        assert after_commits["cash_movements"] == before["cash_movements"]
        assert after_commits["audit_log"] == before["audit_log"] + 4

        detail_a = app.purchasing.get_invoice(invoice_a, actor=owner)
        detail_b = second.purchasing.get_invoice(invoice_b, actor=actor_b)
        assert detail_a.supplier_id == supplier_a
        assert detail_b.supplier_id == supplier_b
        assert detail_a.lines[0].qty_base == Quantity("3")
        assert detail_b.lines[0].qty_base == Quantity("7")
        assert _supplier_balance(app, owner, supplier_a) == Money("30.00")
        assert _supplier_balance(second, actor_b, supplier_b) == Money("70.00")

        with app.db.read() as session:
            stored_keys = dict(
                session.execute(
                    text("SELECT id, idempotency_key FROM purchase_invoices WHERE id IN (:a, :b)"),
                    {"a": invoice_a, "b": invoice_b},
                ).all()
            )
        assert stored_keys[invoice_a] == claim_a.key
        assert stored_keys[invoice_b] == claim_b.key

        # Both attempts reached ``completed`` independently: neither commit
        # updated or replaced the other window's row.
        record_a = _attempt_record(path, fingerprint_a)
        record_b = _attempt_record(path, fingerprint_b)
        assert record_a is not None and record_a["state"] == "completed"
        assert record_a["key"] == claim_a.key and record_a["invoice_id"] == invoice_a
        assert record_b is not None and record_b["state"] == "completed"
        assert record_b["key"] == claim_b.key and record_b["invoice_id"] == invoice_b

        # 5: A acknowledges its own result; B's record must stay untouched.
        app.purchasing.acknowledge_purchase_result(fingerprint_a, claim_a.key, invoice_a)
        assert _attempt_record(path, fingerprint_a) is None
        still_b = second.purchasing.claim_purchase_idempotency(fingerprint_b)
        assert still_b.key == claim_b.key
        assert still_b.invoice_id == invoice_b

        # 6: B acknowledges its own result, without affecting A.
        second.purchasing.acknowledge_purchase_result(fingerprint_b, claim_b.key, invoice_b)
        assert _attempt_record(path, fingerprint_b) is None
        assert _attempt_record(path, fingerprint_a) is None
        # A window cannot acknowledge another window's attempt.
        second.purchasing.acknowledge_purchase_result(fingerprint_a, claim_a.key, invoice_a)
        assert _attempt_record(path, fingerprint_b) is None
    finally:
        second.close()

    # 7: restart an instance and try to recover the results.
    restarted = AppContainer.create(workspace)
    try:
        restarted.login("admin", "StrongPass1")
        after_restart = _counts(path)
        recovered_a = restarted.purchasing.claim_purchase_idempotency(fingerprint_a)
        recovered_b = restarted.purchasing.claim_purchase_idempotency(fingerprint_b)
        after_claims = _counts(path)
    finally:
        restarted.close()

    # Both results were acknowledged after being shown, so nothing is pending to
    # recover and each fingerprint starts a brand-new attempt with a new key.
    assert recovered_a.invoice_id is None
    assert recovered_b.invoice_id is None
    assert recovered_a.key not in {claim_a.key, claim_b.key}
    assert recovered_b.key not in {claim_a.key, claim_b.key}
    assert after_claims == after_restart


def test_restart_recovers_each_unacknowledged_attempt_and_retries_stay_idempotent(
    container: object, admin: object, workspace: object
) -> None:
    """Both commits happen, neither result is acknowledged, then the app dies.

    After the restart each fingerprint must recover *its own* committed invoice,
    and retrying either operation must not create a second invoice or any extra
    stock, supplier, cash or audit row.
    """
    assert isinstance(workspace, WorkspacePaths)
    app = _app(container)
    owner = _actor(admin)
    supplier_a = add_supplier(app, owner, name="مورد استعادة أ")
    supplier_b = add_supplier(app, owner, name="مورد استعادة ب")
    product_a = add_product(app, owner, barcode=make_ean13("628000000219"))
    product_b = add_product(app, owner, barcode=make_ean13("628000000220"))
    path = _database_path(workspace)
    fingerprint_a, kwargs_a = _purchase_request(
        app, owner, supplier_a, product_a, qty="4", batch_no="REC-A", supplier_invoice_no="RA-1"
    )
    fingerprint_b, kwargs_b = _purchase_request(
        app, owner, supplier_b, product_b, qty="6", batch_no="REC-B", supplier_invoice_no="RB-1"
    )
    before = _counts(path)

    claim_a = app.purchasing.claim_purchase_idempotency(fingerprint_a)
    claim_b = app.purchasing.claim_purchase_idempotency(fingerprint_b)
    invoice_a = app.purchasing.create_purchase(owner, idempotency_key=claim_a.key, **kwargs_a)
    invoice_b = app.purchasing.create_purchase(owner, idempotency_key=claim_b.key, **kwargs_b)
    after_commits = _counts(path)
    assert after_commits["purchase_invoices"] == before["purchase_invoices"] + 2
    assert after_commits["audit_log"] == before["audit_log"] + 4

    restarted = AppContainer.create(workspace)
    try:
        new_owner = restarted.login("admin", "StrongPass1")
        after_restart = _counts(path)
        recovered_a = restarted.purchasing.claim_purchase_idempotency(fingerprint_a)
        recovered_b = restarted.purchasing.claim_purchase_idempotency(fingerprint_b)
        after_claims = _counts(path)
        assert recovered_a.key == claim_a.key
        assert recovered_a.invoice_id == invoice_a
        assert recovered_b.key == claim_b.key
        assert recovered_b.invoice_id == invoice_b
        assert after_claims == after_restart

        retry_a = restarted.purchasing.create_purchase(
            new_owner, idempotency_key=recovered_a.key, **kwargs_a
        )
        retry_b = restarted.purchasing.create_purchase(
            new_owner, idempotency_key=recovered_b.key, **kwargs_b
        )
        after_retries = _counts(path)
    finally:
        restarted.close()

    assert retry_a == invoice_a
    assert retry_b == invoice_b
    # The restart sign-in writes its own audit row; compare against the baseline
    # taken right after it, so every business counter must be unchanged.
    assert after_retries == after_restart
    assert after_retries["purchase_invoices"] == before["purchase_invoices"] + 2
    assert after_retries["stock_movements"] == before["stock_movements"] + 2
    assert after_retries["supplier_ledger"] == before["supplier_ledger"] + 2
    assert after_retries["audit_log"] == after_restart["audit_log"]


def test_concurrent_claims_of_different_fingerprints_stay_independent(
    container: object, admin: object, workspace: object
) -> None:
    """Two different purchases claim at the same moment from separate connections.

    Each fingerprint must get its own ``app_meta`` row and its own key, with no
    crossover: committing one must not overwrite the other's pending record.
    """
    assert isinstance(workspace, WorkspacePaths)
    app = _app(container)
    owner = _actor(admin)
    supplier_id = add_supplier(app, owner, name="مورد تزامن بصمتين")
    product_a = add_product(app, owner, barcode=make_ean13("628000000221"))
    product_b = add_product(app, owner, barcode=make_ean13("628000000222"))
    path = _database_path(workspace)
    fingerprint_a, kwargs_a = _purchase_request(
        app, owner, supplier_id, product_a, qty="2", batch_no="PAR-A", supplier_invoice_no="PA-1"
    )
    fingerprint_b, kwargs_b = _purchase_request(
        app, owner, supplier_id, product_b, qty="9", batch_no="PAR-B", supplier_invoice_no="PB-1"
    )
    assert fingerprint_a != fingerprint_b
    before = _counts(path)

    barrier = threading.Barrier(2)
    keys: dict[str, str] = {}
    errors: list[str] = []
    lock = threading.Lock()

    def _worker(fingerprint: str) -> None:
        db = Database(path)
        try:
            service = PurchasingService(db)
            barrier.wait()
            claim = service.claim_purchase_idempotency(fingerprint)
        except BaseException as exc:
            with lock:
                errors.append(repr(exc))
        else:
            with lock:
                keys[fingerprint] = claim.key
        finally:
            db.close()

    threads = [
        threading.Thread(target=_worker, args=(fingerprint,))
        for fingerprint in (fingerprint_a, fingerprint_b)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    assert set(keys) == {fingerprint_a, fingerprint_b}
    assert keys[fingerprint_a] != keys[fingerprint_b]

    record_a = _attempt_record(path, fingerprint_a)
    record_b = _attempt_record(path, fingerprint_b)
    assert record_a is not None and record_a["state"] == "pending"
    assert record_a["key"] == keys[fingerprint_a]
    assert record_a["fingerprint"] == fingerprint_a
    assert record_b is not None and record_b["state"] == "pending"
    assert record_b["key"] == keys[fingerprint_b]
    assert record_b["fingerprint"] == fingerprint_b

    invoice_a = app.purchasing.create_purchase(
        owner, idempotency_key=keys[fingerprint_a], **kwargs_a
    )
    invoice_b = app.purchasing.create_purchase(
        owner, idempotency_key=keys[fingerprint_b], **kwargs_b
    )
    after = _counts(path)

    assert invoice_a != invoice_b
    assert after["purchase_invoices"] == before["purchase_invoices"] + 2
    assert after["purchase_items"] == before["purchase_items"] + 2
    assert after["batches"] == before["batches"] + 2
    assert after["stock_movements"] == before["stock_movements"] + 2
    assert after["supplier_ledger"] == before["supplier_ledger"] + 2
    assert after["supplier_payments"] == before["supplier_payments"]
    assert after["cash_movements"] == before["cash_movements"]
    assert after["audit_log"] == before["audit_log"] + 4
    assert app.purchasing.claim_purchase_idempotency(fingerprint_a).invoice_id == invoice_a
    assert app.purchasing.claim_purchase_idempotency(fingerprint_b).invoice_id == invoice_b


def test_legacy_pending_attempt_is_migrated_without_losing_it(
    container: object, admin: object, workspace: object
) -> None:
    """A pending row from the single-record version is copied, not dropped."""
    assert isinstance(workspace, WorkspacePaths)
    app = _app(container)
    owner = _actor(admin)
    supplier_id = add_supplier(app, owner, name="مورد سجل قديم معلق")
    product_id = add_product(app, owner, barcode=make_ean13("628000000223"))
    path = _database_path(workspace)
    fingerprint, kwargs = _purchase_request(app, owner, supplier_id, product_id)
    legacy_key = "legacy-pending-key"

    with app.db.write_transaction() as session:
        session.add(
            AppMeta(
                key=LEGACY_PURCHASE_ATTEMPT_KEY,
                value=json.dumps({"key": legacy_key, "fingerprint": fingerprint}),
            )
        )

    claim = app.purchasing.claim_purchase_idempotency(fingerprint)
    assert claim.key == legacy_key
    assert claim.invoice_id is None
    migrated = _attempt_record(path, fingerprint)
    assert migrated is not None
    assert migrated["key"] == legacy_key
    assert migrated["fingerprint"] == fingerprint
    # The old row is retired only after its content reached the new row.
    assert _meta_row(path, LEGACY_PURCHASE_ATTEMPT_KEY) is None

    invoice_id = app.purchasing.create_purchase(owner, idempotency_key=legacy_key, **kwargs)
    record = _attempt_record(path, fingerprint)
    assert record is not None
    assert record["state"] == "completed"
    assert record["key"] == legacy_key
    assert record["invoice_id"] == invoice_id


def test_legacy_completed_attempt_is_recovered_and_other_fingerprint_untouched(
    container: object, admin: object, workspace: object
) -> None:
    """A completed legacy result is recoverable, and only by its own fingerprint."""
    assert isinstance(workspace, WorkspacePaths)
    app = _app(container)
    owner = _actor(admin)
    supplier_id = add_supplier(app, owner, name="مورد سجل قديم مكتمل")
    product_id = add_product(app, owner, barcode=make_ean13("628000000224"))
    path = _database_path(workspace)
    fingerprint, kwargs = _purchase_request(app, owner, supplier_id, product_id)
    other_fingerprint, _ = _purchase_request(app, owner, supplier_id, product_id, qty="7")
    legacy_key = "legacy-completed-key"

    # The invoice committed before per-fingerprint records existed.
    invoice_id = app.purchasing.create_purchase(owner, idempotency_key=legacy_key, **kwargs)
    with app.db.read() as session:
        doc_no = session.execute(
            text("SELECT doc_no FROM purchase_invoices WHERE id = :id"), {"id": invoice_id}
        ).scalar_one()
    with app.db.write_transaction() as session:
        session.add(
            AppMeta(
                key=LEGACY_PURCHASE_ATTEMPT_KEY,
                value=json.dumps(
                    {
                        "state": "completed",
                        "key": legacy_key,
                        "fingerprint": fingerprint,
                        "invoice_id": invoice_id,
                        "doc_no": doc_no,
                    }
                ),
            )
        )

    # A different payload must neither consume nor delete the legacy result.
    other_claim = app.purchasing.claim_purchase_idempotency(other_fingerprint)
    assert other_claim.key != legacy_key
    assert _meta_row(path, LEGACY_PURCHASE_ATTEMPT_KEY) is not None

    recovered = app.purchasing.claim_purchase_idempotency(fingerprint)
    assert recovered.key == legacy_key
    assert recovered.invoice_id == invoice_id
    assert recovered.doc_no == doc_no
    migrated = _attempt_record(path, fingerprint)
    assert migrated is not None
    assert migrated["state"] == "completed"
    assert migrated["invoice_id"] == invoice_id
    assert _meta_row(path, LEGACY_PURCHASE_ATTEMPT_KEY) is None

    # Retrying the recovered operation returns the same invoice, no new rows.
    before = _counts(path)
    assert (
        app.purchasing.create_purchase(owner, idempotency_key=recovered.key, **kwargs) == invoice_id
    )
    assert _counts(path) == before
