"""Responsive UI regression tests for all dialogs and shared widgets."""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import cast

import pytest
from PySide6.QtCore import QPoint, QRect, QSize, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QAbstractButton,
    QApplication,
    QComboBox,
    QDialog,
    QFormLayout,
    QLabel,
    QLineEdit,
    QScrollArea,
    QSizePolicy,
    QSplitter,
    QTableWidget,
    QWidget,
)
from tests.support import add_customer, add_product, add_supplier, open_shift, stock_in

import pharmadesk.__main__ as main_module
from pharmadesk.application.backup_service import BackupInfo
from pharmadesk.application.permissions import Actor
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.ui import responsive
from pharmadesk.ui.daily_report_dialog import (
    DailyReportDialog,
    MergeBranchReportsDialog,
)
from pharmadesk.ui.license_dialog import LicenseDialog
from pharmadesk.ui.login import LoginDialog
from pharmadesk.ui.main_window import (
    SIDEBAR_AUTO_COMPACT_WIDTH,
    SIDEBAR_WIDTHS,
    MainWindow,
)
from pharmadesk.ui.pages.backup import CreateBackupDialog, RestoreDialog
from pharmadesk.ui.pages.customers import CustomerDialog
from pharmadesk.ui.pages.planning import SupplierComparisonDialog
from pharmadesk.ui.pages.products import ProductDialog
from pharmadesk.ui.pages.stocktake import QuickUnknownBarcodeDialog
from pharmadesk.ui.pages.suppliers import SupplierOfferDialog, SupplierOffersDialog
from pharmadesk.ui.widgets import FormDialog, configure_table

PROJECT_ROOT = Path(__file__).resolve().parents[2]

DESKTOPS = (
    (1366, 768, 100),
    (1920, 1080, 100),
    (1366, 768, 125),
    (1920, 1080, 150),
)

# Logical (Qt) pixel sizes for the required physical desktops plus the
# fractional DPI equivalents Windows reports at 125%/150%/175%.
PAGE_DESKTOPS = (
    ("1024x768", 1024, 768),
    ("1280x1024", 1280, 1024),
    ("1280x720", 1280, 720),
    ("1366x768", 1366, 768),
    ("1920x1080", 1920, 1080),
    ("1366x768@125", 1092, 614),
    ("1280x720@150", 853, 480),
    ("1920x1080@125", 1536, 864),
    ("1920x1080@150", 1280, 720),
    ("2560x1440@175", 1462, 822),
)

DIALOG_DESKTOPS = (
    ("853x480@150", 853, 480),
    ("1024x768", 1024, 768),
    ("1092x614@125", 1092, 614),
    ("1280x720", 1280, 720),
    ("1280x1024", 1280, 1024),
    ("1366x768", 1366, 768),
    ("1920x1080", 1920, 1080),
)


def _logical(width: int, height: int, dpi: int) -> tuple[int, int]:
    # Qt reports logical pixels; DPI scaling reduces usable logical space.
    return int(width * 100 / dpi), int(height * 100 / dpi)


def _clip_issues(root: QWidget) -> list[str]:
    """Return horizontal/vertical clipping findings for labels and buttons."""
    issues: list[str] = []
    width = root.width()
    for widget in root.findChildren(QWidget):
        if not widget.isVisible() or widget.width() <= 0 or widget.height() <= 0:
            continue
        if not isinstance(widget, (QLabel, QAbstractButton)):
            continue
        ancestor: QWidget | None = widget
        skip = False
        while ancestor is not None and ancestor is not root:
            if isinstance(ancestor, (QComboBox, QTableWidget)) or (
                ancestor.__class__.__name__.startswith(("QTable", "QList", "QComboBox"))
            ):
                skip = True
                break
            ancestor = ancestor.parentWidget()
        if skip:
            continue
        try:
            position = widget.mapTo(root, QPoint(0, 0))
        except Exception:  # pragma: no cover - defensive for disposed widgets
            continue
        text = widget.text() if hasattr(widget, "text") else ""
        if position.x() < -2 or position.x() + widget.width() > width + 2:
            issues.append(
                f"out-of-bounds {type(widget).__name__}({text[:24]!r}) "
                f"x={position.x()} w={widget.width()} root_w={width}"
            )
        minimum = widget.minimumSizeHint()
        if isinstance(widget, QLabel):
            if not widget.wordWrap() and widget.width() + 2 < minimum.width():
                issues.append(
                    f"clipped-label({text[:24]!r}) w={widget.width()} min={minimum.width()}"
                )
            if not widget.wordWrap() and widget.height() + 2 < minimum.height():
                issues.append(
                    f"clipped-label-height({text[:24]!r}) "
                    f"h={widget.height()} min={minimum.height()}"
                )
            if widget.wordWrap() and widget.hasHeightForWidth():
                needed = widget.heightForWidth(widget.width())
                if widget.height() + 2 < needed:
                    issues.append(
                        f"clipped-wrapped-label({text[:24]!r}) "
                        f"h={widget.height()} needed={needed}"
                    )
        elif isinstance(widget, QAbstractButton):
            if widget.width() + 2 < minimum.width():
                issues.append(
                    f"clipped-button({text[:24]!r}) w={widget.width()} min={minimum.width()}"
                )
            if widget.height() + 2 < minimum.height():
                issues.append(
                    f"clipped-button-height({text[:24]!r}) "
                    f"h={widget.height()} min={minimum.height()}"
                )
    return issues


