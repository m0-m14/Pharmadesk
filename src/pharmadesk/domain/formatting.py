"""Pure display formatting shared by the UI and the print layer.

These helpers contain no Qt, database or application-service imports so the
receipt document builder can share one formatting convention with the screens
without depending on the UI layer.
"""

from __future__ import annotations

from decimal import Decimal

from pharmadesk.domain.discount import discount_bp_text
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity


def money_text(value: Money) -> str:
    return f"{value.amount:,.2f}"


def unit_money_text(value: Money) -> str:
    """Format unit prices and unit costs with 4 decimal places (OD-27)."""
    return f"{value.amount:,.4f}"


def qty_text(value: Quantity) -> str:
    text = f"{value.amount:.3f}"
    trimmed = text.rstrip("0").rstrip(".")
    return trimmed or "0"


def percent_text(value: Decimal) -> str:
    return f"{value:.2f}%"


def supplier_offer_text(supplier_name: str, discount_bp: int) -> str:
    """One-line best-offer summary used in planning tables."""
    return f"{supplier_name} — خصم {discount_bp_text(discount_bp)}"


def offer_source_text(source: str) -> str:
    return {
        "purchase": "فاتورة شراء",
        "manual": "إدخال يدوي",
    }.get(source, source)


def direction_text(direction: str) -> str:
    return "إيداع" if direction == "in" else "سحب"


def receipt_method_text(method: str) -> str:
    return {
        "cash": "نقدي",
        "card": "بطاقة",
        "wallet": "محفظة إلكترونية",
        "instapay": "إنستاباي",
        "transfer": "تحويل بنكي",
    }.get(method, method)


def receipt_source_text(source: str) -> str:
    return {
        "sale": "بيع نقدي",
        "credit_down_payment": "دفعة مقدمة من بيع آجل",
        "collection": "تحصيل مديونية",
    }.get(source, source)


def cash_category_text(category: str) -> str:
    return {
        "sale": "مبيعات نقدية",
        "sale_down_payment": "دفعات مقدمة لبيع آجل",
        "customer_collection": "تحصيل مديونيات",
        "sale_return": "مرتجع نقدي",
        "sale_return_reversal": "عكس مرتجع نقدي",
        "sale_void": "إلغاء فاتورة نقدية",
        "supplier_payment": "سداد مورد",
        "supplier_payment_reversal": "عكس سداد مورد",
        "supplier_credit_refund": "استرداد رصيد دائن",
        "expense": "مصروفات",
        "adjustment": "تسوية نقدية",
    }.get(category, category)


def payment_text(payment_type: str) -> str:
    return {"cash": "نقدي", "credit": "آجل"}.get(payment_type, payment_type)


def refund_mode_text(mode: str) -> str:
    return {
        "cash": "استرداد نقدي",
        "credit_note": "إشعار دائن",
        "original": "إرجاع بنفس وسيلة الدفع الأصلية",
    }.get(mode, mode)


def ledger_entry_text(entry_type: str) -> str:
    return {
        "opening": "رصيد افتتاحي",
        "sale": "فاتورة بيع",
        "return": "مرتجع بيع",
        "return_reversal": "عكس مرتجع بيع",
        "void": "إلغاء فاتورة",
        "payment": "تحصيل دفعة",
        "writeoff": "إعدام مديونية",
        "purchase": "فاتورة شراء",
        "payment_reversal": "عكس سداد",
        "credit_refund": "استرداد رصيد دائن",
        "adjustment": "تسوية",
    }.get(entry_type, entry_type)


def movement_type_text(movement_type: str) -> str:
    return {
        "import_opening": "رصيد أول المدة",
        "adjustment": "تسوية مخزون",
        "expiry_writeoff": "إعدام صلاحية",
        "shortage_settlement": "تسوية عجز",
        "purchase": "شراء",
        "purchase_return": "مرتجع شراء",
        "purchase_return_reversal": "عكس مرتجع شراء",
        "sale": "بيع",
        "sale_void": "إلغاء فاتورة بيع",
        "sale_return": "مرتجع بيع",
        "sale_return_reversal": "عكس مرتجع بيع",
        "stocktake_gain": "زيادة جرد",
        "stocktake_loss": "عجز جرد",
    }.get(movement_type, movement_type)


def priority_text(priority: str) -> str:
    return {
        "out": "نافد",
        "low": "تحت الحد",
        "review": "يحتاج مراجعة",
    }.get(priority, priority)


def cost_source_text(source: str) -> str:
    return {
        "last_purchase": "آخر سعر شراء",
        "wac": "متوسط التكلفة",
        "none": "لا يوجد سعر مسجل",
        "": "غير معروض",
    }.get(source, source)


def status_text(status: str) -> str:
    return {
        "posted": "مرحّلة",
        "draft": "مسودة",
        "void": "ملغاة",
        "returned": "مرتجعة",
        "reversed": "معكوس",
        "voided": "ملغى",
        "active": "نشط",
        "expired": "منتهية",
        "writeoff": "معدومة",
        "quarantined": "محجورة",
        "depleted": "مستنفدة",
        "shortage": "عجز",
        "open": "مفتوحة",
        "closed": "مغلقة",
        "paid": "مدفوعة",
        "partial": "جزئية",
        "unpaid": "غير مدفوعة",
        "valid": "صالح",
        "error": "خطأ",
        "duplicate": "مكرر",
        "staged": "معاينة",
        "committed": "معتمد",
        "created": "أُنشئ",
        "updated": "حُدّث",
        "skipped": "تم تجاهله",
    }.get(status, status)


__all__ = [
    "cash_category_text",
    "cost_source_text",
    "direction_text",
    "discount_bp_text",
    "ledger_entry_text",
    "money_text",
    "movement_type_text",
    "offer_source_text",
    "payment_text",
    "percent_text",
    "priority_text",
    "qty_text",
    "receipt_method_text",
    "receipt_source_text",
    "refund_mode_text",
    "status_text",
    "supplier_offer_text",
    "unit_money_text",
]
