"""Signed master drug catalogue sync: preview a .pdcat package and apply atomically."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QDialogButtonBox,
    QFileDialog,
    QLabel,
    QTableWidget,
    QTabWidget,
    QWidget,
)

from pharmadesk.application.dto import (
    CatalogAppliedPackageRow,
    CatalogPendingUpdate,
    CatalogSyncApplyResult,
    CatalogSyncDrugPlan,
    CatalogSyncPreview,
    CatalogSyncStatus,
    CatalogSyncSummary,
    CatalogUpdateCheckResult,
)
from pharmadesk.application.permissions import CATALOGUE_SYNC_APPLY, CATALOGUE_SYNC_VIEW
from pharmadesk.application.trade_status import trade_status_label
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.ui.formatting import qty_text, unit_money_text
from pharmadesk.ui.pages.base import BasePage
from pharmadesk.ui.widgets import (
    Card,
    FormDialog,
    PageHeader,
    SectionTitle,
    attempt_value,
    configure_table,
    fill_table,
    ghost_button,
    info,
    primary_button,
    warning,
)

_ACTION_TEXT: dict[str, str] = {
    "create": "إنشاء",
    "update": "تحديث",
    "unchanged": "بدون تغيير",
    "skip": "تخطي",
    "conflict": "تعارض",
}

_SOURCE_TEXT: dict[str, str] = {
    "local": "محلي",
    "catalog": "دليل الأدوية",
}


def _action_label(action: str) -> str:
    return _ACTION_TEXT.get(action, action)


def summary_rows(summary: CatalogSyncSummary) -> list[list[str]]:
    return [
        ["الشركات المصنعة", "جديدة", str(summary.manufacturers_create)],
        ["الشركات المصنعة", "محدثة", str(summary.manufacturers_update)],
        ["الشركات المصنعة", "بدون تغيير", str(summary.manufacturers_unchanged)],
        ["الأصناف", "جديدة", str(summary.products_create)],
        ["الأصناف", "محدثة", str(summary.products_update)],
        ["الأصناف", "بدون تغيير", str(summary.products_unchanged)],
        ["الأصناف", "متخطاة (مستبعدة)", str(summary.products_skipped)],
        ["الأصناف", "متعارضة", str(summary.products_conflict)],
        ["الوحدات", "جديدة", str(summary.units_create)],
        ["الوحدات", "محدثة", str(summary.units_update)],
        ["الوحدات", "بدون تغيير", str(summary.units_unchanged)],
        ["الوحدات", "محذوفة", str(summary.units_removed)],
        ["المواد الفعالة", "مضافة", str(summary.ingredients_added)],
        ["المواد الفعالة", "محذوفة", str(summary.ingredients_removed)],
        ["الباركودات", "مضافة", str(summary.barcodes_added)],
        ["الباركودات", "محذوفة", str(summary.barcodes_removed)],
        ["الأسعار", "تغييرات سعر البيع", str(summary.price_changes)],
        ["التعارضات الحاجزة", "الإجمالي", str(summary.conflicts)],
    ]


def _drug_price_text(drug: CatalogSyncDrugPlan) -> str:
    parts: list[str] = []
    for unit in drug.units:
        if not unit.price_changed:
            continue
        old = unit_money_text(unit.old_price) if unit.old_price is not None else "—"
        parts.append(f"{unit.name_ar}: {old} ← {unit_money_text(unit.retail_price)}")
    return "؛ ".join(parts)


def _drug_removed_text(drug: CatalogSyncDrugPlan) -> str:
    parts: list[str] = []
    if drug.removed_units:
        parts.append("وحدات محذوفة: " + "، ".join(drug.removed_units))
    if drug.ingredients_added:
        parts.append("مواد مضافة: " + "، ".join(drug.ingredients_added))
    if drug.ingredients_removed:
        parts.append("مواد محذوفة: " + "، ".join(drug.ingredients_removed))
    return " | ".join(parts)


class CatalogSyncPreviewDialog(FormDialog):
    """Full, scrollable preview of a verified package before applying it."""

    def __init__(
        self,
        preview: CatalogSyncPreview,
        *,
        can_apply: bool,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(f"معاينة حزمة دليل الأدوية — {preview.package_id}", parent)
        self.preview = preview
        self.can_apply = can_apply
        self.apply_requested = False
        self.setMinimumSize(980, 580)
        self.resize(1140, 700)

        self.header_label = QLabel("")
        self.header_label.setWordWrap(True)
        self.header_label.setObjectName("Muted")
        self.form_host.addWidget(self.header_label)

        if preview.conflicts:
            conflict_note = QLabel(
                f"توجد {len(preview.conflicts)} تعارضات حاجزة. لا يمكن تطبيق الحزمة قبل حلها. "
                "لم يتم تعديل أي بيانات."
            )
            conflict_note.setObjectName("WarningText")
            conflict_note.setWordWrap(True)
            self.form_host.addWidget(conflict_note)
        elif not can_apply:
            no_perm = QLabel(
                "لديك صلاحية عرض المعاينة فقط. تطبيق الحزم يتطلب صلاحية "
                "«تطبيق مزامنة دليل الأدوية»."
            )
            no_perm.setObjectName("Muted")
            no_perm.setWordWrap(True)
            self.form_host.addWidget(no_perm)

        self.tabs = QTabWidget()
        self.summary_table = QTableWidget()
        configure_table(
            self.summary_table,
            ["القسم", "البند", "العدد"],
            stretch=(1,),
        )
        fill_table(self.summary_table, summary_rows(preview.summary))
        self.tabs.addTab(self.summary_table, "الملخص")

        self.conflicts_table = QTableWidget()
        configure_table(
            self.conflicts_table,
            ["النوع", "الكود العالمي", "الصنف", "التفاصيل"],
            stretch=(3,),
        )
        fill_table(
            self.conflicts_table,
            [
                [
                    item.code,
                    item.global_code,
                    item.product_name or "—",
                    item.message,
                ]
                for item in preview.conflicts
            ],
        )
        self.tabs.addTab(self.conflicts_table, "التعارضات")

        self.manufacturers_table = QTableWidget()
        configure_table(
            self.manufacturers_table,
            ["الكود", "الاسم", "الدولة", "الإجراء", "الاسم السابق", "الدولة السابقة"],
            stretch=(1,),
        )
        fill_table(
            self.manufacturers_table,
            [
                [
                    item.code,
                    item.name,
                    item.country,
                    _action_label(item.action),
                    item.old_name,
                    item.old_country,
                ]
                for item in preview.manufacturers
            ],
        )
        self.tabs.addTab(self.manufacturers_table, "الشركات المصنعة")

        self.drugs_table = QTableWidget()
        configure_table(
            self.drugs_table,
            [
                "الكود العالمي",
                "الاسم",
                "الشركة",
                "الإجراء",
                "الوحدة الأساسية",
                "حالة التداول",
                "ملاحظات",
            ],
            stretch=(1, 6),
        )
        fill_table(
            self.drugs_table,
            [
                [
                    drug.global_code,
                    drug.name_ar,
                    drug.manufacturer_code,
                    _action_label(drug.action),
                    drug.base_unit_name,
                    (
                        f"{trade_status_label(drug.old_trade_status)} ← "
                        f"{trade_status_label(drug.trade_status)}"
                        if drug.old_trade_status and drug.old_trade_status != drug.trade_status
                        else trade_status_label(drug.trade_status)
                    ),
                    (
                        "مستبعد من الحزمة (skipped_global_codes)"
                        if drug.skipped
                        else ("تعارض حاجز" if drug.conflict else "")
                    ),
                ]
                for drug in preview.drugs
            ],
        )
        self.tabs.addTab(self.drugs_table, "الأدوية")

        self.units_table = QTableWidget()
        configure_table(
            self.units_table,
            [
                "الصنف",
                "الوحدة",
                "الإجراء",
                "المعامل",
                "السعر الجديد",
                "تغيير السعر",
                "باركودات مضافة",
                "باركودات محذوفة",
            ],
            stretch=(0,),
        )
        unit_rows: list[list[str]] = []
        for drug in preview.drugs:
            for unit in drug.units:
                unit_rows.append(
                    [
                        drug.name_ar,
                        unit.name_ar,
                        _action_label(unit.action),
                        qty_text(unit.factor_to_base),
                        unit_money_text(unit.retail_price),
                        (
                            f"{unit_money_text(unit.old_price)} ← "
                            f"{unit_money_text(unit.retail_price)}"
                            if unit.price_changed and unit.old_price is not None
                            else ""
                        ),
                        "، ".join(unit.barcodes_added),
                        "، ".join(unit.barcodes_removed),
                    ]
                )
        fill_table(self.units_table, unit_rows)
        self.tabs.addTab(self.units_table, "الوحدات والباركودات")

        self.changes_table = QTableWidget()
        configure_table(
            self.changes_table,
            ["الصنف", "وحدات محذوفة", "مواد فعالة مضافة", "مواد فعالة محذوفة", "تغييرات الأسعار"],
            stretch=(4,),
        )
        fill_table(
            self.changes_table,
            [
                [
                    drug.name_ar,
                    "، ".join(drug.removed_units),
                    "، ".join(drug.ingredients_added),
                    "، ".join(drug.ingredients_removed),
                    _drug_price_text(drug),
                ]
                for drug in preview.drugs
                if drug.removed_units
                or drug.ingredients_added
                or drug.ingredients_removed
                or drug.units
            ],
        )
        self.tabs.addTab(self.changes_table, "الحذف والمواد والأسعار")

        self.form_host.addWidget(self.tabs, 1)

        self.header_label.setText(
            f"الحزمة: {preview.package_id} | التسلسل: {preview.sequence} "
            f"(آخر تسلسل مطبق: {preview.expected_last_sequence}، المتوقع: "
            f"{preview.expected_last_sequence + 1}) | المفتاح: {preview.key_id} | "
            f"تاريخ الإنشاء: {preview.created_at}\n"
            f"بصمة الخطة: {preview.plan_hash}\n"
            f"المستبعدون: {'، '.join(preview.skipped_global_codes) or 'لا أحد'}"
            + (
                " | ⚠ تتضمن الحزمة تغيير أسعار بيع ويتطلب التطبيق صلاحية تغيير الأسعار"
                if preview.requires_price_change
                else ""
            )
        )

        ok_button = self.buttons.button(QDialogButtonBox.StandardButton.Ok)
        cancel_button = self.buttons.button(QDialogButtonBox.StandardButton.Cancel)
        if can_apply and not preview.conflicts:
            ok_button.setText("تطبيق الحزمة")
            ok_button.setEnabled(True)
            cancel_button.setText("إلغاء")
        else:
            ok_button.setText("إغلاق")
            ok_button.setEnabled(True)
            cancel_button.setVisible(False)

    def on_accept(self) -> None:
        preview = self.preview
        if self.can_apply and not preview.conflicts:
            self.apply_requested = True
        self.accept()


class CatalogueSyncPage(BasePage):
    catalog_applied = Signal()

    def __init__(self, container: AppContainer, parent: QWidget | None = None) -> None:
        super().__init__(container, parent)
        self._pending_path: Path | None = None
        self._preview: CatalogSyncPreview | None = None
        self._last_result: CatalogSyncApplyResult | None = None

        header = PageHeader(
            "مزامنة دليل الأدوية",
            "حزم موقّعة بصيغة .pdcat — معاينة كاملة دون تعديل البيانات ثم تطبيق ذري",
        )
        self.choose_button = primary_button("اختيار حزمة .pdcat")
        self.choose_button.clicked.connect(self._choose_file)
        self.refresh_button = ghost_button("تحديث الحالة")
        self.refresh_button.clicked.connect(self.refresh)
        header.add_action(self.choose_button)
        header.add_action(self.refresh_button)
        self.root.addWidget(header)

        status_card = Card()
        status_card.body.addWidget(SectionTitle("حالة مزامنة دليل الأدوية"))
        self.status_label = QLabel("")
        self.status_label.setWordWrap(True)
        self.status_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        status_card.body.addWidget(self.status_label)
        self.online_label = QLabel("")
        self.online_label.setObjectName("Muted")
        self.online_label.setWordWrap(True)
        status_card.body.addWidget(self.online_label)
        self.keys_label = QLabel("")
        self.keys_label.setObjectName("Muted")
        self.keys_label.setWordWrap(True)
        status_card.body.addWidget(self.keys_label)
        hint = QLabel(
            "المزامنة عبر الإنترنت مفعّلة افتراضيًا عبر مصدر دليل الأدوية الرسمي، والفحص "
            "التلقائي يعمل في الخلفية دون تطبيق تلقائي. التطبيق محلي بالكامل: التوقيع "
            "يُتحقق بمفاتيح CATALOG_PUBLIC_KEYS المهيأة، والمعاينة لا تغيّر أي بيانات، "
            "والتطبيق يُرفض إذا تغيرت البيانات أو انتهت صلاحية المعاينة. تغيير الوحدة "
            "الأساسية لصنف مرتبط، أو تعارض الباركود، أو حذف وحدة مستخدمة يُظهر تعارضًا حاجزًا."
        )
        hint.setObjectName("Muted")
        hint.setWordWrap(True)
        status_card.body.addWidget(hint)
        self.root.addWidget(status_card)

        summary_card = Card()
        summary_card.body.addWidget(SectionTitle("ملخص آخر معاينة / تطبيق"))
        self.preview_label = QLabel("لم يتم اختيار حزمة بعد.")
        self.preview_label.setWordWrap(True)
        self.preview_label.setObjectName("Muted")
        summary_card.body.addWidget(self.preview_label)
        self.summary_table = QTableWidget()
        configure_table(self.summary_table, ["القسم", "البند", "العدد"], stretch=(1,))
        summary_card.body.addWidget(self.summary_table)
        self.conflicts_table = QTableWidget()
        configure_table(
            self.conflicts_table,
            ["النوع", "الكود العالمي", "الصنف", "التفاصيل"],
            stretch=(3,),
        )
        summary_card.body.addWidget(self.conflicts_table)
        self.root.addWidget(summary_card)

        history_card = Card()
        history_card.body.addWidget(SectionTitle("سجل الحزم المطبقة"))
        self.history_table = QTableWidget()
        configure_table(
            self.history_table,
            [
                "التسلسل",
                "معرّف الحزمة",
                "المفتاح",
                "تاريخ التطبيق",
                "الأدوية",
                "جديدة",
                "محدثة",
                "مستبعدة",
                "المستخدم",
            ],
            stretch=(1,),
        )
        history_card.body.addWidget(self.history_table)
        history_card.body.addStretch(1)
        self.root.addWidget(history_card)

        self.choose_button.setVisible(self.actor.can(CATALOGUE_SYNC_VIEW))
        self.refresh()

    def refresh(self) -> None:
        ok, status = attempt_value(self, lambda: self.container.catalog_sync.status(self.actor))
        if ok and isinstance(status, CatalogSyncStatus):
            self._show_status(status)
        ok, applied = attempt_value(
            self,
            lambda: self.container.catalog_sync.list_applied(self.actor, limit=100),
        )
        if ok and applied is not None:
            self._show_history(list(applied))

    def _show_status(self, status: CatalogSyncStatus) -> None:
        last = (
            f"آخر حزمة مطبقة: {status.last_package_id} (تسلسل {status.last_sequence}) "
            f"بتاريخ {status.updated_at or '—'}"
            if status.last_package_id
            else "لم تُطبَّق أي حزمة بعد"
        )
        self.status_label.setText(
            f"{last}\n"
            f"آخر تسلسل مطبق: {status.last_sequence} | التسلسل المتوقع للحزمة التالية: "
            f"{status.next_sequence}\n"
            f"المفتاح المستخدم آخر مرة: {status.last_key_id or '—'} | "
            f"بصمة آخر خطة: {status.last_plan_hash or '—'}\n"
            f"عدد الحزم المطبقة: {status.applied_package_count}"
        )
        self.online_label.setText(
            f"المزامنة عبر الإنترنت: مفعّلة ({status.online_base_url})"
            if status.online_enabled
            else "المزامنة عبر الإنترنت: معطّلة — الوضع المحلي فقط"
        )
        self.keys_label.setText(
            "مفاتيح التحقق المهيأة (CATALOG_PUBLIC_KEYS): "
            + ("، ".join(status.keyring_key_ids) if status.keyring_key_ids else "لا توجد")
        )

    def _show_history(self, rows: list[CatalogAppliedPackageRow]) -> None:
        fill_table(
            self.history_table,
            [
                [
                    str(row.sequence),
                    row.package_id,
                    row.key_id,
                    row.applied_at[:19],
                    str(row.drug_count),
                    str(row.created_product_count),
                    str(row.updated_product_count),
                    str(row.skipped_count),
                    row.applied_by_name,
                ]
                for row in rows
            ],
            row_ids=[row.id for row in rows],
        )

    def _choose_file(self) -> None:
        target, _filter = QFileDialog.getOpenFileName(
            self,
            "اختيار حزمة دليل الأدوية",
            str(self.container.paths.data),
            "حزم دليل الأدوية (*.pdcat)",
        )
        if not target:
            return
        self.preview_file(Path(target))

    def focus_on(self, payload: object) -> None:
        """Open the preview for a checked/staged online update payload."""
        if isinstance(payload, CatalogUpdateCheckResult):
            if payload.pending:
                self.focus_on(payload.pending[0])
            return
        path: Path | None = None
        if isinstance(payload, CatalogPendingUpdate):
            if payload.package_path:
                path = Path(payload.package_path)
        elif isinstance(payload, (Path, str)):
            path = Path(payload)
        if path is None:
            warning(
                self,
                "تحديث دليل الأدوية",
                "ملف الحزمة المحمّلة غير متاح للمعاينة. اختر الحزمة يدويًا أو أعد الفحص.",
            )
            return
        if not path.is_file():
            warning(
                self,
                "تحديث دليل الأدوية",
                f"ملف الحزمة المحمّلة مؤقتًا غير موجود: {path}",
            )
            return
        self.preview_file(path)

    def preview_file(self, path: Path) -> CatalogSyncPreview | None:
        """Verify and preview a package file, then open the full preview dialog."""
        ok, preview = attempt_value(
            self,
            lambda: self.container.catalog_sync.preview_file(self.actor, path),
        )
        if not ok or not isinstance(preview, CatalogSyncPreview):
            return None
        self._pending_path = path
        self._preview = preview
        self._show_preview(preview)
        dialog = CatalogSyncPreviewDialog(
            preview,
            can_apply=self.actor.can(CATALOGUE_SYNC_APPLY),
            parent=self,
        )
        if dialog.exec() and dialog.apply_requested:
            self.apply_pending()
        return preview

    def apply_pending(self) -> bool:
        """Apply the exact previewed plan; refuses stale previews and conflicts."""
        preview = self._preview
        path = self._pending_path
        if preview is None or path is None:
            warning(self, "مزامنة دليل الأدوية", "اختر حزمة وراجع معاينتها أولًا")
            return False
        if preview.conflicts:
            warning(
                self,
                "مزامنة دليل الأدوية",
                "لا يمكن تطبيق الحزمة لوجود تعارضات حاجزة. لم يتم تعديل أي بيانات.",
            )
            return False
        ok, result = attempt_value(
            self,
            lambda: self.container.catalog_sync.apply_file(
                self.actor,
                path,
                plan_hash=preview.plan_hash,
                expected_sequence=preview.expected_last_sequence,
            ),
        )
        self._pending_path = None
        self._preview = None
        if not ok or not isinstance(result, CatalogSyncApplyResult):
            self.refresh()
            return False
        self._last_result = result
        self.preview_label.setText(
            f"تم تطبيق الحزمة {result.package_id} (تسلسل {result.sequence}) بنجاح بتاريخ "
            f"{result.applied_at[:19]}. أصناف جديدة: {len(result.created_product_ids)} — "
            f"أصناف محدثة: {len(result.updated_product_ids)} — "
            f"مستبعدة: {', '.join(result.skipped_global_codes) or 'لا أحد'}."
        )
        self.refresh()
        info(
            self,
            "تطبيق حزمة دليل الأدوية",
            f"تم تطبيق الحزمة {result.package_id} (تسلسل {result.sequence}).\n"
            f"أصناف جديدة: {len(result.created_product_ids)} | "
            f"أصناف محدثة: {len(result.updated_product_ids)} | "
            f"شركات جديدة: {result.created_manufacturer_count} | "
            f"شركات محدثة: {result.updated_manufacturer_count}",
        )
        self.catalog_applied.emit()
        return True

    def _show_preview(self, preview: CatalogSyncPreview) -> None:
        self.preview_label.setText(
            f"الحزمة: {preview.package_id} | التسلسل: {preview.sequence} | "
            f"المفتاح: {preview.key_id} | التاريخ: {preview.created_at}\n"
            f"بصمة الخطة: {preview.plan_hash}\n"
            f"المستبعدون: {'، '.join(preview.skipped_global_codes) or 'لا أحد'}"
            + (
                " | ⚠ تتضمن تغيير أسعار بيع (تتطلب صلاحية تغيير الأسعار)"
                if preview.requires_price_change
                else ""
            )
            + (
                f" | ⚠ تعارضات حاجزة: {len(preview.conflicts)}"
                if preview.conflicts
                else " | لا تعارضات حاجزة"
            )
        )
        fill_table(self.summary_table, summary_rows(preview.summary))
        fill_table(
            self.conflicts_table,
            [
                [
                    item.code,
                    item.global_code,
                    item.product_name or "—",
                    item.message,
                ]
                for item in preview.conflicts
            ],
        )


__all__ = [
    "CatalogSyncPreviewDialog",
    "CatalogueSyncPage",
    "summary_rows",
]
