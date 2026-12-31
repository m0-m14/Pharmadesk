"""Unit tests for daily-report formatting, JSON export and multi-branch merge."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import pytest

from pharmadesk.application.daily_report import (
    DailyClosedShift,
    DailyReport,
    branch_summary_json,
    branch_summary_payload,
    export_branch_summary_file,
    format_daily_report,
    format_merged_summary,
    merge_branch_summaries,
    parse_branch_summary,
    parse_branch_summary_file,
    send_telegram_message,
    whatsapp_report_url,
)
from pharmadesk.application.errors import ValidationError
from pharmadesk.domain.money import Money


def _report(
    *,
    branch: str = "فرع المنصورة",
    day: str = "2026-12-31",
    sales: str = "300.00",
    cash: str = "150.00",
    visa: str = "50.00",
    credit: str = "100.00",
    returns: str = "100.00",
    expenses: str = "15.00",
    variance: str = "-10.00",
) -> DailyReport:
    return DailyReport(
        branch_name=branch,
        business_date=day,
        generated_at="2026-12-31 23:59",
        sales_total=Money(sales),
        sales_count=2,
        cash_sales=Money(cash),
        visa_sales=Money(visa),
        credit_sales=Money(credit),
        returns_total=Money(returns),
        expenses_total=Money(expenses),
        closed_shifts=(
            DailyClosedShift(
                shift_id=7,
                user_name="أحمد",
                opening_float=Money("500.00"),
                expected_cash=Money("550.00"),
                counted_cash=Money("540.00"),
                variance=Money(variance),
            ),
        ),
        low_stock_count=1,
        expiring_count=2,
        expiry_warning_days=90,
    )


def test_format_daily_report_contains_branch_date_and_exact_figures() -> None:
    text = format_daily_report(_report())

    assert "فرع المنصورة" in text
    assert "التقرير اليومي — 2026-12-31" in text
    assert "إجمالي المبيعات: 300.00 ج.م (2 فاتورة)" in text
    assert "نقدي: 150.00 ج.م | فيزا: 50.00 ج.م | آجل: 100.00 ج.م" in text
    assert "إجمالي المرتجعات: 100.00 ج.م" in text
    assert "المصروفات: 15.00 ج.م" in text
    assert "أحمد (وردية #7)" in text
    assert "صافي الدرج المتوقع 550.00 ج.م" in text
    assert "المعدود 540.00 ج.م" in text
    assert "نقص 10.00 ج.م" in text
    assert "إجمالي الزيادة/النقص: نقص 10.00 ج.م" in text
    assert "نواقص المخزون: 1 صنف" in text
    assert "أصناف قاربت على الانتهاء (خلال 90 يوم): 2 صنف" in text


def test_format_daily_report_handles_empty_shifts_and_positive_variance() -> None:
    no_shifts = replace(_report(), closed_shifts=())
    text = format_daily_report(no_shifts)
    assert "لا توجد ورديات مغلقة" in text

    positive = _report(variance="15.00")
    assert "زيادة 15.00 ج.م" in format_daily_report(positive)


def test_branch_summary_json_roundtrip_is_exact(tmp_path: Path) -> None:
    report = _report()
    payload = branch_summary_payload(report)
    assert payload["schema"] == "pharmadesk.daily-branch-summary/1"
    assert payload["sales_total"] == "300.0000"
    assert payload["cash_sales"] == "150.0000"
    assert payload["visa_sales"] == "50.0000"
    assert payload["credit_sales"] == "100.0000"

    parsed = parse_branch_summary(branch_summary_json(report))
    assert parsed == report

    target = tmp_path / "branch.json"
    export_branch_summary_file(target, report)
    assert parse_branch_summary_file(target) == report


def test_parse_branch_summary_rejects_bad_files() -> None:
    with pytest.raises(ValidationError, match="JSON"):
        parse_branch_summary("{not json")

    with pytest.raises(ValidationError, match="إصدار"):
        parse_branch_summary('{"schema": "old/1"}')

    payload = branch_summary_payload(_report())
    payload["sales_total"] = "not-money"
    with pytest.raises(ValidationError, match="sales_total"):
        parse_branch_summary(json.dumps(payload, ensure_ascii=False))

    payload = branch_summary_payload(_report())
    payload["closed_shifts"] = "not-a-list"
    with pytest.raises(ValidationError, match="الورديات"):
        parse_branch_summary(json.dumps(payload, ensure_ascii=False))

    payload = branch_summary_payload(_report())
    payload["business_date"] = "2026-99-99"
    with pytest.raises(ValidationError, match="التاريخ"):
        parse_branch_summary(json.dumps(payload, ensure_ascii=False))


def test_merge_branch_summaries_sums_totals_and_rejects_duplicates() -> None:
    one = _report()
    two = _report(
        branch="فرع طنطا",
        sales="200.00",
        cash="120.00",
        visa="30.00",
        credit="50.00",
        returns="20.00",
        expenses="5.00",
        variance="5.00",
    )
    merged = merge_branch_summaries([one, two])

    assert merged.branch_count == 2
    assert merged.sales_total == Money("500.00")
    assert merged.cash_sales == Money("270.00")
    assert merged.visa_sales == Money("80.00")
    assert merged.credit_sales == Money("150.00")
    assert merged.returns_total == Money("120.00")
    assert merged.expenses_total == Money("20.00")
    assert merged.low_stock_count == 2
    assert merged.expiring_count == 4
    assert merged.expected_cash_total == Money("1100.00")
    assert merged.counted_cash_total == Money("1080.00")
    assert merged.over_short_total == Money("-5.00")

    text = format_merged_summary(merged)
    assert "عدد الفروع: 2" in text
    assert "إجمالي المبيعات: 500.00 ج.م" in text
    assert "إجمالي الزيادة/النقص: نقص 5.00 ج.م" in text

    with pytest.raises(ValidationError, match="لا توجد"):
        merge_branch_summaries([])
    with pytest.raises(ValidationError, match="مكرر"):
        merge_branch_summaries([one, one])


def test_whatsapp_report_url_uses_optional_phone() -> None:
    url = whatsapp_report_url("تقرير يومي", "01012345678")
    assert url.startswith("https://wa.me/201012345678?text=")

    generic = whatsapp_report_url("تقرير يومي")
    assert generic.startswith("https://wa.me/?text=")


class _FakeResponse:
    def __init__(self, payload: bytes) -> None:
        self._payload = payload

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *args: object) -> None:
        del args

    def read(self) -> bytes:
        return self._payload


def test_send_telegram_message_validates_and_posts(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValidationError, match="Telegram"):
        send_telegram_message("", "123", "text")

    captured: dict[str, Any] = {}

    def fake_urlopen(request: Any, timeout: float) -> _FakeResponse:
        captured["url"] = request.full_url
        captured["data"] = request.data.decode("utf-8")
        captured["timeout"] = timeout
        return _FakeResponse(b'{"ok": true}')

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    send_telegram_message("TOKEN", "999", "نص التقرير", timeout=5.0)

    assert captured["url"] == "https://api.telegram.org/botTOKEN/sendMessage"
    form = parse_qs(captured["data"])
    assert form["chat_id"] == ["999"]
    assert form["text"] == ["نص التقرير"]
    assert captured["timeout"] == 5.0
