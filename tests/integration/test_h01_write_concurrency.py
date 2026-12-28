"""H-01 regression: concurrent financial writes and bounded lock retry.

The write paths that move stock, cash or debt now open ``BEGIN IMMEDIATE`` so
SQLite serialises the check-then-write section across cashiers.  A lock failure
is retried only while *acquiring* that lock, so no sale, collection, return or
stock movement can ever be executed twice.
"""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Callable

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError
from tests.support import add_customer, add_product, open_shift, stock_in

from pharmadesk.application.dto import ReturnLineInput
from pharmadesk.application.errors import BusyDatabaseError
from pharmadesk.application.permissions import Actor
from pharmadesk.application.sql_utils import money_from_sum, quantity_from_sum
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.infrastructure.persistence.models import (
    Batch,
    CashMovement,
    Payment,
    Product,
    Sale,
    SaleItem,
    SaleReturnItem,
    Setting,
    StockMovement,
)

PRICE = "10.00"
OPENING_FLOAT = "1000"


def _app(container: object) -> AppContainer:
    assert isinstance(container, AppContainer)
    return container


def _actor(admin: object) -> Actor:
    assert isinstance(admin, Actor)
    return admin


def _locked_error() -> OperationalError:
    return OperationalError("BEGIN IMMEDIATE", {}, sqlite3.OperationalError("database is locked"))


def _cash_sale(app: AppContainer, actor: Actor, *, barcode: str, quantity: str = "1") -> int:
    cart = app.pos.new_cart()
    app.pos.scan(actor, cart, barcode, Quantity(quantity))
    return app.sales.post_sale(actor, cart, payment_type="cash", tendered=Money("1000")).sale_id


def _sale_count(app: AppContainer) -> int:
    with app.db.read() as session:
        return int(session.scalar(select(func.count()).select_from(Sale)) or 0)


def _cash_totals(app: AppContainer, shift_id: int) -> tuple[Money, Money]:
    with app.db.read() as session:
        cash_in = session.scalar(
            select(func.coalesce(func.sum(CashMovement.amount), 0)).where(
                CashMovement.shift_id == shift_id, CashMovement.direction == "in"
            )
        )
        cash_out = session.scalar(
            select(func.coalesce(func.sum(CashMovement.amount), 0)).where(
                CashMovement.shift_id == shift_id, CashMovement.direction == "out"
            )
        )
    return money_from_sum(cash_in), money_from_sum(cash_out)


def _run_concurrently(operations: list[Callable[[], None]]) -> list[tuple[str, str]]:
    """Run *operations* at the same instant; return ``(outcome, detail)`` rows."""
    barrier = threading.Barrier(len(operations))
    results: list[tuple[str, str]] = []
    lock = threading.Lock()

    def runner(operation: Callable[[], None]) -> None:
        barrier.wait()
        try:
            operation()
        except Exception as exc:
            with lock:
                results.append((type(exc).__name__, str(exc)))
        else:
            with lock:
                results.append(("ok", ""))

    threads = [threading.Thread(target=runner, args=(operation,)) for operation in operations]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return results


# --------------------------------------------------------------------- retry
def test_lock_is_retried_only_while_acquiring_the_write_lock(
    container: object, admin: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="829001", price=PRICE)
    stock_in(app, actor, product_id, qty="100", supplier_id=None)
    shift_id = open_shift(app, actor, opening_float=OPENING_FLOAT)

    original = app.db._begin_immediate
    attempts: list[int] = []

    def flaky(session: object) -> None:
        attempts.append(1)
        if len(attempts) < 2:
            raise _locked_error()
        original(session)

    monkeypatch.setattr(app.db, "retry_base_delay", 0.0)
    monkeypatch.setattr(app.db, "retry_max_delay", 0.0)
    monkeypatch.setattr(app.db, "_begin_immediate", flaky)

    sale_id = _cash_sale(app, actor, barcode="829001")

    assert len(attempts) == 2
    # The retry happened before the sale ran: exactly one sale, one payment and
    # one stock movement exist.
    assert _sale_count(app) == 1
    with app.db.read() as session:
        sale = session.get(Sale, sale_id)
        assert sale is not None and sale.status == "posted"
        assert session.scalar(select(func.count()).select_from(SaleItem)) == 1
        payments = session.scalar(
            select(func.count()).select_from(Payment).where(Payment.sale_id == sale_id)
        )
        movements = session.scalar(
            select(func.count())
            .select_from(StockMovement)
            .where(StockMovement.movement_type == "sale")
        )
    assert payments == 1
    assert movements == 1
    assert app.catalog.get_product(product_id, actor=actor).on_hand == Quantity("99")
    assert app.sales.expected_cash_for_shift(shift_id, actor=actor) == Money("1010")


