"""UI tests for sharing the daily report and merging branch JSON files."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication
from tests.support import add_product, open_shift, stock_in

from pharmadesk.application.daily_report import (
    export_branch_summary_file,
    format_daily_report,
    parse_branch_summary_file,
)
from pharmadesk.application.permissions import Actor
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.ui import daily_report_dialog as daily_dialog_module
from pharmadesk.ui.daily_report_dialog import (
    DailyReportDialog,
    MergeBranchReportsDialog,
)
from pharmadesk.ui.pages import reports as reports_module
from pharmadesk.ui.pages.reports import ReportsPage


def _app(container: object) -> AppContainer:
    assert isinstance(container, AppContainer)
    return container


def _actor(admin: object) -> Actor:
    assert isinstance(admin, Actor)
    return admin


def _seed(app: AppContainer, actor: Actor) -> None:
    app.settings.update(
        actor,
        {
            "pharmacy.name": "صيدلية النور",
            "daily_report.branch_name": "فرع المنصورة",
            "daily_report.whatsapp_phone": "01012345678",
            "daily_report.telegram_bot_token": "TOKEN-UI",
            "daily_report.telegram_chat_id": "777",
        },
    )
    product = add_product(
        app, actor, name="باراسيتامول", barcode="940001", price="100.00", min_stock="2"
    )
    stock_in(app, actor, product, qty="10", cost="40.00", batch_no="UI-1")
    open_shift(app, actor, opening_float="200.00")
    cart = app.pos.new_cart()
    app.pos.scan(actor, cart, "940001", Quantity("1"))
    app.sales.post_sale(actor, cart, payment_type="cash", tendered=Money("100.00"))


def test_daily_report_dialog_shows_and_shares_report(
    qtbot: object,
    container: object,
    admin: object,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _app(container)
    actor = _actor(admin)
    _seed(app, actor)
    report = app.reports.daily_report(actor)

    dialog = DailyReportDialog(app)
    qtbot.addWidget(dialog)  # type: ignore[attr-defined]
    assert dialog.report is not None
    assert dialog.message_edit.toPlainText() == format_daily_report(report)
    assert "إجمالي المبيعات: 100.00 ج.م (1 فاتورة)" in dialog.message
    assert dialog.copy_button.text() == "نسخ التقرير"
    assert dialog.whatsapp_button.text() == "مشاركة واتساب"
    assert dialog.telegram_button.text() == "إرسال Telegram"
    assert dialog.export_button.text() == "تصدير ملخص الفرع (JSON)"
    assert dialog.merge_button.text() == "دمج ملخصات الفروع"

    dialog._copy_report()
    clipboard = QApplication.clipboard()
    assert clipboard is not None
    assert clipboard.text() == dialog.message

    opened: list[str] = []

    class _FakeDesktopServices:
        @staticmethod
        def openUrl(url: object) -> bool:
            opened.append(str(url.toString()))
            return True

    monkeypatch.setattr(daily_dialog_module, "QDesktopServices", _FakeDesktopServices)
    dialog._open_whatsapp()
    assert len(opened) == 1
    assert opened[0].startswith("https://wa.me/201012345678?text=")
    assert "تم فتح واتساب" in dialog.status_label.text()

    sent: dict[str, str] = {}

    def fake_send(token: str, chat_id: str, text: str, *, timeout: float = 15.0) -> None:
        sent.update(token=token, chat_id=chat_id, text=text, timeout=str(timeout))

    monkeypatch.setattr(
        "pharmadesk.application.report_service.send_telegram_message", fake_send
    )
    dialog._send_telegram()
    assert sent["token"] == "TOKEN-UI"
    assert sent["chat_id"] == "777"
    assert sent["text"] == dialog.message
    assert "Telegram" in dialog.status_label.text()

    export_path = tmp_path / "out.json"
    monkeypatch.setattr(
        daily_dialog_module.QFileDialog,
        "getSaveFileName",
        lambda *args, **kwargs: (str(export_path), "JSON (*.json)"),
    )
    dialog._export_json()
    assert export_path.exists()
    assert parse_branch_summary_file(export_path) == report
    assert "تم تصدير ملخص الفرع" in dialog.status_label.text()


def test_merge_branch_reports_dialog_loads_multiple_files(
    qtbot: object,
    container: object,
    admin: object,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _app(container)
    actor = _actor(admin)
    _seed(app, actor)
    report = app.reports.daily_report(actor)
    second = replace(report, branch_name="فرع طنطا", closed_shifts=())
    first_path = tmp_path / "mansoura.json"
    second_path = tmp_path / "tanta.json"
    export_branch_summary_file(first_path, report)
    export_branch_summary_file(second_path, second)

    dialog = MergeBranchReportsDialog(app)
    qtbot.addWidget(dialog)  # type: ignore[attr-defined]
    assert dialog.table.rowCount() == 0
    monkeypatch.setattr(
        daily_dialog_module.QFileDialog,
        "getOpenFileNames",
        lambda *args, **kwargs: ([str(first_path), str(second_path)], "JSON (*.json)"),
    )
    dialog._choose_files()

    assert dialog.merged is not None
    assert dialog.merged.branch_count == 2
    assert dialog.merged.sales_total == Money("200.00")
    assert dialog.table.rowCount() == 2
    assert "إجمالي المبيعات: 200.00 ج.م" in dialog.totals_label.text()
    assert [branch.branch_name for branch in dialog.merged.branches] == [
        "فرع المنصورة",
        "فرع طنطا",
    ]
    assert "2 ملخص" in dialog.status_label.text()

    dialog._clear()
    assert dialog.merged is None
    assert dialog.table.rowCount() == 0


def test_reports_page_has_daily_share_export_and_merge_actions(
    qtbot: object,
    container: object,
    admin: object,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _app(container)
    actor = _actor(admin)
    _seed(app, actor)
    page = ReportsPage(app)
    qtbot.addWidget(page)  # type: ignore[attr-defined]

    assert page.daily_button.text() == "مشاركة تقرير اليوم (واتساب / Telegram)"
    assert page.daily_export_button.text() == "تصدير ملخص الفرع (JSON)"
    assert page.merge_button.text() == "دمج ملخصات الفروع"

    target = tmp_path / "page-export.json"
    monkeypatch.setattr(
        reports_module.QFileDialog,
        "getSaveFileName",
        lambda *args, **kwargs: (str(target), "JSON (*.json)"),
    )
    page._export_daily_json()
    assert target.exists()
    assert parse_branch_summary_file(target) == app.reports.daily_report(actor)