def _seed_pages(container: AppContainer, actor: Actor) -> None:
    supplier = add_supplier(container, actor)
    product_one = add_product(container, actor, name="باراسيتامول 500 مجم", barcode="123456")
    product_two = add_product(
        container, actor, name="أموكسيسيلين 250 مجم", barcode="654321", price="45"
    )
    stock_in(
        container,
        actor,
        product_one,
        qty="100",
        batch_no="B1",
        expiry_date="2030-12-31",
        supplier_id=supplier,
    )
    stock_in(
        container,
        actor,
        product_two,
        qty="5",
        batch_no="B2",
        expiry_date="2027-01-31",
        supplier_id=supplier,
    )
    add_customer(container, actor)
    open_shift(container, actor)
    cart = container.pos.new_cart()
    container.pos.scan(actor, cart, "123456", Quantity("1"))
    container.sales.post_sale(actor, cart, payment_type="cash", tendered=Money("50"))


@pytest.mark.parametrize("width,height,dpi", DESKTOPS)
def test_responsive_size_clamps_every_desktop(
    width: int, height: int, dpi: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    available = QSize(*_logical(width, height, dpi))
    monkeypatch.setattr(
        responsive,
        "available_geometry",
        lambda: QRect(0, 0, available.width(), available.height()),
    )
    minimum, target = responsive.responsive_size(QSize(940, 650), QSize(820, 400))
    assert minimum.width() <= available.width()
    assert minimum.height() <= available.height()
    assert target.width() <= available.width()
    assert target.height() <= available.height()
    assert target.width() >= minimum.width()
    assert target.height() >= minimum.height()


def test_form_dialog_uses_scroll_and_wrapped_fields(
    qtbot: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    available = QSize(1092, 614)  # 1366x768 at 125%
    monkeypatch.setattr(
        responsive, "available_geometry", lambda: QRect(0, 0, available.width(), available.height())
    )

    dialog = FormDialog("اختبار النموذج")
    assert hasattr(qtbot, "addWidget")
    qtbot.addWidget(cast(QDialog, dialog))  # type: ignore[arg-type]
    form = QFormLayout()
    for index in range(12):
        form.addRow(f"الحقل {index}", QLineEdit())
    dialog.form_host.addLayout(form)

    scroll = dialog.findChild(QScrollArea)
    assert scroll is not None
    assert scroll.widgetResizable()
    dialog.show()
    assert dialog.width() <= available.width()
    assert dialog.height() <= available.height()

    fields = dialog.findChildren(QLineEdit)
    assert fields
    assert all(
        field.sizePolicy().horizontalPolicy() == QSizePolicy.Policy.Expanding for field in fields
    )


def test_login_dialog_fits_small_logical_desktop(
    qtbot: object, container: AppContainer, monkeypatch: pytest.MonkeyPatch
) -> None:
    available = QSize(910, 512)  # 1366x768 at 150%
    monkeypatch.setattr(
        responsive, "available_geometry", lambda: QRect(0, 0, available.width(), available.height())
    )
    dialog = LoginDialog(container)
    qtbot.addWidget(cast(QDialog, dialog))  # type: ignore[arg-type]
    dialog.show()
    assert dialog.width() <= available.width()
    assert dialog.height() <= available.height()
    assert dialog.layoutDirection() == Qt.LayoutDirection.RightToLeft


def test_configured_table_is_elastic(qtbot: object) -> None:
    table = QTableWidget()
    qtbot.addWidget(table)  # type: ignore[attr-defined]
    configure_table(table, ["أ", "ب"], stretch=(0,))
    policy = table.sizePolicy()
    assert policy.horizontalPolicy() == QSizePolicy.Policy.Expanding
    assert policy.verticalPolicy() == QSizePolicy.Policy.Expanding
    assert table.horizontalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAsNeeded
    assert table.verticalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAsNeeded


def test_restore_dialog_long_identifiers_do_not_force_narrow_scroll(
    qtbot: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        responsive, "available_geometry", lambda: QRect(0, 0, 1366, 768)
    )
    backup = BackupInfo(
        path="C:/x/pharmadesk-20261230-015614-58406f.pdbk.zip",
        file_name="pharmadesk-20261230-015614-58406f.pdbk.zip",
        created_at="2026-12-29T23:56:14.797Z",
        schema_version=12,
        app_version="0.1.0",
        size_bytes=1024,
        sha256="a" * 64,
    )
    dialog = RestoreDialog(object(), backup)  # type: ignore[arg-type]
    qtbot.addWidget(cast(QDialog, dialog))  # type: ignore[arg-type]
    assert dialog.file_name_edit.isReadOnly()
    assert dialog.file_name_edit.text() == backup.file_name
    assert dialog.created_at_edit.text() == backup.created_at
    dialog.show()
    scroll = dialog.findChild(QScrollArea)
    assert scroll is not None
    assert scroll.horizontalScrollBar().maximum() == 0


def test_dialog_wrapping_does_not_drop_buttons(qtbot: object) -> None:
    dialog = FormDialog("أزرار")
    qtbot.addWidget(cast(QDialog, dialog))  # type: ignore[arg-type]
    assert dialog.buttons is not None
    assert dialog.root.count() >= 2
    assert any(
        isinstance(dialog.root.itemAt(i).widget(), QScrollArea) for i in range(dialog.root.count())
    )
    assert QApplication.instance() is not None


def test_configure_high_dpi_sets_passthrough_before_application() -> None:
    script = "\n".join(
        [
            "from PySide6.QtCore import Qt",
            "from PySide6.QtGui import QGuiApplication",
            "from PySide6.QtWidgets import QApplication",
            "from pharmadesk.ui.responsive import configure_high_dpi",
            "assert configure_high_dpi() is True",
            "app = QApplication([])",
            "policy = QGuiApplication.highDpiScaleFactorRoundingPolicy()",
            "assert policy == Qt.HighDpiScaleFactorRoundingPolicy.PassThrough, policy",
            "assert configure_high_dpi() is False",
            "print('OK')",
        ]
    )
    env = os.environ.copy()
    env["QT_QPA_PLATFORM"] = "offscreen"
    env["PYTHONPATH"] = str(PROJECT_ROOT / "src")
    completed = subprocess.run(
        [sys.executable, "-c", script],
        cwd=PROJECT_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert "OK" in completed.stdout


def test_build_application_configures_high_dpi_before_creating_app(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []

    class FakeApp:
        def __init__(self, argv: list[str]) -> None:
            del argv
            events.append("app")

        def setApplicationName(self, name: str) -> None:
            del name

        def setOrganizationName(self, name: str) -> None:
            del name

    class FakeContainer:
        paths = object()

    monkeypatch.setattr(
        main_module,
        "configure_high_dpi",
        lambda: events.append("high_dpi") or True,
    )
    monkeypatch.setattr(main_module, "QApplication", FakeApp)
    monkeypatch.setattr(main_module, "apply_theme", lambda _app: None)
    monkeypatch.setattr(main_module, "initialize_application", FakeContainer)
    monkeypatch.setattr(main_module, "configure_webengine_cache", lambda _paths: None)

    app, container = main_module.build_application(["pharmadesk"])
    assert events[:2] == ["high_dpi", "app"]
    assert isinstance(app, FakeApp)
    assert isinstance(container, FakeContainer)


@pytest.mark.parametrize(
    "desktop",
    [
        (853, 480),
        (910, 512),
        (1024, 768),
        (1092, 614),
        (1280, 720),
        (1280, 1024),
        (1366, 768),
        (1920, 1080),
        (2560, 1440),
    ],
)
def test_main_window_auto_sizes_within_available_desktop(
    desktop: tuple[int, int],
) -> None:
    initial, minimum = MainWindow._window_sizes(QSize(*desktop))
    assert minimum.width() <= desktop[0]
    assert minimum.height() <= desktop[1]
    assert initial.width() <= desktop[0]
    assert initial.height() <= desktop[1]
    assert initial.width() >= minimum.width()
    assert initial.height() >= minimum.height()
    if desktop[0] >= 1920:
        assert initial.width() > 1440


def test_all_pages_fit_without_overflow_across_desktops(
    qtbot: object, container: AppContainer, admin: object
) -> None:
    actor = cast(Actor, admin)
    _seed_pages(container, actor)
    window = MainWindow(container)
    assert hasattr(qtbot, "addWidget")
    qtbot.addWidget(window)  # type: ignore[attr-defined]
    window.show()
    QTest.qWait(40)

    for label, width, height in PAGE_DESKTOPS:
        usable_height = max(480, height - 32)
        window.setMinimumSize(QSize(min(960, width), min(640, usable_height)))
        window.resize(width, height)
        QTest.qWait(30)
        assert (window.width(), window.height()) == (width, height), label
        expected_mode = "compact" if width < SIDEBAR_AUTO_COMPACT_WIDTH else "expanded"
        assert window.sidebar_mode == expected_mode, label
        assert window.sidebar.width() == SIDEBAR_WIDTHS[expected_mode], label

        for key in window.available_pages():
            window.open_page(key)
            QTest.qWait(15)
            page = window.current_page()
            wrapper = window._wrappers[key]
            assert page is not None, (label, key)
            viewport_width = wrapper.viewport().width()
            viewport_height = wrapper.viewport().height()
            assert wrapper.horizontalScrollBar().maximum() == 0, (label, key)
            assert page.width() <= viewport_width + 2, (
                label,
                key,
                page.width(),
                viewport_width,
            )
            assert page.minimumSizeHint().width() <= viewport_width + 8, (
                label,
                key,
                page.minimumSizeHint().width(),
                viewport_width,
            )
            vertical_needed = page.height() > viewport_height + 2
            assert (wrapper.verticalScrollBar().maximum() > 0) == vertical_needed, (
                label,
                key,
                page.height(),
                viewport_height,
            )
            issues = _clip_issues(page)
            assert not issues, (label, key, issues[:5])

    window.close()


def test_core_dialogs_clamp_and_do_not_clip_across_desktops(
    qtbot: object,
    container: AppContainer,
    admin: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    actor = cast(Actor, admin)

    def long_form() -> QDialog:
        dialog = FormDialog("نموذج اختبار طويل")
        form = QFormLayout()
        for index in range(14):
            form.addRow(f"حقل تجريبي طويل رقم {index}", QLineEdit())
        dialog.form_host.addLayout(form)
        return dialog

    backup = BackupInfo(
        path="C:/x/pharmadesk-20261230-015614-58406f.pdbk.zip",
        file_name="pharmadesk-20261230-015614-58406f.pdbk.zip",
        created_at="2026-12-29T23:56:14.797Z",
        schema_version=12,
        app_version="0.1.0",
        size_bytes=1024,
        sha256="a" * 64,
    )
    offer_supplier = add_supplier(container, actor, name="مورد حوارات العروض")
    offer_product = add_product(
        container, actor, name="صنف حوارات العروض", barcode="121212"
    )
    container.purchasing.record_supplier_offer(
        actor,
        supplier_id=offer_supplier,
        product_id=offer_product,
        discount_bp=2200,
        lowest_unit_cost_base=Money("78"),
        purchase_date="2026-12-15",
        notes="عرض اختبار الاستجابة",
    )
    offer_row = container.purchasing.list_supplier_offers(
        actor, product_id=offer_product
    )[0]
    factories: list[tuple[str, Callable[[], QDialog]]] = [
        ("LoginDialog", lambda: LoginDialog(container)),
        ("LicenseDialog", lambda: LicenseDialog(container.licensing, actor=actor)),
        ("LongFormDialog", long_form),
        ("CreateBackupDialog", lambda: CreateBackupDialog(container)),
        ("RestoreDialog", lambda: RestoreDialog(container, backup)),
        ("CustomerDialog", lambda: CustomerDialog(container)),
        ("ProductDialog", lambda: ProductDialog(container)),
        (
            "QuickUnknownBarcodeDialog",
            lambda: QuickUnknownBarcodeDialog("1234567890123"),
        ),
        (
            "SupplierOfferDialog",
            lambda: SupplierOfferDialog(container, supplier_id=offer_supplier),
        ),
        (
            "SupplierOfferDialogEdit",
            lambda: SupplierOfferDialog(container, offer=offer_row),
        ),
        ("SupplierOffersDialog", lambda: SupplierOffersDialog(container)),
        (
            "SupplierComparisonDialog",
            lambda: SupplierComparisonDialog(
                container, offer_product, "صنف حوارات العروض"
            ),
        ),
        ("DailyReportDialog", lambda: DailyReportDialog(container)),
        ("MergeBranchReportsDialog", lambda: MergeBranchReportsDialog(container)),
    ]

    for label, width, height in DIALOG_DESKTOPS:
        geometry = QRect(0, 0, width, height)
        monkeypatch.setattr(responsive, "available_geometry", lambda g=geometry: g)
        for name, factory in factories:
            dialog = factory()
            assert hasattr(qtbot, "addWidget")
            qtbot.addWidget(cast(QDialog, dialog))  # type: ignore[attr-defined]
            try:
                dialog.show()
                QTest.qWait(15)
                size = dialog.size()
                position = dialog.pos()
                assert position.x() >= geometry.x() - 1, (label, name)
                assert position.y() >= geometry.y() - 1, (label, name)
                assert position.x() + size.width() <= geometry.x() + width + 1, (label, name)
                assert position.y() + size.height() <= geometry.y() + height + 1, (label, name)
                assert size.width() <= width + 1, (label, name)
                assert size.height() <= height + 1, (label, name)
                for scroll in dialog.findChildren(QScrollArea):
                    if scroll.isVisible():
                        assert scroll.horizontalScrollBar().maximum() == 0, (label, name)
                issues = _clip_issues(dialog)
                assert not issues, (label, name, issues[:5])
            finally:
                dialog.close()
                QTest.qWait(5)


def test_sidebar_auto_compacts_and_respects_manual_choice(
    qtbot: object, container: AppContainer, admin: object
) -> None:
    del admin
    window = MainWindow(container)
    assert hasattr(qtbot, "addWidget")
    qtbot.addWidget(window)  # type: ignore[attr-defined]
    window.show()
    QTest.qWait(20)

    window.resize(1024, 768)
    QTest.qWait(20)
    assert window.sidebar_mode == "compact"
    assert window.sidebar.width() == SIDEBAR_WIDTHS["compact"]

    window.resize(1366, 768)
    QTest.qWait(20)
    assert window.sidebar_mode == "expanded"
    assert window.sidebar.width() == SIDEBAR_WIDTHS["expanded"]

    window.resize(1024, 768)
    QTest.qWait(20)
    assert window.sidebar_mode == "compact"

    window._apply_sidebar_mode("expanded", animate=False)
    assert window.sidebar_mode == "expanded"
    assert window.sidebar.width() == SIDEBAR_WIDTHS["expanded"]
    window.resize(1040, 768)
    QTest.qWait(20)
    assert window.sidebar_mode == "expanded"

    window.resize(1366, 768)
    QTest.qWait(20)
    window.resize(1024, 768)
    QTest.qWait(20)
    assert window.sidebar_mode == "compact"
    assert window.sidebar.width() == SIDEBAR_WIDTHS["compact"]
    window.close()


def test_configured_splitter_reapplies_ratios_until_user_drags(qtbot: object) -> None:
    splitter = QSplitter(Qt.Orientation.Horizontal)
    for _ in range(2):
        pane = QWidget()
        pane.setMinimumWidth(40)
        splitter.addWidget(pane)
    assert hasattr(qtbot, "addWidget")
    qtbot.addWidget(splitter)  # type: ignore[attr-defined]
    responsive.configure_splitter(splitter, stretch=(3, 2))
    splitter.resize(1000, 400)
    splitter.show()
    QTest.qWait(30)
    initial = splitter.sizes()
    assert abs(initial[0] / sum(initial) - 0.6) < 0.03

    splitter.resize(1400, 400)
    QTest.qWait(30)
    resized = splitter.sizes()
    assert abs(resized[0] / sum(resized) - 0.6) < 0.03

    splitter.moveSplitter(250, 1)
    QTest.qWait(20)
    controller = splitter.findChild(responsive._ResponsiveSplitterFilter)
    assert controller is not None
    assert controller._auto is False
    splitter.resize(1800, 400)
    QTest.qWait(30)
    grown = splitter.sizes()
    assert grown[0] < sum(grown) * 0.55
    splitter.close()
