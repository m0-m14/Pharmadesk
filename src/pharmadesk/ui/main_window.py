"""Main window: sidebar navigation, lazy pages and global barcode routing."""

from __future__ import annotations

import logging
from collections.abc import Callable

from PySide6.QtCore import (
    QEasingCurve,
    QEvent,
    QMargins,
    QParallelAnimationGroup,
    QPropertyAnimation,
    QSize,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import (
    QCloseEvent,
    QGuiApplication,
    QKeySequence,
    QResizeEvent,
    QShortcut,
    QShowEvent,
)
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QScrollArea,
    QStackedWidget,
    QStyle,
    QVBoxLayout,
    QWidget,
)

from pharmadesk.application.catalog_sync_service import (
    CATALOG_UPDATE_APPLIED,
    CATALOG_UPDATE_AVAILABLE,
)
from pharmadesk.application.dto import CatalogPendingUpdate, CatalogUpdateCheckResult
from pharmadesk.application.permissions import (
    ADMIN_AUDIT,
    ADMIN_BACKUP,
    ADMIN_RESTORE,
    ADMIN_SETTINGS,
    ADMIN_USERS,
    CASH_EXPENSE,
    CASH_MOVEMENT,
    CATALOGUE_SYNC_VIEW,
    IMPORT_COMMIT,
    INVENTORY_ADJUST,
    INVENTORY_READ,
    INVENTORY_STOCKTAKE,
    INVENTORY_WRITEOFF,
    PURCHASES_POST,
    PURCHASES_READ,
    PURCHASES_RETURN,
    REPORTS_VIEW,
    SALES_CREATE,
    SALES_RETURN,
    SALES_VOID,
    SHIFT_CLOSE,
    SHIFT_OPEN,
    Actor,
)
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.domain.clock import local_now
from pharmadesk.ui.barcode import BarcodeRouter
from pharmadesk.ui.catalog_updates import CatalogUpdateWorker
from pharmadesk.ui.formatting import money_text
from pharmadesk.ui.pages.audit import AuditPage
from pharmadesk.ui.pages.backup import BackupPage
from pharmadesk.ui.pages.base import BasePage
from pharmadesk.ui.pages.cash import CashPage
from pharmadesk.ui.pages.catalogue_sync import CatalogueSyncPage
from pharmadesk.ui.pages.customers import CustomersPage
from pharmadesk.ui.pages.dashboard import DashboardPage
from pharmadesk.ui.pages.import_excel import ImportPage
from pharmadesk.ui.pages.inventory import InventoryPage
from pharmadesk.ui.pages.planning import PlanningPage
from pharmadesk.ui.pages.pos import PosPage
from pharmadesk.ui.pages.products import ProductsPage
from pharmadesk.ui.pages.purchases import PurchasesPage
from pharmadesk.ui.pages.reports import ReportsPage
from pharmadesk.ui.pages.returns import ReturnsPage
from pharmadesk.ui.pages.settings import SettingsPage
from pharmadesk.ui.pages.stocktake import StocktakePage
from pharmadesk.ui.pages.suppliers import SuppliersPage
from pharmadesk.ui.pages.users import UsersPage
from pharmadesk.ui.responsive import FlowBar, set_expanding
from pharmadesk.ui.theme import SUCCESS, WARNING
from pharmadesk.ui.widgets import ghost_button

logger = logging.getLogger(__name__)

SIDEBAR_WIDTHS: dict[str, int] = {"expanded": 250, "compact": 68, "hidden": 0}
# Below this client width the expanded sidebar would starve tables/details on
# ordinary laptop screens, so it collapses automatically to the icon rail.
SIDEBAR_AUTO_COMPACT_WIDTH = 1120
SIDEBAR_CYCLE: tuple[str, ...] = ("expanded", "compact", "hidden")
SIDEBAR_MODE_LABELS: dict[str, str] = {
    "expanded": "القائمة الكاملة",
    "compact": "قائمة الأيقونات",
    "hidden": "القائمة مخفية",
}

