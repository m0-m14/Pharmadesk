"""Part 3 flexible tax architecture: settings, snapshots, posting and reports."""

from __future__ import annotations

from decimal import Decimal

import pytest
from sqlalchemy import select
from tests.support import add_product, add_supplier, open_shift, stock_in

from pharmadesk.application.dto import ProductInput, ReturnLineInput
from pharmadesk.application.errors import ValidationError
from pharmadesk.application.permissions import Actor
from pharmadesk.application.printing.receipt_model import ReceiptKind
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.infrastructure.persistence.models import (
    AuditLog,
    CashMovement,
    Payment,
    Product,
    Sale,
    SaleItem,
    SaleReturn,
    SaleReturnItem,
)
from pharmadesk.printing.service import prepare_sale_receipt


def _app(container: object) -> AppContainer:
    assert isinstance(container, AppContainer)
    return container


def _actor(admin: object) -> Actor:
    assert isinstance(admin, Actor)
    return admin


def _cart(app: AppContainer, actor: Actor, barcode: str, quantity: str = "1"):
    cart = app.pos.new_cart()
    app.pos.scan(actor, cart, barcode, Quantity(quantity))
    return cart


def test_tax_settings_defaults_validation_and_audit(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)

    settings = app.settings.all(actor)
    assert settings["tax.rate_bp"] == 0
    assert settings["receipt.show_tax"] is True
    assert settings["receipt.show_discount"] is True

    app.settings.update(actor, {"tax.rate_bp": 1400})
    assert app.settings.get(actor, "tax.rate_bp") == 1400
    app.settings.update(actor, {"receipt.show_tax": False, "receipt.show_discount": "false"})
    assert app.settings.get(actor, "receipt.show_tax") is False
    assert app.settings.get(actor, "receipt.show_discount") is False
    app.settings.update(actor, {"tax.rate_bp": "0", "receipt.show_tax": "true"})
    assert app.settings.get(actor, "tax.rate_bp") == 0
    assert app.settings.get(actor, "receipt.show_tax") is True

    app.settings.update(actor, {"tax.rate_bp": 1400})
    for invalid in (-1, 10001, 1.5, True, "14%", "abc", "١٤", None, Decimal("14")):
        with pytest.raises(ValidationError):
            app.settings.update(actor, {"tax.rate_bp": invalid})
    assert app.settings.get(actor, "tax.rate_bp") == 1400

    for invalid in ("maybe", 2, None, [], 1.5):
        with pytest.raises(ValidationError):
            app.settings.update(actor, {"receipt.show_tax": invalid})
    assert app.settings.get(actor, "receipt.show_tax") is True

    with app.db.read() as session:
        audits = session.scalars(
            select(AuditLog).where(AuditLog.action == "settings.update").order_by(AuditLog.id)
        ).all()
        assert audits
        assert "tax.rate_bp" in (audits[0].after_json or "")


