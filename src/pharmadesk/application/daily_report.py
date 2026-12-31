"""Daily management report: formatting, branch JSON export and merge.

This module is intentionally independent from Qt and SQLAlchemy so reports can
be formatted, exported, parsed and merged from any screen or test.  The report
itself is built by :class:`~pharmadesk.application.report_service.ReportService`
from the local ledger; the exported JSON contains only aggregated branch
figures (never patient, customer or cost data).
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import cast

from pharmadesk.application.errors import ValidationError
from pharmadesk.domain.formatting import money_text
from pharmadesk.domain.money import Money

BRANCH_SUMMARY_SCHEMA = "pharmadesk.daily-branch-summary/1"
TELEGRAM_API_BASE = "https://api.telegram.org"
TELEGRAM_TIMEOUT_SECONDS = 15.0


@dataclass(frozen=True, slots=True)
class DailyClosedShift:
    """One closed drawer shift included in the daily report."""

    shift_id: int
    user_name: str
    opening_float: Money
    expected_cash: Money
    counted_cash: Money
    variance: Money


@dataclass(frozen=True, slots=True)
class DailyReport:
    """Aggregated daily figures for one branch, safe to share externally."""

    branch_name: str
    business_date: str
    generated_at: str
    sales_total: Money
    sales_count: int
    cash_sales: Money
    visa_sales: Money
    credit_sales: Money
    returns_total: Money
    expenses_total: Money
    closed_shifts: tuple[DailyClosedShift, ...]
    low_stock_count: int
    expiring_count: int
    expiry_warning_days: int

    @property
    def over_short_total(self) -> Money:
        return Money.sum(shift.variance for shift in self.closed_shifts)

    @property
    def counted_cash_total(self) -> Money:
        return Money.sum(shift.counted_cash for shift in self.closed_shifts)

    @property
    def expected_cash_total(self) -> Money:
        return Money.sum(shift.expected_cash for shift in self.closed_shifts)


@dataclass(frozen=True, slots=True)
class MergedBranchSummary:
    """Combined totals for one or more exported branch summaries."""

    branches: tuple[DailyReport, ...]
    sales_total: Money
    cash_sales: Money
    visa_sales: Money
    credit_sales: Money
    returns_total: Money
    expenses_total: Money
    low_stock_count: int
    expiring_count: int
    expected_cash_total: Money
    counted_cash_total: Money
    over_short_total: Money

    @property
    def branch_count(self) -> int:
        return len(self.branches)


def _variance_text(variance: Money) -> str:
    if variance > Money.zero():
        return f"زيادة {money_text(variance)} ج.م"
    if variance < Money.zero():
        return f"نقص {money_text(-variance)} ج.م"
    return "مطابق 0.00 ج.م"


def format_daily_report(report: DailyReport) -> str:
    """Render the shareable Arabic report text for WhatsApp/Telegram."""
    branch = report.branch_name.strip() or "صيدلية"
    lines = [
        f"*{branch}*",
        f"التقرير اليومي — {report.business_date}",
        f"إجمالي المبيعات: {money_text(report.sales_total)} ج.م ({report.sales_count} فاتورة)",
        (
            f"نقدي: {money_text(report.cash_sales)} ج.م | "
            f"فيزا: {money_text(report.visa_sales)} ج.م | "
            f"آجل: {money_text(report.credit_sales)} ج.م"
        ),
        f"إجمالي المرتجعات: {money_text(report.returns_total)} ج.م",
        f"المصروفات: {money_text(report.expenses_total)} ج.م",
        "الورديات المغلقة:",
    ]
    if not report.closed_shifts:
        lines.append("- لا توجد ورديات مغلقة")
    else:
        for shift in report.closed_shifts:
            user = shift.user_name.strip() or "مستخدم"
            lines.append(
                f"- {user} (وردية #{shift.shift_id}): "
                f"صافي الدرج المتوقع {money_text(shift.expected_cash)} ج.م | "
                f"المعدود {money_text(shift.counted_cash)} ج.م | "
                f"الزيادة/النقص: {_variance_text(shift.variance)}"
            )
        lines.append(
            f"إجمالي صافي الدرج المتوقع: {money_text(report.expected_cash_total)} ج.م | "
            f"المعدود: {money_text(report.counted_cash_total)} ج.م | "
            f"إجمالي الزيادة/النقص: {_variance_text(report.over_short_total)}"
        )
    lines.extend(
        [
            f"نواقص المخزون: {report.low_stock_count} صنف",
            (
                f"أصناف قاربت على الانتهاء (خلال {report.expiry_warning_days} يوم): "
                f"{report.expiring_count} صنف"
            ),
        ]
    )
    return "\n".join(lines)


def format_merged_summary(merged: MergedBranchSummary) -> str:
    """Render the combined multi-branch summary shown by the merge dialog."""
    lines = [
        f"عدد الفروع: {merged.branch_count}",
        f"إجمالي المبيعات: {money_text(merged.sales_total)} ج.م",
        (
            f"نقدي: {money_text(merged.cash_sales)} ج.م | "
            f"فيزا: {money_text(merged.visa_sales)} ج.م | "
            f"آجل: {money_text(merged.credit_sales)} ج.م"
        ),
        f"إجمالي المرتجعات: {money_text(merged.returns_total)} ج.م",
        f"المصروفات: {money_text(merged.expenses_total)} ج.م",
        (
            f"إجمالي صافي الدرج المتوقع: {money_text(merged.expected_cash_total)} ج.م | "
            f"المعدود: {money_text(merged.counted_cash_total)} ج.م | "
            f"إجمالي الزيادة/النقص: {_variance_text(merged.over_short_total)}"
        ),
        (
            f"نواقص المخزون: {merged.low_stock_count} صنف | "
            f"قاربت على الانتهاء: {merged.expiring_count} صنف"
        ),
    ]
    return "\n".join(lines)


def _shift_payload(shift: DailyClosedShift) -> dict[str, object]:
    return {
        "shift_id": shift.shift_id,
        "user_name": shift.user_name,
        "opening_float": str(shift.opening_float),
        "expected_cash": str(shift.expected_cash),
        "counted_cash": str(shift.counted_cash),
        "variance": str(shift.variance),
    }


def branch_summary_payload(report: DailyReport) -> dict[str, object]:
    """Convert a report to a JSON-serialisable branch summary dictionary."""
    return {
        "schema": BRANCH_SUMMARY_SCHEMA,
        "branch_name": report.branch_name,
        "business_date": report.business_date,
        "generated_at": report.generated_at,
        "sales_total": str(report.sales_total),
        "sales_count": report.sales_count,
        "cash_sales": str(report.cash_sales),
        "visa_sales": str(report.visa_sales),
        "credit_sales": str(report.credit_sales),
        "returns_total": str(report.returns_total),
        "expenses_total": str(report.expenses_total),
        "closed_shifts": [_shift_payload(shift) for shift in report.closed_shifts],
        "low_stock_count": report.low_stock_count,
        "expiring_count": report.expiring_count,
        "expiry_warning_days": report.expiry_warning_days,
    }


def branch_summary_json(report: DailyReport) -> str:
    return json.dumps(branch_summary_payload(report), ensure_ascii=False, indent=2)


def export_branch_summary_file(path: Path, report: DailyReport) -> None:
    path.write_text(branch_summary_json(report) + "\n", encoding="utf-8")


def _require_str(data: dict[str, object], key: str, *, allow_empty: bool = False) -> str:
    value = data.get(key)
    if not isinstance(value, str):
        raise ValidationError(f"ملف ملخص الفرع غير صالح: الحقل {key} مفقود")
    if not allow_empty and not value.strip():
        raise ValidationError(f"ملف ملخص الفرع غير صالح: الحقل {key} فارغ")
    return value


def _require_int(data: dict[str, object], key: str) -> int:
    value = data.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValidationError(f"ملف ملخص الفرع غير صالح: الحقل {key} يجب أن يكون عددًا صحيحًا")
    if value < 0:
        raise ValidationError(f"ملف ملخص الفرع غير صالح: الحقل {key} لا يكون سالبًا")
    return value


def _require_money(data: dict[str, object], key: str) -> Money:
    raw = data.get(key)
    if not isinstance(raw, str) or not raw.strip():
        raise ValidationError(f"ملف ملخص الفرع غير صالح: الحقل {key} مفقود")
    try:
        return Money(Decimal(raw.strip()))
    except (InvalidOperation, ValueError, ArithmeticError) as exc:
        raise ValidationError(f"ملف ملخص الفرع غير صالح: قيمة {key} ليست مبلغًا") from exc


def _parse_shift(raw: object) -> DailyClosedShift:
    if not isinstance(raw, dict):
        raise ValidationError("ملف ملخص الفرع غير صالح: بيانات الوردية غير صحيحة")
    data = cast(dict[str, object], raw)
    return DailyClosedShift(
        shift_id=_require_int(data, "shift_id"),
        user_name=_require_str(data, "user_name", allow_empty=True),
        opening_float=_require_money(data, "opening_float"),
        expected_cash=_require_money(data, "expected_cash"),
        counted_cash=_require_money(data, "counted_cash"),
        variance=_require_money(data, "variance"),
    )


def _parse_business_date(value: str) -> str:
    try:
        date.fromisoformat(value)
    except ValueError as exc:
        raise ValidationError("ملف ملخص الفرع غير صالح: التاريخ غير صحيح") from exc
    return value


def daily_report_from_payload(data: dict[str, object]) -> DailyReport:
    """Validate and parse a branch summary dictionary."""
    schema = data.get("schema")
    if schema != BRANCH_SUMMARY_SCHEMA:
        raise ValidationError(
            "ملف ملخص الفرع غير صالح: إصدار الملف غير مدعوم — استخدم «تصدير ملخص الفرع»"
        )
    raw_shifts = data.get("closed_shifts")
    if not isinstance(raw_shifts, list):
        raise ValidationError("ملف ملخص الفرع غير صالح: قائمة الورديات مفقودة")
    closed_shifts = tuple(_parse_shift(item) for item in cast(list[object], raw_shifts))
    return DailyReport(
        branch_name=_require_str(data, "branch_name"),
        business_date=_parse_business_date(_require_str(data, "business_date")),
        generated_at=_require_str(data, "generated_at", allow_empty=True),
        sales_total=_require_money(data, "sales_total"),
        sales_count=_require_int(data, "sales_count"),
        cash_sales=_require_money(data, "cash_sales"),
        visa_sales=_require_money(data, "visa_sales"),
        credit_sales=_require_money(data, "credit_sales"),
        returns_total=_require_money(data, "returns_total"),
        expenses_total=_require_money(data, "expenses_total"),
        closed_shifts=closed_shifts,
        low_stock_count=_require_int(data, "low_stock_count"),
        expiring_count=_require_int(data, "expiring_count"),
        expiry_warning_days=_require_int(data, "expiry_warning_days"),
    )


def parse_branch_summary(text: str) -> DailyReport:
    """Parse branch summary JSON text, raising an Arabic ValidationError."""
    try:
        loaded: object = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValidationError("ملف ملخص الفرع غير صالح: تعذر قراءة JSON") from exc
    if not isinstance(loaded, dict):
        raise ValidationError("ملف ملخص الفرع غير صالح: المتوقع كائن JSON")
    return daily_report_from_payload(cast(dict[str, object], loaded))


def parse_branch_summary_file(path: Path) -> DailyReport:
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError) as exc:
        raise ValidationError(f"تعذر قراءة ملف ملخص الفرع: {path.name}") from exc
    return parse_branch_summary(text)


def merge_branch_summaries(reports: Sequence[DailyReport]) -> MergedBranchSummary:
    """Combine branch summaries while rejecting duplicate branch/date pairs."""
    if not reports:
        raise ValidationError("لا توجد ملخصات فروع للدمج")
    seen: set[tuple[str, str]] = set()
    for report in reports:
        key = (report.branch_name.strip(), report.business_date)
        if key in seen:
            raise ValidationError(
                f"ملخص مكرر للفرع {key[0]} بتاريخ {key[1]}؛ احذف الملف المكرر قبل الدمج"
            )
        seen.add(key)
    branches = tuple(reports)
    return MergedBranchSummary(
        branches=branches,
        sales_total=Money.sum(report.sales_total for report in branches),
        cash_sales=Money.sum(report.cash_sales for report in branches),
        visa_sales=Money.sum(report.visa_sales for report in branches),
        credit_sales=Money.sum(report.credit_sales for report in branches),
        returns_total=Money.sum(report.returns_total for report in branches),
        expenses_total=Money.sum(report.expenses_total for report in branches),
        low_stock_count=sum(report.low_stock_count for report in branches),
        expiring_count=sum(report.expiring_count for report in branches),
        expected_cash_total=Money.sum(report.expected_cash_total for report in branches),
        counted_cash_total=Money.sum(report.counted_cash_total for report in branches),
        over_short_total=Money.sum(report.over_short_total for report in branches),
    )


def _phone_digits(phone: str) -> str:
    digits = "".join(character for character in phone if character.isdigit())
    if digits.startswith("00"):
        digits = digits[2:]
    elif digits.startswith("0"):
        digits = "20" + digits[1:]
    elif len(digits) == 10 and digits.startswith("1"):
        digits = "20" + digits
    return digits


def whatsapp_report_url(message: str, phone: str = "") -> str:
    """Build a ``wa.me`` share link with an optional destination number."""
    text = urllib.parse.quote(message, safe="")
    digits = _phone_digits(phone)
    if digits:
        return f"https://wa.me/{digits}?text={text}"
    return f"https://wa.me/?text={text}"


def send_telegram_message(
    token: str,
    chat_id: str,
    text: str,
    *,
    timeout: float = TELEGRAM_TIMEOUT_SECONDS,
) -> None:
    """Send ``text`` through the Telegram Bot API, raising ValidationError."""
    token = token.strip()
    chat_id = chat_id.strip()
    if not token or not chat_id:
        raise ValidationError(
            "أضف رمز بوت Telegram ومعرّف المحادثة من الإعدادات أولًا"
        )
    if not text.strip():
        raise ValidationError("نص التقرير فارغ")
    url = f"{TELEGRAM_API_BASE}/bot{token}/sendMessage"
    body = urllib.parse.urlencode(
        {"chat_id": chat_id, "text": text, "disable_web_page_preview": "true"}
    ).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw: object = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            payload = json.loads(exc.read().decode("utf-8"))
            if isinstance(payload, dict):
                description = cast(dict[str, object], payload).get("description")
                if isinstance(description, str):
                    detail = f" — {description}"
        except (OSError, ValueError, UnicodeError):
            detail = ""
        raise ValidationError(
            f"تعذر إرسال التقرير إلى Telegram (رمز {exc.code}){detail}"
        ) from exc
    except (urllib.error.URLError, OSError, TimeoutError, ValueError, UnicodeError) as exc:
        raise ValidationError(f"تعذر الاتصال بخادم Telegram: {exc}") from exc
    if not isinstance(raw, dict) or not cast(dict[str, object], raw).get("ok"):
        description = ""
        if isinstance(raw, dict):
            value = cast(dict[str, object], raw).get("description")
            if isinstance(value, str):
                description = f": {value}"
        raise ValidationError(f"رفض خادم Telegram إرسال التقرير{description}")


__all__ = [
    "BRANCH_SUMMARY_SCHEMA",
    "DailyClosedShift",
    "DailyReport",
    "MergedBranchSummary",
    "branch_summary_json",
    "branch_summary_payload",
    "daily_report_from_payload",
    "export_branch_summary_file",
    "format_daily_report",
    "format_merged_summary",
    "merge_branch_summaries",
    "parse_branch_summary",
    "parse_branch_summary_file",
    "send_telegram_message",
    "whatsapp_report_url",
]