_NAV_ICONS: dict[str, QStyle.StandardPixmap] = {
    "dashboard": QStyle.StandardPixmap.SP_ComputerIcon,
    "pos": QStyle.StandardPixmap.SP_ArrowForward,
    "returns": QStyle.StandardPixmap.SP_BrowserReload,
    "products": QStyle.StandardPixmap.SP_FileDialogContentsView,
    "catalogue_sync": QStyle.StandardPixmap.SP_DialogApplyButton,
    "purchases": QStyle.StandardPixmap.SP_ArrowDown,
    "planning": QStyle.StandardPixmap.SP_FileDialogDetailedView,
    "suppliers": QStyle.StandardPixmap.SP_DirIcon,
    "customers": QStyle.StandardPixmap.SP_MessageBoxInformation,
    "inventory": QStyle.StandardPixmap.SP_DriveHDIcon,
    "stocktake": QStyle.StandardPixmap.SP_FileDialogInfoView,
    "cash": QStyle.StandardPixmap.SP_DialogYesButton,
    "reports": QStyle.StandardPixmap.SP_FileDialogListView,
    "users": QStyle.StandardPixmap.SP_MessageBoxInformation,
    "settings": QStyle.StandardPixmap.SP_FileDialogDetailedView,
    "backup": QStyle.StandardPixmap.SP_DialogSaveButton,
    "audit": QStyle.StandardPixmap.SP_FileDialogInfoView,
    "import": QStyle.StandardPixmap.SP_ArrowDown,
}


