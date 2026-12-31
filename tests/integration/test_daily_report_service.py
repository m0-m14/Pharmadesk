"""Integration tests for daily report figures, JSON export and Telegram send."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest
from tests.support import (
    add_customer,
    add_product,
    add_supplier,
    cashier,
    open_shift,
    stock_in,
)

from pharmadesk.application.daily_report import (
    format_daily_report,
    format_merged_summary,
    merge_branch_summaries,
    parse_branch_summary_file,
)
from pharmadesk.application.dto import PaymentInput, ReturnLineInput
from pharmadesk.application.errors import ValidationError
from pharmadesk.application.permissions import Actor, PermissionDeniedError
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity


def _app(container: object) -> AppContainer:
    assert isinstance(container, AppContainer)
    return container


def _actor(admin: object) -> Actor:
    assert isinstance(admin, Actor)
    return admin


def _seed_day(app: AppContainer, actor: Actor) -> None:
    today = app.clock.today()
    app.settings.update(
        actor,
        {
            "pharmacy.name": "صيدلية النور",
            "daily_report.branch_name": "فرع المنصورة",
            "daily_report.whatsapp_phone": "01012345678",
            "daily_report.telegram_bot_token": "TOKEN-1",
            "daily_report.telegram_chat_id": "999",
            "expiry.warning_days": 90,
        },
    )
    supplier = add_supplier(app, actor)
    product_a = add_product(
        app, actor, name="باراسيتامول", barcode="930001", price="100.00", min_stock="5"
    )
    product_b = add_product(
        app, actor, name="أموكسيسيلين", barcode="930002", price="50.00", min_stock="5"
    )
    stock_in(
        app,
        actor,
        product_a,
        qty="10",
        cost="40.00",
        batch_no="A-1",
        expiry_date="2030-12-31",
        supplier_id=supplier,
    )
    stock_in(
        app,
        actor,
        product_b,
        qty="3",
        cost="20.00",
        batch_no="B-1",
        expiry_date=(today + timedelta(days=30)).isoformat(),
        supplier_id=supplier,
    )
    customer = add_customer(app, actor)
    open_shift(app, actor, opening_float="500.00")

    cash_cart = app.pos.new_cart()
    app.pos.scan(actor, cash_cart, "930001", Quantity("2"))
    cash_sale = app.sales.post_sale(
        actor,
        cash_cart,
        payment_type="cash",
        payments=[
            PaymentInput("cash", Money("150.00")),
            PaymentInput("card", Money("50.00"), "CARD-1"),
        ],
    )

    credit_cart = app.pos.new_cart()
    app.pos.scan(actor, credit_cart, "930001", Quantity("1"))
    app.sales.post_sale(
        actor,
        credit_cart,
        payment_type="credit",
        customer_id=customer,
    )

    detail = app.sales.get_sale(cash_sale.sale_id, actor=actor)
    app.sales.return_sale(
        actor,
        sale_id=cash_sale.sale_id,
        lines=[
            ReturnLineInput(
                sale_item_id=detail.lines[0].id,
                qty_units=Quantity("1"),
                disposition="restock",
                inspection_reference="INSP-1",
            )
        ],
        refund_mode="original",
        reason="مرتجع اختبار",
    )
    app.cash.close_shift(actor, counted_cash=Money("565.00"), reason="إغلاق اختبار")


def test_daily_report_has_exact_sales_shift_and_stock_figures(
    container: object, admin: object, tmp_path: Path
) -> None:
    app = _app(container)
    actor = _actor(admin)
    _seed_day(app, actor)
    today = app.clock.today().isoformat()

    report = app.reports.daily_report(actor)

    assert report.branch_name == "فرع المنصورة"
    assert report.business_date == today
    assert report.sales_total == Money("300.00")
    assert report.sales_count == 2
    assert report.cash_sales == Money("150.00")
    assert report.visa_sales == Money("50.00")
    assert report.credit_sales == Money("100.00")
    assert report.returns_total == Money("100.00")
    assert report.low_stock_count == 1
    assert report.expiring_count == 1
    assert report.expiry_warning_days == 90

    assert len(report.closed_shifts) == 1
    shift = report.closed_shifts[0]
    assert shift.user_name == "مدير النظام"
    assert shift.opening_float == Money("500.00")
    # Cash drawer: 500 float + 150 cash sale tender - 75 cash refund (half of the
    # 100 return, matching the original 150 cash / 50 card split).
    assert shift.expected_cash == Money("575.00")
    assert shift.counted_cash == Money("565.00")
    assert shift.variance == Money("-10.00")
    assert report.over_short_total == Money("-10.00")

    text = format_daily_report(report)
    assert "فرع المنصورة" in text
    assert today in text
    assert "إجمالي المبيعات: 300.00 ج.م (2 فاتورة)" in text
    assert "نقدي: 150.00 ج.م | فيزا: 50.00 ج.م | آجل: 100.00 ج.م" in text
    assert "إجمالي المرتجعات: 100.00 ج.م" in text
    assert "صافي الدرج المتوقع 575.00 ج.م" in text
    assert "المعدود 565.00 ج.م" in text
    assert "نقص 10.00 ج.م" in text
    assert "نواقص المخزون: 1 صنف" in text
    assert "أصناف قاربت على الانتهاء (خلال 90 يوم): 1 صنف" in text

    path = tmp_path / "branch.json"
    from pharmadesk.application.daily_report import export_branch_summary_file

    export_branch_summary_file(path, report)
    assert parse_branch_summary_file(path) == report

    # Fallback to pharmacy.name when the dedicated branch setting is blank.
    app.settings.update(actor, {"daily_report.branch_name": ""})
    fallback = app.reports.daily_report(actor)
    assert fallback.branch_name == "صيدلية النور"

    # A branch summary exported from another branch merges with exact totals.
    second = replace(
        report,
        branch_name="فرع طنطا",
        sales_total=Money("200.00"),
        cash_sales=Money("120.00"),
        visa_sales=Money("30.00"),
        credit_sales=Money("50.00"),
        returns_total=Money("20.00"),
        expenses_total=Money("5.00"),
        closed_shifts=(),
    )
    merged = merge_branch_summaries([report, second])
    assert merged.branch_count == 2
    assert merged.sales_total == Money("500.00")
    assert merged.cash_sales == Money("270.00")
    assert merged.visa_sales == Money("80.00")
    assert merged.credit_sales == Money("150.00")
    assert merged.returns_total == Money("120.00")
    assert merged.over_short_total == Money("-10.00")
    merged_text = format_merged_summary(merged)
    assert "عدد الفروع: 2" in merged_text
    assert "إجمالي المبيعات: 500.00 ج.م" in merged_text


def test_daily_report_requires_reports_permission(container: object, admin: object) -> None:
    app = _app(container)
    actor = _actor(admin)
    _seed_day(app, actor)
    allowed_cashier = cashier(app, actor)
    assert app.reports.daily_report(allowed_cashier).sales_total == Money("300.00")

    denied = Actor(
        user_id=allowed_cashier.user_id,
        username=allowed_cashier.username,
        full_name=allowed_cashier.full_name,
        role_code=allowed_cashier.role_code,
        permissions=frozenset(),
    )
    with pytest.raises(PermissionDeniedError):
        app.reports.daily_report(denied)


def test_send_daily_report_telegram_uses_saved_settings(
    container: object,
    admin: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _app(container)
    actor = _actor(admin)
    _seed_day(app, actor)
    report = app.reports.daily_report(actor)

    captured: dict[str, str] = {}

    def fake_send(token: str, chat_id: str, text: str, *, timeout: float = 15.0) -> None:
        captured.update(token=token, chat_id=chat_id, text=text, timeout=str(timeout))

    monkeypatch.setattr(
        "pharmadesk.application.report_service.send_telegram_message", fake_send
    )
    app.reports.send_daily_report_telegram(actor, report)
    assert captured["token"] == "TOKEN-1"
    assert captured["chat_id"] == "999"
    assert captured["text"] == format_daily_report(report)

    app.settings.update(actor, {"daily_report.telegram_bot_token": ""})
    with pytest.raises(ValidationError, match="Telegram"):
        app.reports.send_daily_report_telegram(actor, report)
