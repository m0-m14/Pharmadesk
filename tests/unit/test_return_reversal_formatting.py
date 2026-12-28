"""Return reversal labels and admin-only default permissions."""

from __future__ import annotations

from pharmadesk.application.permissions import (
    PERMISSION_LABELS,
    PURCHASES_RETURN_REVERSE,
    ROLE_PERMISSIONS,
    SALES_RETURN_REVERSE,
)
from pharmadesk.application.purchasing_service import statement_entry_label
from pharmadesk.domain.formatting import (
    cash_category_text,
    ledger_entry_text,
    refund_mode_text,
    status_text,
)
from pharmadesk.ui import formatting as ui_formatting


def test_reversal_arabic_labels_are_shared_with_the_ui() -> None:
    assert status_text("reversed") == "معكوس"
    assert refund_mode_text("cash") == "استرداد نقدي"
    assert refund_mode_text("credit_note") == "إشعار دائن"
    assert cash_category_text("sale_return_reversal") == "عكس مرتجع نقدي"
    assert ledger_entry_text("return_reversal") == "عكس مرتجع بيع"
    assert statement_entry_label("return_reversal") == "عكس مرتجع شراء"

    assert ui_formatting.status_text is status_text
    assert ui_formatting.refund_mode_text is refund_mode_text
    assert ui_formatting.cash_category_text is cash_category_text
    assert ui_formatting.ledger_entry_text is ledger_entry_text


def test_reverse_return_permissions_are_admin_only_by_default() -> None:
    assert PERMISSION_LABELS[SALES_RETURN_REVERSE] == "عكس مرتجع بيع"
    assert PERMISSION_LABELS[PURCHASES_RETURN_REVERSE] == "عكس مرتجع شراء"
    admin = ROLE_PERMISSIONS["ADMIN"]
    assert SALES_RETURN_REVERSE in admin
    assert PURCHASES_RETURN_REVERSE in admin
    for role_code, permissions in ROLE_PERMISSIONS.items():
        if role_code == "ADMIN":
            continue
        assert SALES_RETURN_REVERSE not in permissions, role_code
        assert PURCHASES_RETURN_REVERSE not in permissions, role_code
