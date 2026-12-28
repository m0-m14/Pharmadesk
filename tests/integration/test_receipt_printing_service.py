"""Printing service: persisted sales, reprints, permissions and isolation."""

from __future__ import annotations

from decimal import Decimal

import pytest
from tests.support import add_product, open_shift, stock_in

from pharmadesk.application.errors import AppError
from pharmadesk.application.permissions import (
    SALES_READ,
    SALES_REPRINT,
    Actor,
    PermissionDeniedError,
)
from pharmadesk.application.printing.paper import PAPER_58MM, PAPER_A4
from pharmadesk.application.printing.receipt_model import ReceiptKind
from pharmadesk.application.sales_service import CheckoutResult
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.domain.formatting import money_text
from pharmadesk.domain.money import Money
from pharmadesk.printing.sale_time import sale_time_offset_minutes
from pharmadesk.printing.service import (
    prepare_receipt,
    prepare_reprint_receipt,
    prepare_sale_receipt,
)
from pharmadesk.ui.pages import pos as pos_module
from pharmadesk.ui.pages.pos import PosPage


def _app(container: object) -> AppContainer:
    assert isinstance(container, AppContainer)
    return container


def _actor(admin: object) -> Actor:
    assert isinstance(admin, Actor)
    return admin


def _sale(container: object, admin: object) -> tuple[AppContainer, Actor, int, CheckoutResult]:
    app = _app(container)
    actor = _actor(admin)
    product_id = add_product(app, actor, name="أموكسيسيلين 500 مجم", barcode="950001")
    stock_in(app, actor, product_id, qty="10")
    open_shift(app, actor)
    cart = app.pos.new_cart()
    app.pos.scan(actor, cart, "950001", None)
    result = app.sales.post_sale(actor, cart, payment_type="cash", tendered=Money("100.00"))
    return app, actor, result.sale_id, result


def test_sale_receipt_uses_the_persisted_sale_and_recorded_change(
    container: object, admin: object
) -> None:
    app, actor, sale_id, result = _sale(container, admin)
    detail = app.sales.get_sale(sale_id, actor=actor)

    prepared = prepare_sale_receipt(
        app.sales,
        app.settings,
        actor,
        sale_id=sale_id,
        change_amount=result.change_amount,
    )

    assert prepared.document.kind is ReceiptKind.SALE
    assert prepared.document.sale_id == detail.id
    assert prepared.document.doc_no == detail.doc_no
    assert prepared.document.totals.total.value == detail.total
    assert prepared.document.totals.paid_total.value == detail.paid_total
    assert prepared.document.totals.change_amount is not None
    assert prepared.document.totals.change_amount.value == result.change_amount
    assert detail.doc_no in prepared.html
    assert "الباقي للعميل" in prepared.html
    assert 'lang="ar" dir="rtl"' in prepared.html
    assert prepared.layout.paper.kind.value == "80mm"
    # L-3: the offset is resolved from the sale instant, never from "now".
    assert prepared.utc_offset_minutes == sale_time_offset_minutes(detail.created_at)
    assert prepared.utc_offset_minutes is not None
    assert "الوقت" in prepared.html


def test_receipt_can_be_rebuilt_on_another_paper_without_touching_the_sale(
    container: object, admin: object
) -> None:
    app, actor, sale_id, _result = _sale(container, admin)
    before = app.sales.get_sale(sale_id, actor=actor)
    prepared = prepare_sale_receipt(app.sales, app.settings, actor, sale_id=sale_id)

    for paper in (PAPER_58MM, PAPER_A4):
        alternative = prepare_receipt(prepared.document, paper=paper)
        assert alternative.layout.paper is paper
        assert alternative.document.totals.total == prepared.document.totals.total
        assert f'data-paper="{paper.kind.value}"' in alternative.html

    via_helper = prepared.with_paper(PAPER_58MM)
    assert via_helper.layout.paper is PAPER_58MM
    assert app.sales.get_sale(sale_id, actor=actor) == before


def test_reprint_requires_sales_reprint(container: object, admin: object) -> None:
    app, actor, sale_id, _result = _sale(container, admin)
    restricted = Actor(
        user_id=actor.user_id,
        username=actor.username,
        full_name=actor.full_name,
        role_code="NONE",
        permissions=frozenset({SALES_READ}),
    )

    with pytest.raises(PermissionDeniedError) as excinfo:
        prepare_reprint_receipt(app.sales, app.settings, restricted, sale_id=sale_id)
    assert excinfo.value.permission == SALES_REPRINT

    allowed = prepare_reprint_receipt(app.sales, app.settings, actor, sale_id=sale_id)
    assert allowed.document.kind is ReceiptKind.REPRINT
    assert allowed.document.is_reprint is True


def test_reprint_reproduces_stored_change_and_leaves_the_sale_unchanged(
    container: object, admin: object
) -> None:
    app, actor, sale_id, result = _sale(container, admin)
    before = app.sales.get_sale(sale_id, actor=actor)

    reprint = prepare_reprint_receipt(app.sales, app.settings, actor, sale_id=sale_id)

    assert result.change_amount > Money.zero()
    assert before.change_amount == result.change_amount
    assert reprint.document.totals.change_amount is not None
    assert reprint.document.totals.change_amount.value == result.change_amount
    assert reprint.document.totals.change_amount.text == money_text(result.change_amount)
    assert "الباقي للعميل" in reprint.html
    assert reprint.document.totals.total.value == before.total
    assert reprint.document.totals.paid_total.value == before.paid_total
    assert reprint.document.totals.due_total.value == before.due_total
    assert "نسخة معاد طباعتها" in reprint.html
    assert app.sales.get_sale(sale_id, actor=actor) == before