class MainWindow(QMainWindow):
    logout_requested = Signal()
    closed = Signal()

    def __init__(self, container: AppContainer, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.container = container
        self._logging_out = False
        self._closing_for_update = False
        self._catalog_update_worker: CatalogUpdateWorker | None = None
        self._catalog_update_pending: CatalogPendingUpdate | None = None
        self.catalog_update_message = ""
        self._pages: dict[str, BasePage] = {}
        self._wrappers: dict[str, QScrollArea] = {}
        self._factories: dict[str, Callable[[], BasePage]] = {}
        self._items: dict[str, QListWidgetItem] = {}
        self._nav_labels: dict[str, str] = {}
        self._current_key = ""
        self._sidebar_mode = "expanded"
        self._sidebar_preferred_mode = "expanded"
        self._sidebar_auto_compact = False
        self._sidebar_auto_armed = False
        self._sidebar_manual_expanded = False
        self._sidebar_initializing = True
        self.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
        available = self._available_size()
        initial, minimum = self._window_sizes(available)
        self.resize(initial)
        self.setMinimumSize(minimum)

        central = QWidget()
        layout = QHBoxLayout(central)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        sidebar = QFrame()
        sidebar.setObjectName("Sidebar")
        sidebar.setFixedWidth(SIDEBAR_WIDTHS["expanded"])
        self.sidebar = sidebar
        side_layout = QVBoxLayout(sidebar)
        side_layout.setContentsMargins(10, 18, 10, 14)
        side_layout.setSpacing(12)
        brand = QLabel("MS PharmaDesk")
        brand.setObjectName("BrandTitle")
        brand.setAlignment(Qt.AlignmentFlag.AlignCenter)
        subtitle = QLabel("إدارة صيدلية — يعمل دون إنترنت")
        subtitle.setObjectName("BrandSubtitle")
        subtitle.setAlignment(Qt.AlignmentFlag.AlignCenter)
        subtitle.setWordWrap(True)
        self.brand = brand
        self.subtitle = subtitle
        side_layout.addWidget(brand)
        side_layout.addWidget(subtitle)

        self.nav = QListWidget()
        self.nav.setObjectName("SidebarList")
        self.nav.setIconSize(QSize(22, 22))
        self.nav.currentItemChanged.connect(self._nav_changed)
        side_layout.addWidget(self.nav, 1)

        self.sidebar_user = QLabel("")
        self.sidebar_user.setObjectName("SidebarUser")
        self.sidebar_user.setWordWrap(True)
        self.sidebar_user.setAlignment(Qt.AlignmentFlag.AlignCenter)
        side_layout.addWidget(self.sidebar_user)
        layout.addWidget(sidebar)

        right = QWidget()
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.setSpacing(0)

        header = QFrame()
        header.setObjectName("HeaderBar")
        header_layout = QVBoxLayout(header)
        header_layout.setContentsMargins(0, 0, 0, 0)
        header_layout.setSpacing(0)
        header_bar = FlowBar(spacing=10, margins=QMargins(14, 8, 14, 8))
        header_layout.addWidget(header_bar)
        self.sidebar_toggle = ghost_button("☰")
        self.sidebar_toggle.setObjectName("SidebarToggle")
        self.sidebar_toggle.setFixedWidth(42)
        self.sidebar_toggle.setToolTip("إخفاء/إظهار قائمة التنقل (Ctrl+B)")
        self.sidebar_toggle.clicked.connect(self._cycle_sidebar)
        header_bar.addWidget(self.sidebar_toggle)
        self.pharmacy_label = QLabel("")
        self.pharmacy_label.setObjectName("SectionTitle")
        self.pharmacy_label.setWordWrap(True)
        header_bar.addWidget(self.pharmacy_label)
        header_bar.addStretch(1)
        self.shift_label = QLabel("")
        self.shift_label.setWordWrap(True)
        header_bar.addWidget(self.shift_label)
        self.clock_label = QLabel("")
        self.clock_label.setObjectName("Muted")
        self.clock_label.setWordWrap(True)
        header_bar.addWidget(self.clock_label)
        self.logout_button = ghost_button("تسجيل الخروج")
        self.logout_button.clicked.connect(self._logout)
        header_bar.addWidget(self.logout_button)
        right_layout.addWidget(header)

        self.catalog_banner = QFrame()
        self.catalog_banner.setObjectName("CatalogUpdateBanner")
        banner_layout = QVBoxLayout(self.catalog_banner)
        banner_layout.setContentsMargins(0, 0, 0, 0)
        banner_layout.setSpacing(0)
        banner_bar = FlowBar(spacing=10, margins=QMargins(18, 8, 18, 8))
        banner_layout.addWidget(banner_bar)
        self.catalog_banner_label = QLabel("")
        self.catalog_banner_label.setWordWrap(True)
        set_expanding(self.catalog_banner_label)
        banner_bar.addWidget(self.catalog_banner_label)
        self.catalog_banner_button = ghost_button("معاينة التحديث")
        self.catalog_banner_button.clicked.connect(self._open_catalog_update)
        banner_bar.addWidget(self.catalog_banner_button)
        self.catalog_banner_dismiss = ghost_button("إخفاء")
        self.catalog_banner_dismiss.clicked.connect(self._clear_catalog_banner)
        banner_bar.addWidget(self.catalog_banner_dismiss)
        self.catalog_banner.setVisible(False)
        right_layout.addWidget(self.catalog_banner)

        self.stack = QStackedWidget()
        right_layout.addWidget(self.stack, 1)
        layout.addWidget(right, 1)
        self.setCentralWidget(central)

        self._register_pages()
        self._populate_nav()
        self._refresh_identity()

        self._sidebar_min_anim = QPropertyAnimation(self.sidebar, b"minimumWidth", self)
        self._sidebar_max_anim = QPropertyAnimation(self.sidebar, b"maximumWidth", self)
        for animation in (self._sidebar_min_anim, self._sidebar_max_anim):
            animation.setDuration(170)
            animation.setEasingCurve(QEasingCurve.Type.InOutCubic)
        self._sidebar_animation = QParallelAnimationGroup(self)
        self._sidebar_animation.addAnimation(self._sidebar_min_anim)
        self._sidebar_animation.addAnimation(self._sidebar_max_anim)
        self._sidebar_shortcut = QShortcut(QKeySequence("Ctrl+B"), self)
        self._sidebar_shortcut.activated.connect(self._cycle_sidebar)

        saved_mode = "expanded"
        try:
            saved_mode = str(self.container.settings.preference("ui.sidebar.mode", "expanded"))
        except Exception:
            saved_mode = "expanded"
        self._apply_sidebar_mode(saved_mode, animate=False, persist=False)
        self._sidebar_initializing = False
        self._adapt_sidebar_to_width(self.width())

        self.router = BarcodeRouter(container.scanner_config(), self)
        self.router.scanned.connect(self._on_scan)
        from PySide6.QtWidgets import QApplication

        self._app = QApplication.instance()
        if self._app is not None:
            self._app.installEventFilter(self.router)

        self.clock = QTimer(self)
        self.clock.setInterval(20_000)
        self.clock.timeout.connect(self._tick)
        self.clock.start()
        self._tick()

        self.statusBar().showMessage("جاهز — امسح باركود في أي شاشة ليُفتح البيع تلقائيًا.")
        if not container.audit_chain_ok:
            self.statusBar().showMessage(
                f"تحذير: {container.audit_chain_message} — راجع شاشة سجل التدقيق.", 0
            )
        # Silent, non-blocking online catalogue update check after login.
        QTimer.singleShot(0, self.start_catalog_update_check)

    @staticmethod
    def _available_size() -> QSize:
        screen = QGuiApplication.primaryScreen()
        if screen is None:
            # Defensive fallback for headless/offscreen runs without a screen.
            return QSize(1366, 768)  # type: ignore[unreachable]
        return screen.availableGeometry().size()

    @staticmethod
    def _window_sizes(available: QSize) -> tuple[QSize, QSize]:
        """Fit the window to the real desktop, including high-DPI scaling.

        The minimum stays modest (960x640 when the desktop allows it) and is
        clamped to the logical usable desktop, so 1366x768 at 150% or a
        1024x768 screen never receives a window larger than the screen.  The
        initial geometry uses 94% of the usable desktop (leaving taskbar and
        decoration room) and scales up on large monitors; the application then
        opens the window maximized for day-to-day work.
        """
        usable_width = max(640, available.width())
        usable_height = max(480, available.height() - 32)
        minimum = QSize(
            min(960, usable_width),
            min(640, usable_height),
        )
        initial = QSize(
            max(minimum.width(), min(usable_width, int(usable_width * 0.94))),
            max(minimum.height(), min(usable_height, int(usable_height * 0.94))),
        )
        return initial, minimum

    # ------------------------------------------------------------- navigation
    def _register_pages(self) -> None:
        specs: list[tuple[str, str, Callable[[], BasePage], Callable[[Actor], bool]]] = [
            ("dashboard", "لوحة التحكم", lambda: DashboardPage(self.container), lambda _a: True),
            ("pos", "شاشة البيع", lambda: PosPage(self.container), lambda a: a.can(SALES_CREATE)),
            (
                "returns",
                "المرتجعات والإلغاء",
                lambda: ReturnsPage(self.container),
                lambda a: a.can(SALES_RETURN) or a.can(SALES_VOID),
            ),
            (
                "products",
                "الأصناف والأدوية",
                lambda: ProductsPage(self.container),
                lambda _a: True,
            ),
            (
                "catalogue_sync",
                "مزامنة دليل الأدوية",
                lambda: CatalogueSyncPage(self.container),
                lambda a: a.can(CATALOGUE_SYNC_VIEW),
            ),
            (
                "purchases",
                "المشتريات",
                lambda: PurchasesPage(self.container),
                lambda a: a.can(PURCHASES_POST) or a.can(PURCHASES_RETURN),
            ),
            (
                "planning",
                "تخطيط المشتريات",
                lambda: PlanningPage(self.container),
                lambda a: a.can(PURCHASES_READ) or a.can(PURCHASES_POST),
            ),
            (
                "suppliers",
                "الموردون",
                lambda: SuppliersPage(self.container),
                lambda a: a.can(PURCHASES_POST) or a.can(CASH_MOVEMENT),
            ),
            (
                "customers",
                "العملاء",
                lambda: CustomersPage(self.container),
                lambda _a: True,
            ),
            (
                "inventory",
                "المخزون والتشغيلات",
                lambda: InventoryPage(self.container),
                lambda a: (
                    a.can(INVENTORY_ADJUST) or a.can(INVENTORY_WRITEOFF) or a.can(REPORTS_VIEW)
                ),
            ),
            (
                "stocktake",
                "الجرد الفعلي",
                lambda: StocktakePage(self.container),
                lambda a: a.can(INVENTORY_READ) or a.can(INVENTORY_STOCKTAKE),
            ),
            (
                "cash",
                "الخزينة والورديات",
                lambda: CashPage(self.container),
                lambda a: a.can(SHIFT_OPEN) or a.can(SHIFT_CLOSE) or a.can(CASH_EXPENSE),
            ),
            (
                "reports",
                "التقارير",
                lambda: ReportsPage(self.container),
                lambda a: a.can(REPORTS_VIEW),
            ),
            (
                "users",
                "المستخدمون",
                lambda: UsersPage(self.container),
                lambda a: a.can(ADMIN_USERS),
            ),
            (
                "settings",
                "الإعدادات",
                lambda: SettingsPage(self.container),
                lambda a: a.can(ADMIN_SETTINGS),
            ),
            (
                "backup",
                "النسخ الاحتياطي",
                lambda: BackupPage(self.container),
                lambda a: a.can(ADMIN_BACKUP) or a.can(ADMIN_RESTORE),
            ),
            (
                "audit",
                "سجل التدقيق",
                lambda: AuditPage(self.container),
                lambda a: a.can(ADMIN_AUDIT),
            ),
            (
                "import",
                "استيراد الأصناف",
                lambda: ImportPage(self.container),
                lambda a: a.can(IMPORT_COMMIT),
            ),
        ]
        for key, label, factory, allowed in specs:
            if not allowed(self.container.require_actor()):
                continue
            self._factories[key] = factory
            self._nav_labels[key] = label
            item = QListWidgetItem(label)
            item.setData(Qt.ItemDataRole.UserRole, key)
            standard = _NAV_ICONS.get(key)
            if standard is not None:
                item.setIcon(self.style().standardIcon(standard))
            item.setToolTip(label)
            self._items[key] = item

    def _populate_nav(self) -> None:
        for item in self._items.values():
            self.nav.addItem(item)
        if self.nav.count():
            self.nav.setCurrentRow(0)

    def _nav_changed(
        self, current: QListWidgetItem | None, _previous: QListWidgetItem | None
    ) -> None:
        if current is None:
            return
        key = current.data(Qt.ItemDataRole.UserRole)
        if isinstance(key, str):
            self.open_page(key)

    def open_page(self, key: str, payload: object | None = None) -> None:
        if key not in self._factories:
            return
        page = self._pages.get(key)
        if page is None:
            page = self._factories[key]()
            page.status_message.connect(self._show_status)
            page.navigate_requested.connect(self._navigate_to)
            if isinstance(page, SettingsPage):
                page.scanner_config_changed.connect(self.reload_scanner_config)
                page.update_launched.connect(self._on_update_launched)
            if isinstance(page, BackupPage):
                page.restore_completed.connect(self.logout_requested.emit)
            if isinstance(page, CatalogueSyncPage):
                page.catalog_applied.connect(self._on_catalog_applied)
            self._pages[key] = page
            wrapper = QScrollArea()
            wrapper.setWidgetResizable(True)
            wrapper.setFrameShape(QFrame.Shape.NoFrame)
            wrapper.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
            wrapper.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
            wrapper.setWidget(page)
            self._wrappers[key] = wrapper
            self.stack.addWidget(wrapper)
        self._current_key = key
        self.stack.setCurrentWidget(self._wrappers[key])
        item = self._items.get(key)
        if item is not None and self.nav.currentItem() is not item:
            self.nav.setCurrentItem(item)
        try:
            page.refresh()
            if payload is not None:
                page.focus_on(payload)
        except Exception as exc:
            from pharmadesk.ui.widgets import show_exception

            show_exception(self, exc)
        self._refresh_shift()

    def _navigate_to(self, key: str, payload: object) -> None:
        """Open a page requested by a clickable dashboard card."""
        self.open_page(key, payload if payload is not None else None)

    def current_page(self) -> BasePage | None:
        return self._pages.get(self._current_key)

    def active_key(self) -> str:
        """Return the key of the page currently shown (empty before first open)."""
        return self._current_key

    def available_pages(self) -> tuple[str, ...]:
        return tuple(self._items)

    # ----------------------------------------------------------------- sidebar
    @property
    def sidebar_mode(self) -> str:
        """Return the current navigation rail state: expanded/compact/hidden."""
        return self._sidebar_mode

    def _cycle_sidebar(self) -> None:
        index = (
            SIDEBAR_CYCLE.index(self._sidebar_mode) if self._sidebar_mode in SIDEBAR_CYCLE else 0
        )
        self._apply_sidebar_mode(SIDEBAR_CYCLE[(index + 1) % len(SIDEBAR_CYCLE)])

    def _apply_sidebar_mode(
        self,
        mode: str,
        *,
        animate: bool = True,
        persist: bool = True,
        auto: bool = False,
    ) -> None:
        if mode not in SIDEBAR_WIDTHS:
            mode = "expanded"
        if not auto:
            self._sidebar_preferred_mode = mode
            self._sidebar_auto_compact = False
            if mode == "expanded":
                if not self._sidebar_initializing and self.width() < SIDEBAR_AUTO_COMPACT_WIDTH:
                    self._sidebar_manual_expanded = True
            else:
                self._sidebar_manual_expanded = False
        self._sidebar_mode = mode
        target = SIDEBAR_WIDTHS[mode]
        expanded = mode == "expanded"
        compact = mode == "compact"
        self.brand.setVisible(expanded)
        self.subtitle.setVisible(expanded)
        self.sidebar_user.setVisible(expanded)
        self.sidebar.setProperty("sidebarMode", mode)
        for key, item in self._items.items():
            label = self._nav_labels.get(key, "")
            item.setText(label if expanded else "")
            item.setToolTip(label)
            item.setTextAlignment(
                Qt.AlignmentFlag.AlignCenter
                if compact
                else Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
            )
        for widget in (self.sidebar, self.nav):
            widget.style().unpolish(widget)
            widget.style().polish(widget)
        self.sidebar_toggle.setToolTip(
            f"{SIDEBAR_MODE_LABELS[mode]} — انقر أو استخدم Ctrl+B للتبديل"
        )
        if animate:
            self._sidebar_animation.stop()
            current = self.sidebar.width()
            self.sidebar.setVisible(True)
            self._sidebar_min_anim.setStartValue(current)
            self._sidebar_min_anim.setEndValue(target)
            self._sidebar_max_anim.setStartValue(current)
            self._sidebar_max_anim.setEndValue(target)
            self._sidebar_animation.start()
        else:
            self._sidebar_animation.stop()
            self.sidebar.setMinimumWidth(target)
            self.sidebar.setMaximumWidth(target)
        if persist:
            try:
                self.container.settings.set_preference(
                    self.container.require_actor(), "ui.sidebar.mode", mode
                )
            except Exception as exc:  # pragma: no cover - defensive UI path
                self.statusBar().showMessage(f"تعذر حفظ حالة القائمة: {exc}", 6000)

    # ---------------------------------------------------------------- identity
    def _refresh_identity(self) -> None:
        actor = self.container.require_actor()
        pharmacy = self.container.settings.get_str("pharmacy.name", "صيدلية")
        role_name = self.container.auth.role_labels().get(actor.role_code, actor.role_code)
        self.setWindowTitle(f"MS PharmaDesk — {pharmacy}")
        self.pharmacy_label.setText(pharmacy)
        self.sidebar_user.setText(f"{actor.full_name}\n{role_name}")
        self._refresh_shift()

    def _refresh_shift(self) -> None:
        try:
            actor = self.container.require_actor()
            shift = self.container.cash.current_shift(actor=actor)
        except Exception:
            shift = None
        if shift is None:
            self.shift_label.setText("لا توجد وردية مفتوحة")
            self.shift_label.setStyleSheet(f"color: {WARNING}; font-weight: 600;")
        else:
            self.shift_label.setText(
                f"وردية مفتوحة — {shift.user_name} — متوقع: {money_text(shift.expected_cash)}"
            )
            self.shift_label.setStyleSheet(f"color: {SUCCESS}; font-weight: 600;")

    def _tick(self) -> None:
        self.clock_label.setText(local_now(self.container.clock).strftime("%Y-%m-%d %H:%M"))
        self._refresh_shift()

    def _show_status(self, message: str) -> None:
        self.statusBar().showMessage(message, 8000)
        self._refresh_shift()

    # ------------------------------------------------------- catalogue updates
    def start_catalog_update_check(self) -> bool:
        """Start one silent background online-update check (manager only)."""
        actor = self.container.actor
        if actor is None or not actor.can(CATALOGUE_SYNC_VIEW):
            return False
        if self._catalog_update_worker is not None and self._catalog_update_worker.running:
            return False
        try:
            if not self.container.catalog_sync.auto_check_configured():
                return False
        except Exception as exc:  # pragma: no cover - defensive preflight
            logger.info("Catalog update preflight failed: %s", exc)
            return False
        worker = CatalogUpdateWorker(self.container, actor, parent=self)
        worker.finished.connect(self.handle_catalog_update_result)
        self._catalog_update_worker = worker
        worker.start()
        return True

    def handle_catalog_update_result(self, result: object) -> None:
        """Show a non-intrusive banner for verified updates (never for no-op/errors)."""
        actor = self.container.actor
        if actor is None or not actor.can(CATALOGUE_SYNC_VIEW):
            return
        if not isinstance(result, CatalogUpdateCheckResult):
            return
        self.catalog_update_message = result.message
        if result.status == CATALOG_UPDATE_AVAILABLE and result.pending:
            self._catalog_update_pending = result.pending[0]
            self._show_catalog_banner(
                result.message or f"يتوفر تحديث لدليل الأدوية: {result.pending[0].package_id}",
                "معاينة التحديث",
            )
        elif result.status == CATALOG_UPDATE_APPLIED:
            self._catalog_update_pending = None
            self._show_catalog_banner(
                result.message or "تم تطبيق تحديث دليل الأدوية تلقائيًا.",
                "عرض المزامنة",
            )
            current = self.current_page()
            if current is not None:
                try:
                    current.refresh()
                except Exception as exc:  # pragma: no cover - defensive refresh
                    logger.info("Page refresh after catalog update failed: %s", exc)
        else:
            logger.info("Catalog update check finished: %s — %s", result.status, result.message)

    def _show_catalog_banner(self, message: str, button_text: str) -> None:
        self.catalog_banner_label.setText(message)
        self.catalog_banner_button.setText(button_text)
        self.catalog_banner.setVisible(True)

    def _clear_catalog_banner(self) -> None:
        self.catalog_banner.setVisible(False)
        self.catalog_banner_label.setText("")
        self._catalog_update_pending = None

    def _on_catalog_applied(self) -> None:
        self._clear_catalog_banner()

    def _open_catalog_update(self) -> None:
        pending = self._catalog_update_pending
        if "catalogue_sync" not in self._factories:
            self._clear_catalog_banner()
            return
        self.open_page("catalogue_sync", pending if pending is not None else None)
        self._clear_catalog_banner()

    # ------------------------------------------------------------------ scanner
    def _on_scan(self, code: str) -> None:
        current = self.current_page()
        if isinstance(current, StocktakePage) and current.handle_scan(code):
            self.statusBar().showMessage(f"باركود الجرد: {code}", 4000)
            return
        if "pos" in self._factories:
            self.open_page("pos")
            page = self._pages.get("pos")
            if isinstance(page, PosPage):
                page.handle_scan(code)
                self.statusBar().showMessage(f"باركود: {code}", 4000)
            return
        self.statusBar().showMessage(f"باركود: {code} — شاشة البيع غير متاحة لهذا المستخدم", 6000)

    def simulate_scan(self, code: str) -> None:
        """Testing hook: behave exactly like a wedge scan."""
        self.router.simulate_scan(code)

    def reload_scanner_config(self) -> None:
        self.router.set_config(self.container.scanner_config())

    # ------------------------------------------------------------------ logout
    def mark_logging_out(self) -> None:
        """Tell closeEvent that the close is part of a logout, not an app exit."""
        self._logging_out = True

    def _on_update_launched(self) -> None:
        """Close cleanly so the external update helper can replace files.

        ``closed`` is still emitted (not a logout), letting the application
        event loop exit and release the database and single-instance mutex.
        """
        self._closing_for_update = True
        self.statusBar().showMessage("جارٍ تحديث البرنامج...", 0)
        self.close()

    def _adapt_sidebar_to_width(self, width: int) -> None:
        if width >= SIDEBAR_AUTO_COMPACT_WIDTH:
            self._sidebar_auto_armed = True
            self._sidebar_manual_expanded = False
            if self._sidebar_preferred_mode == "expanded" and self._sidebar_auto_compact:
                self._sidebar_auto_compact = False
                self._apply_sidebar_mode("expanded", animate=False, persist=False, auto=True)
        elif (
            self._sidebar_preferred_mode == "expanded"
            and not self._sidebar_auto_compact
            and not self._sidebar_manual_expanded
        ):
            self._sidebar_auto_armed = False
            self._sidebar_auto_compact = True
            self._apply_sidebar_mode("compact", animate=False, persist=False, auto=True)

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._adapt_sidebar_to_width(event.size().width())

    def changeEvent(self, event: QEvent) -> None:
        super().changeEvent(event)
        if event.type() == QEvent.Type.ScreenChangeInternal:
            screen = self.screen() or QGuiApplication.primaryScreen()
            if screen is not None:
                _initial, minimum = self._window_sizes(screen.availableGeometry().size())
                self.setMinimumSize(minimum)
            self._adapt_sidebar_to_width(self.width())

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        self._adapt_sidebar_to_width(self.width())

    def _logout(self) -> None:
        from pharmadesk.ui.widgets import confirm

        if not confirm(self, "تسجيل الخروج", "هل تريد تسجيل الخروج والعودة لشاشة الدخول؟"):
            return
        self.logout_requested.emit()

    def closeEvent(self, event: QCloseEvent) -> None:
        if self._app is not None:
            self._app.removeEventFilter(self.router)
        if self._catalog_update_worker is not None:
            self._catalog_update_worker.cancel()
        if not self._logging_out:
            self.closed.emit()
        super().closeEvent(event)


__all__ = ["MainWindow"]