def test_product_tax_category_is_validated_persisted_and_normalized(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    inclusive_id = add_product(
        app, actor, name="صنف شامل", barcode="931001", price="114.00", tax_category="inclusive"
    )
    detail = app.catalog.get_product(inclusive_id, actor=actor)
    assert detail.tax_category == "inclusive"

    updated = app.catalog.update_product(
        actor,
        inclusive_id,
        ProductInput(name_ar="صنف شامل محدث", base_unit_name="علبة", tax_category="exclusive"),
    )
    assert updated == inclusive_id
    assert app.catalog.get_product(inclusive_id, actor=actor).tax_category == "exclusive"

    legacy = add_product(
        app, actor, name="صنف قديم", barcode="931002", price="20.00", tax_category="legacy"
    )
    with app.db.read() as session:
        product = session.get(Product, legacy)
        assert product is not None
        assert product.tax_category == "exempt"
    rows = app.catalog.search_products(actor=actor)
    assert next(row for row in rows if row.id == legacy).tax_category == "exempt"


def test_posting_snapshots_tax_category_rate_and_calculates_post_tax_discount(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    exempt_id = add_product(app, actor, barcode="931010", price="100.00", tax_category="exempt")
    inclusive_id = add_product(
        app, actor, barcode="931011", price="114.00", tax_category="inclusive"
    )
    exclusive_id = add_product(
        app, actor, barcode="931012", price="100.00", tax_category="exclusive"
    )
    supplier_id = add_supplier(app, actor)
    for index, product_id in enumerate((exempt_id, inclusive_id, exclusive_id)):
        stock_in(
            app,
            actor,
            product_id,
            qty="10",
            cost="50.00",
            batch_no=f"TAX-{index}",
            supplier_id=supplier_id,
        )
    shift_id = open_shift(app, actor, opening_float="100")
    app.settings.update(actor, {"tax.rate_bp": 1400})

    cart = app.pos.new_cart()
    app.pos.scan(actor, cart, "931010", Quantity("1"))
    app.pos.scan(actor, cart, "931011", Quantity("1"))
    app.pos.scan(actor, cart, "931012", Quantity("1"))
    by_product = {item.product_id: item for item in cart.items}
    assert by_product[exempt_id].tax_category == "exempt"
    assert by_product[inclusive_id].tax_category == "inclusive"
    assert by_product[exclusive_id].tax_category == "exclusive"
    assert all(item.tax_rate_bp == 1400 for item in cart.items)

    cart_totals = cart.totals()
    assert cart_totals.subtotal == Money("314.00")
    assert cart_totals.taxable_total == Money("300.00")
    assert cart_totals.tax_total == Money("28.00")
    assert cart_totals.total == Money("328.00")

    app.pos.set_invoice_discount(actor, cart, Money("10.00"))
    result = app.sales.post_sale(actor, cart, payment_type="cash", tendered=Money("400.00"))
    assert result.total == Money("318.00")
    assert result.paid_total == Money("318.00")
    assert result.due_total == Money.zero()
    assert result.change_amount == Money("82.00")

    detail = app.sales.get_sale(result.sale_id, actor=actor)
    assert detail.subtotal == Money("314.00")
    assert detail.taxable_total == Money("300.00")
    assert detail.tax_total == Money("28.00")
    assert detail.invoice_discount == Money("10.00")
    assert detail.total == Money("318.00")
    lines = {line.product_id: line for line in detail.lines}
    assert lines[exempt_id].tax_category == "exempt"
    assert lines[exempt_id].line_tax == Money.zero()
    assert lines[exempt_id].line_total == Money("100.00")
    assert lines[inclusive_id].tax_category == "inclusive"
    assert lines[inclusive_id].line_tax == Money("14.00")
    assert lines[inclusive_id].line_total == Money("100.00")
    assert lines[exclusive_id].tax_category == "exclusive"
    assert lines[exclusive_id].line_tax == Money("14.00")
    assert lines[exclusive_id].line_total == Money("100.00")
    assert all(line.tax_rate_bp == 1400 for line in detail.lines)

    with app.db.read() as session:
        sale = session.get(Sale, result.sale_id)
        assert sale is not None
        assert sale.taxable_total == Money("300.00")
        assert sale.tax_total == Money("28.00")
        items = session.scalars(select(SaleItem).where(SaleItem.sale_id == sale.id)).all()
        assert {item.tax_category for item in items} == {"exempt", "inclusive", "exclusive"}
        assert all(item.tax_rate_bp == 1400 for item in items)
        movement = session.scalar(select(CashMovement).where(CashMovement.shift_id == shift_id))
        assert movement is not None
        assert movement.amount == Money("318.00")

    receipts = prepare_sale_receipt(app.sales, app.settings, actor, sale_id=result.sale_id)
    assert receipts.document.kind is ReceiptKind.SALE
    assert receipts.document.show_tax is True
    assert receipts.document.show_discount is True
    assert receipts.document.totals.tax_total.value == Money("28.00")
    assert "الضريبة" in receipts.html
    assert "خصم الفاتورة" in receipts.html

    app.settings.update(actor, {"receipt.show_tax": False, "receipt.show_discount": False})
    hidden = prepare_sale_receipt(app.sales, app.settings, actor, sale_id=result.sale_id)
    assert hidden.document.show_tax is False
    assert hidden.document.show_discount is False
    assert ">الضريبة<" not in hidden.html
    assert "خصم الفاتورة" not in hidden.html
    assert hidden.document.totals.tax_total.value == Money("28.00")


def test_tax_snapshot_uses_scan_time_rate_not_the_later_setting(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="931020", price="100.00", tax_category="exclusive")
    stock_in(app, actor, product_id, qty="10", cost="40.00")
    open_shift(app, actor)
    app.settings.update(actor, {"tax.rate_bp": 1400})

    cart = _cart(app, actor, "931020")
    assert cart.items[0].tax_rate_bp == 1400
    app.settings.update(actor, {"tax.rate_bp": 2000})
    result = app.sales.post_sale(actor, cart, payment_type="cash", tendered=Money("200.00"))
    detail = app.sales.get_sale(result.sale_id, actor=actor)
    assert detail.lines[0].tax_rate_bp == 1400
    assert detail.lines[0].line_tax == Money("14.00")
    assert detail.tax_total == Money("14.00")
    assert detail.total == Money("114.00")

    newer_cart = _cart(app, actor, "931020")
    assert newer_cart.items[0].tax_rate_bp == 2000
    assert newer_cart.totals().tax_total == Money("20.00")
    assert newer_cart.totals().total == Money("120.00")


def test_return_prorates_tax_and_reports_keep_tax_out_of_net_sales(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, barcode="931030", price="100.00", tax_category="exclusive")
    stock_in(app, actor, product_id, qty="10", cost="50.00")
    shift_id = open_shift(app, actor, opening_float="500")
    app.settings.update(actor, {"tax.rate_bp": 1400})
    today = app.clock.today().isoformat()

    cart = _cart(app, actor, "931030", "2")
    app.pos.set_invoice_discount(actor, cart, Money("10.00"))
    sale = app.sales.post_sale(actor, cart, payment_type="cash", tendered=Money("300.00"))
    assert sale.total == Money("218.00")
    assert sale.change_amount == Money("82.00")
    sale_detail = app.sales.get_sale(sale.sale_id, actor=actor)
    line = sale_detail.lines[0]

    return_id = app.sales.return_sale(
        actor,
        sale_id=sale.sale_id,
        lines=[ReturnLineInput(sale_item_id=line.id, qty_units=Quantity("1"))],
        refund_mode="original",
        reason="اختبار ضريبة المرتجع",
    )
    returns = app.sales.list_sale_returns(actor=actor, sale_id=sale.sale_id)
    assert len(returns) == 1
    assert returns[0].id == return_id
    assert returns[0].total == Money("109.00")
    assert returns[0].tax_total == Money("14.00")
    assert returns[0].refund_amount == Money("109.00")
    assert returns[0].refund_mode == "original"

    with app.db.read() as session:
        return_doc = session.get(SaleReturn, return_id)
        assert return_doc is not None
        assert return_doc.tax_total == Money("14.00")
        return_items = session.scalars(
            select(SaleReturnItem).where(SaleReturnItem.return_id == return_id)
        ).all()
        assert len(return_items) == 1
        assert return_items[0].refund_amount == Money("109.00")
        assert return_items[0].tax_amount == Money("14.00")
        out_payment = session.scalar(
            select(Payment).where(Payment.sale_return_id == return_id, Payment.direction == "out")
        )
        assert out_payment is not None
        assert out_payment.method == "cash"
        assert out_payment.amount == Money("109.00")
        movements = session.scalars(
            select(CashMovement).where(CashMovement.shift_id == shift_id).order_by(CashMovement.id)
        ).all()
        assert [(m.direction, m.category, m.amount) for m in movements] == [
            ("in", "sale", Money("218.00")),
            ("out", "sale_return", Money("109.00")),
        ]

    summary = app.reports.financial_summary(actor, date_from=today, date_to=today)
    assert summary.gross_sales == Money("200.00")
    assert summary.line_discounts == Money.zero()
    assert summary.invoice_discounts == Money("10.00")
    assert summary.net_sales == Money("190.00")
    assert summary.tax_total == Money("28.00")
    assert summary.invoice_total == Money("218.00")
    assert summary.returns_net == Money("95.00")
    assert summary.returns_cash == Money("109.00")
    assert summary.returns_credit == Money.zero()
    assert summary.net_sales_after_returns == Money("95.00")
    assert summary.cogs_sales == Money("100.00")
    assert summary.cogs_returned == Money("50.00")
    assert summary.cogs_net == Money("50.00")
    assert summary.gross_profit == Money("45.00")

    report_rows = app.reports.sales_report(actor, date_from=today, date_to=today, include_cost=True)
    assert len(report_rows) == 1
    report_row = report_rows[0]
    assert report_row.subtotal == Money("200.00")
    assert report_row.discount == Money("10.00")
    assert report_row.tax == Money("28.00")
    assert report_row.total == Money("218.00")
    assert report_row.returns == Money("95.00")
    assert report_row.net_sales == Money("95.00")
    assert report_row.profit == Money("45.00")

    product_rows = app.reports.product_sales_report(actor, date_from=today, date_to=today)
    assert len(product_rows) == 1
    assert product_rows[0].revenue == Money("95.00")
    assert product_rows[0].returns == Money("95.00")
    assert product_rows[0].profit == Money("45.00")

    dashboard = app.dashboard.operations(actor, date_from=today, date_to=today)
    assert dashboard.margin.net_sales_after_returns == Money("95.00")
    assert dashboard.daily.returns_total == Money("109.00")
