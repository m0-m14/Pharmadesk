"""Zero-touch catalogue updates: settings, background check, UI banner and workflow."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar, cast

import pytest
from PySide6.QtWidgets import QLabel
from tests.support import (
    CATALOG_KEY_ID,
    cashier,
    catalog_barcode,
    catalog_drug,
    catalog_keyring,
    catalog_package,
    catalog_unit,
    signed_catalog_package,
    user_with_role,
)

from pharmadesk.application.catalog_online import CatalogOnlineError
from pharmadesk.application.catalog_sync_service import (
    CATALOG_UPDATE_APPLIED,
    CATALOG_UPDATE_AVAILABLE,
    CATALOG_UPDATE_DISABLED,
    CATALOG_UPDATE_ERROR,
    CATALOG_UPDATE_UP_TO_DATE,
    CatalogSyncService,
)
from pharmadesk.application.dto import CatalogPendingUpdate, CatalogUpdateCheckResult
from pharmadesk.application.errors import BusyDatabaseError, ValidationError
from pharmadesk.application.permissions import (
    CATALOGUE_SYNC_APPLY,
    CATALOGUE_SYNC_VIEW,
    Actor,
    PermissionDeniedError,
)
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.infrastructure.persistence.session import DEFAULT_CATALOG_URL
from pharmadesk.ui import widgets as widgets_module
from pharmadesk.ui.catalog_updates import CatalogUpdateWorker
from pharmadesk.ui.main_window import MainWindow
from pharmadesk.ui.pages import catalogue_sync as catalogue_sync_module
from pharmadesk.ui.pages.settings import SettingsPage

ROOT = Path(__file__).resolve().parents[2]
BASE = "https://catalog.example.test"


class _FakeTransport:
    def __init__(
        self,
        packages: dict[int, bytes],
        *,
        base: str = BASE,
        fail_manifest: bool = False,
    ) -> None:
        self.packages = packages
        self.base = base
        self.fail_manifest = fail_manifest
        self.calls: list[str] = []
        entries = []
        for sequence, signed in sorted(packages.items()):
            entries.append(
                {
                    "package_id": f"pkg-{sequence:03d}",
                    "sequence": sequence,
                    "key_id": CATALOG_KEY_ID,
                    "sha256": hashlib.sha256(signed).hexdigest(),
                    "size_bytes": len(signed),
                    "url": f"/v1/catalog/packages/pkg-{sequence:03d}.pdcat",
                }
            )
        self.manifest_body = json.dumps(
            {
                "format": "pharmadesk.catalog.manifest/1",
                "latest_sequence": max(packages, default=0),
                "packages": entries,
            }
        ).encode("utf-8")

    def __call__(self, url: str, _timeout: float) -> tuple[int, bytes]:
        self.calls.append(url)
        if url.startswith(f"{self.base}/v1/catalog/manifest?"):
            if self.fail_manifest:
                raise OSError("offline")
            return 200, self.manifest_body
        prefix = f"{self.base}/v1/catalog/packages/"
        if url.startswith(prefix):
            name = url[len(prefix):]
            if name.startswith("pkg-") and name.endswith(".pdcat"):
                sequence = int(name[4:-6])
                if sequence in self.packages:
                    return 200, self.packages[sequence]
        return 404, b""


def _signed(
    sequence: int,
    *,
    global_code: str = "AUTO-001",
    price: str = "25.00",
    barcode_n: int = 1,
    base_unit: str = "علبة",
    name_ar: str = "دواء التحديث التلقائي",
) -> bytes:
    package = catalog_package(
        sequence=sequence,
        package_id=f"pkg-{sequence:03d}",
        drugs=(
            catalog_drug(
                global_code,
                name_ar=name_ar,
                base_unit_name=base_unit,
                units=(
                    catalog_unit(
                        base_unit,
                        factor_to_base="1",
                        retail_price=price,
                        is_default_sale=True,
                        is_default_purchase=True,
                        barcodes=(catalog_barcode(barcode_n),),
                    ),
                ),
            ),
        ),
    )
    return signed_catalog_package(package)


def _service(
    app: AppContainer,
    tmp_path: Path,
    transport: _FakeTransport,
) -> CatalogSyncService:
    service = CatalogSyncService(
        app.db,
        app.clock,
        keyring=catalog_keyring(),
        staging_dir=tmp_path / "catalog_updates",
        transport=transport,
    )
    app.catalog_sync = service
    return service


def _prices(app: AppContainer, actor: Actor) -> dict[str, str]:
    return {row.name_ar: str(row.retail_price) for row in app.catalog.search_products(actor=actor)}


# ------------------------------------------------------------------ settings
def test_catalog_update_settings_defaults_and_validation(
    container: AppContainer, admin: object
) -> None:
    actor = cast(Actor, admin)
    settings = container.settings
    assert settings.get_bool("catalog.auto_check_enabled") is True
    assert settings.get_bool("catalog.auto_apply_enabled") is False
    assert settings.get_str("catalog.online_url") == DEFAULT_CATALOG_URL
    assert settings.get_str("catalog.online_url") == "https://m0-m14.github.io/Pharmadesk/"
    assert settings.all(actor)["catalog.online_url"] == DEFAULT_CATALOG_URL

    settings.update(
        actor,
        {
            "catalog.online_url": " https://catalog.example.test/ ",
            "catalog.auto_check_enabled": True,
            "catalog.auto_apply_enabled": True,
        },
    )
    assert settings.get_str("catalog.online_url") == BASE
    assert settings.get_bool("catalog.auto_apply_enabled") is True

    settings.update(actor, {"catalog.online_url": "   "})
    assert settings.get_str("catalog.online_url") == DEFAULT_CATALOG_URL
    settings.update(actor, {"catalog.online_url": "https://m0-m14.github.io/Pharmadesk"})
    assert settings.get_str("catalog.online_url") == DEFAULT_CATALOG_URL
    settings.update(actor, {"catalog.online_url": "https://m0-m14.github.io/Pharmadesk/"})
    assert settings.get_str("catalog.online_url") == DEFAULT_CATALOG_URL
    settings.update(actor, {"catalog.online_url": BASE})

    with pytest.raises(CatalogOnlineError):
        settings.update(actor, {"catalog.online_url": "http://insecure.example.test"})
    with pytest.raises(ValidationError):
        settings.update(actor, {"catalog.auto_apply_enabled": "maybe"})
    with pytest.raises(ValidationError):
        settings.update(
            actor,
            {"catalog.auto_check_enabled": False, "catalog.auto_apply_enabled": True},
        )
    # Rejected updates are atomic: the previous valid values remain.
    assert settings.get_bool("catalog.auto_check_enabled") is True
    assert settings.get_bool("catalog.auto_apply_enabled") is True

    settings.update(
        actor,
        {"catalog.auto_check_enabled": False, "catalog.auto_apply_enabled": False},
    )
    assert settings.get_bool("catalog.auto_check_enabled") is False
    assert settings.get_bool("catalog.auto_apply_enabled") is False


# ------------------------------------------------------------- service checks
def test_check_for_updates_stages_pending_without_changing_prices(
    container: AppContainer, admin: object, tmp_path: Path
) -> None:
    actor = cast(Actor, admin)
    signed = _signed(1)
    transport = _FakeTransport({1: signed})
    service = _service(container, tmp_path, transport)
    container.settings.update(actor, {"catalog.online_url": BASE})

    result = service.check_for_updates(actor)
    assert result.status == CATALOG_UPDATE_AVAILABLE
    assert result.has_update is True
    assert result.last_sequence == 0
    assert result.latest_sequence == 1
    assert result.online_base_url == BASE
    assert len(result.pending) == 1
    pending = result.pending[0]
    assert pending.package_id == "pkg-001"
    assert pending.sequence == 1
    assert pending.key_id == CATALOG_KEY_ID
    assert pending.preview.conflicts == ()
    assert pending.preview.requires_price_change is False

    staged = Path(pending.package_path)
    assert staged.name == "catalog-update-0001.pdcat"
    assert staged.parent == tmp_path / "catalog_updates"
    assert staged.read_bytes() == signed
    assert transport.calls == [
        f"{BASE}/v1/catalog/manifest?since=0",
        f"{BASE}/v1/catalog/packages/pkg-001.pdcat",
    ]
    # Nothing was applied: prices and products are unchanged.
    assert service.status(actor).last_sequence == 0
    assert service.list_applied(actor) == []
    assert _prices(container, actor) == {}

    status = service.status(actor)
    assert status.online_enabled is True
    assert status.online_base_url == BASE


def test_check_for_updates_auto_applies_all_packages_in_order(
    container: AppContainer, admin: object, tmp_path: Path
) -> None:
    actor = cast(Actor, admin)
    first = _signed(1, global_code="AUTO-001", price="25.00", barcode_n=1)
    second = _signed(
        2,
        global_code="AUTO-002",
        price="30.00",
        barcode_n=2,
        name_ar="دواء ثانٍ تلقائي",
    )
    transport = _FakeTransport({1: first, 2: second})
    service = _service(container, tmp_path, transport)
    container.settings.update(
        actor,
        {"catalog.online_url": BASE, "catalog.auto_apply_enabled": True},
    )

    result = service.check_for_updates(actor)
    assert result.status == CATALOG_UPDATE_APPLIED
    assert result.pending == ()
    assert [item.sequence for item in result.applied] == [1, 2]
    assert result.last_sequence == 2
    assert result.latest_sequence == 2
    status = service.status(actor)
    assert status.last_sequence == 2
    assert status.last_package_id == "pkg-002"
    assert _prices(container, actor) == {
        "دواء التحديث التلقائي": "25.0000",
        "دواء ثانٍ تلقائي": "30.0000",
    }
    assert list((tmp_path / "catalog_updates").glob("*.pdcat")) == []

    # A second check finds nothing new and does not download packages again.
    transport.calls.clear()
    up_to_date = service.check_for_updates(actor)
    assert up_to_date.status == CATALOG_UPDATE_UP_TO_DATE
    assert up_to_date.latest_sequence == 2
    assert transport.calls == [f"{BASE}/v1/catalog/manifest?since=2"]


def test_auto_apply_requires_price_permission_and_leaves_package_pending(
    container: AppContainer, admin: object, tmp_path: Path
) -> None:
    admin_actor = cast(Actor, admin)
    first = _signed(1, price="25.00")
    second = _signed(2, price="30.00")
    transport = _FakeTransport({1: first, 2: second})
    service = _service(container, tmp_path, transport)
    container.settings.update(
        admin_actor,
        {"catalog.online_url": BASE, "catalog.auto_apply_enabled": True},
    )
    preview = service.preview_package(admin_actor, first)
    service.apply_package(
        admin_actor,
        first,
        plan_hash=preview.plan_hash,
        expected_sequence=preview.expected_last_sequence,
    )

    no_price_permission = Actor(
        user_id=admin_actor.user_id,
        username=admin_actor.username,
        full_name=admin_actor.full_name,
        role_code=admin_actor.role_code,
        permissions=frozenset({CATALOGUE_SYNC_VIEW, CATALOGUE_SYNC_APPLY}),
    )
    result = service.check_for_updates(no_price_permission)
    assert result.status == CATALOG_UPDATE_AVAILABLE
    assert result.last_sequence == 1
    assert len(result.pending) == 1
    assert result.pending[0].sequence == 2
    assert result.pending[0].preview.requires_price_change is True
    assert service.status(admin_actor).last_sequence == 1
    assert _prices(container, admin_actor) == {"دواء التحديث التلقائي": "25.0000"}
    assert Path(result.pending[0].package_path).name == "catalog-update-0002.pdcat"

    # With the price permission, the same check applies the pending package.
    applied = service.check_for_updates(admin_actor)
    assert applied.status == CATALOG_UPDATE_APPLIED
    assert [item.sequence for item in applied.applied] == [2]
    assert service.status(admin_actor).last_sequence == 2
    assert _prices(container, admin_actor) == {"دواء التحديث التلقائي": "30.0000"}


def test_auto_apply_does_not_apply_package_with_blocking_conflicts(
    container: AppContainer, admin: object, tmp_path: Path
) -> None:
    actor = cast(Actor, admin)
    first = _signed(1, base_unit="علبة")
    conflicting = _signed(2, base_unit="عبوة", barcode_n=2)
    transport = _FakeTransport({1: first, 2: conflicting})
    service = _service(container, tmp_path, transport)
    container.settings.update(
        actor,
        {"catalog.online_url": BASE, "catalog.auto_apply_enabled": True},
    )
    # The first package is applied automatically, then the check stops at the
    # conflicting second package and stages it for manual review.
    result = service.check_for_updates(actor)
    assert result.status == CATALOG_UPDATE_AVAILABLE
    assert [item.sequence for item in result.applied] == [1]
    assert result.last_sequence == 1
    assert len(result.pending) == 1
    assert result.pending[0].sequence == 2
    assert result.pending[0].preview.conflicts != ()
    assert service.status(actor).last_sequence == 1
    assert Path(result.pending[0].package_path).is_file()

    again = service.check_for_updates(actor)
    assert again.status == CATALOG_UPDATE_AVAILABLE
    assert again.applied == ()
    assert again.pending[0].sequence == 2
    assert service.status(actor).last_sequence == 1


def test_auto_apply_database_errors_stage_pending_and_preview_errors_are_reported(
    container: AppContainer,
    admin: object,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    actor = cast(Actor, admin)
    container.settings.update(actor, {"catalog.online_url": BASE})
    service = _service(container, tmp_path, _FakeTransport({1: _signed(1)}))

    def _preview_busy(*_args: object, **_kwargs: object) -> object:
        raise BusyDatabaseError()

    monkeypatch.setattr(service, "preview_package", _preview_busy)
    preview_error = service.check_for_updates(actor, force=True, auto_apply=True)
    assert preview_error.status == CATALOG_UPDATE_ERROR
    assert preview_error.pending == ()
    assert preview_error.message

    monkeypatch.undo()
    service = _service(container, tmp_path, _FakeTransport({1: _signed(1)}))

    def _apply_busy(*_args: object, **_kwargs: object) -> object:
        raise BusyDatabaseError()

    monkeypatch.setattr(service, "apply_package", _apply_busy)
    apply_error = service.check_for_updates(actor, force=True, auto_apply=True)
    assert apply_error.status == CATALOG_UPDATE_AVAILABLE
    assert apply_error.applied == ()
    assert len(apply_error.pending) == 1
    assert "تعذر التطبيق التلقائي" in apply_error.message
    assert Path(apply_error.pending[0].package_path).is_file()
    assert service.status(actor).last_sequence == 0
    assert _prices(container, actor) == {}


def test_check_for_updates_reports_errors_and_respects_disabled_and_permissions(
    container: AppContainer, admin: object, tmp_path: Path
) -> None:
    actor = cast(Actor, admin)
    default_transport = _FakeTransport({1: b"not-a-signed-package"})
    service = _service(container, tmp_path, default_transport)

    # No stored URL -> the official default URL is used, never offline.
    default_status = service.status(actor)
    assert default_status.online_enabled is True
    assert default_status.online_base_url == DEFAULT_CATALOG_URL.rstrip("/")
    assert service.auto_check_configured() is True
    default_check = service.check_for_updates(actor)
    assert default_check.status == CATALOG_UPDATE_ERROR
    assert default_transport.calls
    assert default_transport.calls[0].startswith(DEFAULT_CATALOG_URL.rstrip("/"))
    assert _prices(container, actor) == {}

    container.settings.update(actor, {"catalog.online_url": BASE})
    invalid = service.check_for_updates(actor)
    assert invalid.status == CATALOG_UPDATE_ERROR
    assert invalid.pending == ()
    assert invalid.message
    assert service.status(actor).last_sequence == 0

    offline = _service(container, tmp_path, _FakeTransport({1: _signed(1)}, fail_manifest=True))
    offline_result = offline.check_for_updates(actor)
    assert offline_result.status == CATALOG_UPDATE_ERROR
    assert offline_result.pending == ()

    # Disabling automatic checks skips the network unless forced.
    container.settings.update(actor, {"catalog.auto_check_enabled": False})
    skipped_transport = _FakeTransport({1: _signed(1)})
    skipped = _service(container, tmp_path, skipped_transport)
    disabled = skipped.check_for_updates(actor)
    assert disabled.status == CATALOG_UPDATE_DISABLED
    assert skipped_transport.calls == []
    forced = skipped.check_for_updates(actor, force=True)
    assert forced.status == CATALOG_UPDATE_AVAILABLE
    assert skipped_transport.calls

    # Non-managers cannot run the check at all.
    shop_cashier = cashier(container, actor)
    with pytest.raises(PermissionDeniedError):
        skipped.check_for_updates(shop_cashier, force=True)


# --------------------------------------------------------------------- worker
def test_background_worker_emits_result_and_converts_exceptions(qtbot: object) -> None:
    result = CatalogUpdateCheckResult(
        status=CATALOG_UPDATE_UP_TO_DATE,
        last_sequence=3,
        latest_sequence=3,
        message="ok",
    )

    class _Sync:
        def check_for_updates(self, actor: Actor, *, force: bool, auto_apply: bool | None):
            assert actor.username == "admin"
            assert force is False
            assert auto_apply is None
            return result

    fake_actor = cast(Actor, SimpleNamespace(username="admin"))
    worker = CatalogUpdateWorker(SimpleNamespace(catalog_sync=_Sync()), fake_actor)
    received: list[object] = []
    worker.finished.connect(received.append)
    with qtbot.waitSignal(worker.finished, timeout=3000):  # type: ignore[attr-defined]
        worker.start()
    assert received == [result]

    class _Broken:
        def check_for_updates(self, actor: Actor, *, force: bool, auto_apply: bool | None):
            raise RuntimeError("boom")

    broken = CatalogUpdateWorker(SimpleNamespace(catalog_sync=_Broken()), fake_actor)
    broken_result: list[CatalogUpdateCheckResult] = []
    broken.finished.connect(broken_result.append)
    with qtbot.waitSignal(broken.finished, timeout=3000):  # type: ignore[attr-defined]
        broken.start()
    assert len(broken_result) == 1
    assert broken_result[0].status == CATALOG_UPDATE_ERROR
    assert "boom" in broken_result[0].message


# ------------------------------------------------------------------------- UI
class _FakePreviewDialog:
    instances: ClassVar[list[_FakePreviewDialog]] = []

    def __init__(
        self,
        preview: object,
        *,
        can_apply: bool,
        parent: object = None,
    ) -> None:
        self.preview = preview
        self.can_apply = can_apply
        self.parent = parent
        self.apply_requested = False
        _FakePreviewDialog.instances.append(self)

    def exec(self) -> int:
        if self.can_apply and self.preview.conflicts == ():  # type: ignore[attr-defined]
            self.apply_requested = True
        return 1


def test_main_window_banner_opens_preview_and_applies_in_one_click(
    qtbot: object,
    container: AppContainer,
    admin: object,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    actor = cast(Actor, admin)
    signed = _signed(1)
    transport = _FakeTransport({1: signed})
    service = _service(container, tmp_path, transport)
    container.settings.update(
        actor,
        {"catalog.auto_check_enabled": False, "catalog.online_url": BASE},
    )
    result = service.check_for_updates(actor, force=True)
    assert result.status == CATALOG_UPDATE_AVAILABLE

    _FakePreviewDialog.instances.clear()
    monkeypatch.setattr(catalogue_sync_module, "CatalogSyncPreviewDialog", _FakePreviewDialog)
    infos: list[tuple[str, str]] = []
    warnings: list[tuple[str, str]] = []
    errors: list[BaseException] = []
    monkeypatch.setattr(
        catalogue_sync_module, "info", lambda parent, title, text: infos.append((title, text))
    )
    monkeypatch.setattr(
        catalogue_sync_module,
        "warning",
        lambda parent, title, text: warnings.append((title, text)),
    )
    monkeypatch.setattr(widgets_module, "show_exception", lambda parent, exc: errors.append(exc))

    window = MainWindow(container)
    qtbot.addWidget(window)  # type: ignore[attr-defined]
    assert window.start_catalog_update_check() is False
    assert window.catalog_banner.isHidden() is True

    window.handle_catalog_update_result(result)
    assert window.catalog_banner.isHidden() is False
    assert "pkg-001" in window.catalog_banner_label.text()
    assert window.catalog_banner_button.text() == "معاينة التحديث"

    window.catalog_banner_button.click()
    assert window.active_key() == "catalogue_sync"
    assert len(_FakePreviewDialog.instances) == 1
    assert _FakePreviewDialog.instances[0].can_apply is True
    assert errors == [] and warnings == []
    assert len(infos) == 1
    assert service.status(actor).last_sequence == 1
    assert _prices(container, actor) == {"دواء التحديث التلقائي": "25.0000"}
    assert window.catalog_banner.isHidden() is True

    # No-op/up-to-date results never show the banner.
    up_to_date = service.check_for_updates(actor, force=True)
    assert up_to_date.status == CATALOG_UPDATE_UP_TO_DATE
    window.handle_catalog_update_result(up_to_date)
    assert window.catalog_banner.isHidden() is True
    window.close()


def test_main_window_hides_update_banner_for_non_managers(
    qtbot: object, container: AppContainer, admin: object
) -> None:
    admin_actor = cast(Actor, admin)
    result = CatalogUpdateCheckResult(
        status=CATALOG_UPDATE_AVAILABLE,
        last_sequence=0,
        latest_sequence=1,
        pending=(
            CatalogPendingUpdate(
                package_id="pkg-001",
                sequence=1,
                key_id=CATALOG_KEY_ID,
                preview=cast(object, None),  # type: ignore[arg-type]
            ),
        ),
        message="يتوفر تحديث",
    )
    shop_cashier = cashier(container, admin_actor)
    container.actor = shop_cashier
    window = MainWindow(container)
    qtbot.addWidget(window)  # type: ignore[attr-defined]
    assert window.start_catalog_update_check() is False
    window.handle_catalog_update_result(result)
    assert window.catalog_banner.isHidden() is True
    window.close()


def test_settings_page_persists_catalog_update_controls(
    qtbot: object, container: AppContainer, admin: object
) -> None:
    del admin
    page = SettingsPage(container)
    qtbot.addWidget(page)  # type: ignore[attr-defined]
    assert page.catalog_online_url.text() == DEFAULT_CATALOG_URL
    assert page.catalog_auto_check.isChecked() is True
    assert page.catalog_auto_apply.isChecked() is False

    page.catalog_online_url.setText("https://catalog.example.test/")
    page.catalog_auto_apply.setChecked(True)
    page.save_button.click()

    assert container.settings.get_str("catalog.online_url") == BASE
    assert container.settings.get_bool("catalog.auto_check_enabled") is True
    assert container.settings.get_bool("catalog.auto_apply_enabled") is True

    reloaded = SettingsPage(container)
    qtbot.addWidget(reloaded)  # type: ignore[attr-defined]
    assert reloaded.catalog_online_url.text() == BASE
    assert reloaded.catalog_auto_check.isChecked() is True
    assert reloaded.catalog_auto_apply.isChecked() is True
    warning_text = " ".join(
        label.text()
        for label in reloaded.findChildren(QLabel)
        if label.objectName() == "WarningText"
    )
    assert "التطبيق التلقائي" in warning_text


def test_settings_page_is_read_only_for_pharmacist(
    qtbot: object, container: AppContainer, admin: object
) -> None:
    admin_actor = cast(Actor, admin)
    pharmacist = user_with_role(
        container,
        admin_actor,
        username="pharmacist-auto",
        role_code="PHARMACIST",
        full_name="صيدلي",
    )
    container.actor = pharmacist
    page = SettingsPage(container)
    qtbot.addWidget(page)  # type: ignore[attr-defined]
    assert page.catalog_online_url.isEnabled() is False
    assert page.catalog_auto_check.isEnabled() is False
    assert page.catalog_auto_apply.isEnabled() is False


# ------------------------------------------------------------ workflow contract
def test_catalog_auto_update_workflow_and_owner_doc_contract() -> None:
    workflow = (ROOT / ".github" / "workflows" / "catalog-auto-update.yml").read_text(
        encoding="utf-8"
    )
    assert "schedule:" in workflow
    assert "cron:" in workflow
    assert "workflow_dispatch:" in workflow
    assert "owner-tools/sources.json" in workflow
    assert "owner-tools/fetch_and_merge.py" in workflow
    assert "grep -q \"No changes detected\"" in workflow
    assert "Quality Gate" in workflow
    assert "https://raw.githubusercontent.com/mahmoudfalous/eg-drugs" not in workflow
    assert "owner-tools/convert_eg_drugs.py" not in workflow
    assert "owner-tools/catalog_builder/cli.py build" in workflow
    assert workflow.count("PYTHONPATH: ${{ github.workspace }}/src") == 2
    assert "--kind delta" in workflow
    assert "--base" in workflow
    assert "dist/catalog/manifest.json" in workflow
    assert workflow.count("secrets.CATALOG_ED25519_PRIVATE_KEY") == 1
    assert "GITHUB_TOKEN: ${{ github.token }}" in workflow
    assert "actions/configure-pages@" in workflow
    assert "actions/upload-pages-artifact@" in workflow
    assert "actions/deploy-pages@" in workflow
    assert "contents: write" in workflow
    assert "pages: write" in workflow
    assert "id-token: write" in workflow
    assert "owner-tools/private-keys" not in workflow
    assert "v1/catalog/manifest" in workflow

    gitignore = (ROOT / ".gitignore").read_text(encoding="utf-8")
    assert "owner-tools/private-keys/" in gitignore
    assert "owner-tools/eg_drugs.csv" in gitignore
    assert "owner-tools/catalog_eg_v1.csv" in gitignore
    assert "!dist/catalog/" in gitignore
    assert "\nowner-tools/\n" not in gitignore
    assert "\ndist/\n" not in gitignore

    doc = (ROOT / "docs" / "CATALOG_AUTO_UPDATE_OWNER.md").read_text(encoding="utf-8")
    assert "CATALOG_ED25519_PRIVATE_KEY" in doc
    assert "GitHub Actions" in doc
    assert "catalog.online_url" in doc
    assert "التطبيق التلقائي" in doc
    assert "owner-tools/sources.json" in doc
    assert "owner-tools/fetch_and_merge.py" in doc
    assert "Quality Gate" in doc
    assert "karem505/egyptian-drug-database" in doc