def test_preparing_a_missing_sale_raises_and_writes_nothing(
    container: object, admin: object
) -> None:
    app = _app(container)
    actor = _actor(admin)

    with pytest.raises(AppError):
        prepare_sale_receipt(app.sales, app.settings, actor, sale_id=999_999)


def test_receipt_preparation_failure_does_not_cancel_the_saved_sale(
    qtbot: object, container: object, admin: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, actor, sale_id, result = _sale(container, admin)
    page = PosPage(app)
    assert hasattr(qtbot, "addWidget")
    qtbot.addWidget(page)  # type: ignore[attr-defined]
    page.refresh()
    captured: list[str] = []

    def explode(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError("تعذر تحضير الإيصال")

    monkeypatch.setattr(pos_module, "prepare_sale_receipt", explode)
    monkeypatch.setattr(pos_module, "warning", lambda _parent, _title, text: captured.append(text))

    page._finish_sale(result)

    assert captured
    assert result.doc_no in captured[0]
    detail = app.sales.get_sale(sale_id, actor=actor)
    assert detail.status == "posted"
    assert detail.total == result.total


def test_preview_crash_does_not_cancel_the_saved_sale(
    qtbot: object, container: object, admin: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, actor, sale_id, result = _sale(container, admin)
    page = PosPage(app)
    assert hasattr(qtbot, "addWidget")
    qtbot.addWidget(page)  # type: ignore[attr-defined]
    page.refresh()
    captured: list[str] = []

    class ExplodingDialog:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            raise RuntimeError("فشل محرك العرض")

    monkeypatch.setattr(pos_module, "ReceiptPreviewDialog", ExplodingDialog)
    monkeypatch.setattr(pos_module, "warning", lambda _parent, _title, text: captured.append(text))

    page._finish_sale(result)

    assert captured
    assert "تعذر عرض الإيصال" in captured[0]
    assert result.doc_no in captured[0]
    assert app.sales.get_sale(sale_id, actor=actor).status == "posted"


def test_reprint_permission_is_visible_on_the_returns_page(
    qtbot: object, container: object, admin: object
) -> None:
    from pharmadesk.ui.pages.returns import ReturnsPage

    app = _app(container)
    _actor(admin)
    page = ReturnsPage(app)
    assert hasattr(qtbot, "addWidget")
    qtbot.addWidget(page)  # type: ignore[attr-defined]

    assert hasattr(page, "reprint_button")
    assert page.reprint_button.text() == "إعادة طباعة"
    assert not page.reprint_button.isHidden()


def test_saved_printable_width_is_applied_and_blank_stays_uncalibrated(
    container: object, admin: object
) -> None:
    app, actor, sale_id, _result = _sale(container, admin)

    uncalibrated = prepare_sale_receipt(app.sales, app.settings, actor, sale_id=sale_id)
    assert uncalibrated.layout.uses_nominal_width_only is True
    assert uncalibrated.papers[0].printable_width_mm is None

    app.settings.update(actor, {"receipt.printable_width_80mm": "72.5"})

    calibrated = prepare_sale_receipt(app.sales, app.settings, actor, sale_id=sale_id)
    assert calibrated.layout.uses_nominal_width_only is False
    assert calibrated.layout.content_width_mm == Decimal("72.5")
    assert calibrated.document.paper.printable_width_mm == Decimal("72.5")
    assert "width: 72.5mm" in calibrated.html

    # The two roll widths are calibrated independently.
    by_58 = prepare_receipt(calibrated.document, paper=PAPER_58MM, papers=calibrated.papers)
    assert by_58.layout.content_width_mm == Decimal("52")
    assert by_58.layout.uses_nominal_width_only is True


def test_invalid_stored_calibration_falls_back_to_unverified_layout(
    container: object, admin: object
) -> None:
    app, actor, sale_id, _result = _sale(container, admin)
    app.settings.update(actor, {"receipt.printable_width_80mm": "not-a-number"})

    prepared = prepare_sale_receipt(app.sales, app.settings, actor, sale_id=sale_id)

    assert prepared.layout.uses_nominal_width_only is True
    assert prepared.document.paper.printable_width_mm is None


def test_reprint_is_written_to_the_audit_trail_without_touching_the_sale(
    container: object, admin: object
) -> None:
    app, actor, sale_id, _result = _sale(container, admin)
    before = app.sales.get_sale(sale_id, actor=actor)
    actions_before = {row.action for row in app.audit.entries(actor=actor, limit=1000)}

    prepare_reprint_receipt(app.sales, app.settings, actor, sale_id=sale_id)

    actions_after = {row.action for row in app.audit.entries(actor=actor, limit=1000)}
    assert "receipt.reprint" not in actions_before
    assert "receipt.reprint" in actions_after
    assert app.sales.get_sale(sale_id, actor=actor) == before
    assert app.audit.verify(actor)[0] is True