def test_exhausted_retry_raises_clear_arabic_error_and_saves_nothing(
    container: object, admin: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _app(container)
    actor = _actor(admin)
    open_shift(app, actor, opening_float=OPENING_FLOAT)

    attempts: list[int] = []

    def always_locked(session: object) -> None:
        attempts.append(1)
        raise _locked_error()

    monkeypatch.setattr(app.db, "write_attempts", 2)
    monkeypatch.setattr(app.db, "retry_base_delay", 0.0)
    monkeypatch.setattr(app.db, "retry_max_delay", 0.0)
    monkeypatch.setattr(app.db, "_begin_immediate", always_locked)

    with pytest.raises(BusyDatabaseError) as excinfo:
        app.cash.add_expense(actor, category="other", amount=Money("5"), note="اختبار")

    message = str(excinfo.value)
    assert "مشغولة" in message
    assert "لم تُنفَّذ" in message
    assert "أعد المحاولة" in message
    assert len(attempts) == 2
    with app.db.read() as session:
        assert session.scalar(select(func.count()).select_from(CashMovement)) == 0


def test_non_lock_errors_are_not_retried(
    container: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _app(container)
    attempts: list[int] = []

    def broken(session: object) -> None:
        attempts.append(1)
        raise OperationalError(
            "BEGIN IMMEDIATE", {}, sqlite3.OperationalError("no such table: nope")
        )

    monkeypatch.setattr(app.db, "_begin_immediate", broken)

    with pytest.raises(OperationalError), app.db.write_transaction():
        pass
    assert len(attempts) == 1


def test_write_transaction_rolls_back_and_releases_the_lock(container: object) -> None:
    app = _app(container)
    with pytest.raises(RuntimeError), app.db.write_transaction() as session:
        session.add(Setting(key="h01.rollback", value_json='"x"', updated_at=""))
        session.flush()
        raise RuntimeError("mid transaction failure")

    with app.db.read() as session:
        assert session.get(Setting, "h01.rollback") is None

    # A later write must not see a stale lock or a half-open transaction.
    with app.db.write_transaction() as session:
        session.add(Setting(key="h01.after", value_json='"ok"', updated_at=""))
    with app.db.read() as session:
        assert session.get(Setting, "h01.after") is not None


# ----------------------------------------------------- 8 workers x 50 sales
def test_eight_workers_fifty_sales_each_are_consistent(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="829002", price=PRICE)
    stock_in(app, actor, product_id, qty="5000", supplier_id=None)
    shift_id = open_shift(app, actor, opening_float=OPENING_FLOAT)

    workers = 8
    per_worker = 50
    barrier = threading.Barrier(workers)
    failures: list[tuple[str, str]] = []
    lock = threading.Lock()

    def cashier_worker() -> None:
        barrier.wait()
        for _ in range(per_worker):
            try:
                _cash_sale(app, actor, barcode="829002")
            except Exception as exc:
                with lock:
                    failures.append((type(exc).__name__, str(exc)))

    threads = [threading.Thread(target=cashier_worker) for _ in range(workers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert failures == []
    expected_sales = workers * per_worker

    with app.db.read() as session:
        sale_count = int(session.scalar(select(func.count()).select_from(Sale)) or 0)
        distinct_docs = int(session.scalar(select(func.count(func.distinct(Sale.doc_no)))) or 0)
        sold = quantity_from_sum(
            session.scalar(select(func.coalesce(func.sum(SaleItem.qty_base), 0)))
        )
        movement_total = quantity_from_sum(
            session.scalar(
                select(func.coalesce(func.sum(StockMovement.qty_delta_base), 0)).where(
                    StockMovement.movement_type == "sale"
                )
            )
        )
        batch_total = quantity_from_sum(
            session.scalar(select(func.coalesce(func.sum(Batch.qty_on_hand_base), 0)))
        )
        product = session.get(Product, product_id)
        assert product is not None
        on_hand = product.on_hand_base
        sale_payments = int(
            session.scalar(
                select(func.count()).select_from(Payment).where(Payment.direction == "in")
            )
            or 0
        )

    assert sale_count == expected_sales
    assert distinct_docs == expected_sales
    assert sold == Quantity(str(expected_sales))
    assert movement_total == Quantity(f"-{expected_sales}")
    assert batch_total == Quantity(str(5000 - expected_sales))
    assert on_hand == Quantity(str(5000 - expected_sales))
    assert sale_payments == expected_sales
    assert app.sales.expected_cash_for_shift(shift_id, actor=actor) == Money(
        str(1000 + expected_sales * 10)
    )
    assert app.inventory.integrity_check(actor=actor)[0] is True


# ------------------------------------------- concurrent returns / collections
def test_concurrent_returns_cannot_exceed_the_remaining_quantity(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="829003", price=PRICE)
    stock_in(app, actor, product_id, qty="20", supplier_id=None)
    shift_id = open_shift(app, actor, opening_float=OPENING_FLOAT)
    sale_id = _cash_sale(app, actor, barcode="829003", quantity="10")
    line_id = app.sales.get_sale(sale_id, actor=actor).lines[0].id

    def attempt_return() -> None:
        app.sales.return_sale(
            actor,
            sale_id=sale_id,
            lines=[
                ReturnLineInput(
                    sale_item_id=line_id,
                    qty_units=Quantity("7"),
                    disposition="restock",
                    inspection_reference="H01-INSPECT",
                )
            ],
            refund_mode="cash",
            reason="محاولة مرتجع متزامنة",
        )

    outcomes = _run_concurrently([attempt_return, attempt_return])
    assert sum(1 for kind, _ in outcomes if kind == "ok") == 1
    assert all(kind in {"ok", "ValidationError"} for kind, _ in outcomes)

    detail = app.sales.get_sale(sale_id, actor=actor)
    assert detail.lines[0].returned_base == Quantity("7")
    with app.db.read() as session:
        returned_total = quantity_from_sum(
            session.scalar(
                select(func.coalesce(func.sum(SaleReturnItem.qty_base), 0)).where(
                    SaleReturnItem.sale_item_id == line_id
                )
            )
        )
        out_amount = money_from_sum(
            session.scalar(
                select(func.coalesce(func.sum(Payment.amount), 0)).where(
                    Payment.sale_id == sale_id, Payment.direction == "out"
                )
            )
        )
    assert returned_total == Quantity("7")
    assert out_amount == Money("70")
    assert app.sales.expected_cash_for_shift(shift_id, actor=actor) == Money("1030")
    assert app.inventory.integrity_check(actor=actor)[0] is True


def test_concurrent_collections_cannot_overpay_the_customer(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="829004", price=PRICE)
    stock_in(app, actor, product_id, qty="20", supplier_id=None)
    shift_id = open_shift(app, actor, opening_float=OPENING_FLOAT)
    customer_id = add_customer(app, actor, name="عميل H-01", credit_limit="1000")

    cart = app.pos.new_cart()
    app.pos.scan(actor, cart, "829004", Quantity("10"))
    sale_id = app.sales.post_sale(
        actor, cart, payment_type="credit", customer_id=customer_id
    ).sale_id
    assert sale_id > 0

    def attempt_collect() -> None:
        app.customers.collect_payment(
            actor, customer_id=customer_id, amount=Money("60"), notes="تحصيل متزامن"
        )

    outcomes = _run_concurrently([attempt_collect, attempt_collect])
    assert sum(1 for kind, _ in outcomes if kind == "ok") == 1
    assert all(kind in {"ok", "ValidationError"} for kind, _ in outcomes)

    balance = next(
        row.balance for row in app.customers.list_customers(actor=actor) if row.id == customer_id
    )
    assert balance == Money("40")
    assert app.customers.balance_equals_ledger(customer_id, actor=actor)[0] is True
    assert app.sales.expected_cash_for_shift(shift_id, actor=actor) == Money("1060")
    cash_in, _ = _cash_totals(app, shift_id)
    assert cash_in == Money("60")


def test_concurrent_void_and_return_cannot_both_apply(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="829005", price=PRICE)
    stock_in(app, actor, product_id, qty="20", supplier_id=None)
    shift_id = open_shift(app, actor, opening_float=OPENING_FLOAT)
    sale_id = _cash_sale(app, actor, barcode="829005", quantity="4")
    line_id = app.sales.get_sale(sale_id, actor=actor).lines[0].id

    def attempt_void() -> None:
        app.sales.void_sale(actor, sale_id, "إلغاء متزامن")

    def attempt_return() -> None:
        app.sales.return_sale(
            actor,
            sale_id=sale_id,
            lines=[
                ReturnLineInput(
                    sale_item_id=line_id,
                    qty_units=Quantity("1"),
                    disposition="restock",
                    inspection_reference="H01-INSPECT",
                )
            ],
            refund_mode="cash",
            reason="مرتجع متزامن",
        )

    outcomes = _run_concurrently([attempt_void, attempt_return])
    assert sum(1 for kind, _ in outcomes if kind == "ok") == 1
    assert all(kind in {"ok", "ValidationError"} for kind, _ in outcomes)

    detail = app.sales.get_sale(sale_id, actor=actor)
    with app.db.read() as session:
        return_count = int(
            session.scalar(
                select(func.count())
                .select_from(SaleReturnItem)
                .where(SaleReturnItem.sale_item_id == line_id)
            )
            or 0
        )
    if detail.status == "voided":
        assert return_count == 0
        assert detail.lines[0].returned_base == Quantity.zero()
        expected_on_hand = "20"
        expected_cash = Money("1000")
    else:
        assert detail.status == "posted"
        assert return_count == 1
        assert detail.lines[0].returned_base == Quantity("1")
        expected_on_hand = "17"
        expected_cash = Money("1030")

    assert app.catalog.get_product(product_id, actor=actor).on_hand == Quantity(expected_on_hand)
    assert app.sales.expected_cash_for_shift(shift_id, actor=actor) == expected_cash
    assert app.inventory.integrity_check(actor=actor)[0] is True
