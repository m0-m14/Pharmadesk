"""Master drug-catalogue sync: signed package preview and atomic apply (schema v11).

The service verifies signed ``.pdcat`` packages with the runtime catalogue
keyring, resolves every package entry against the local catalogue in memory,
returns a deterministic preview with a ``plan_hash`` and applies the exact
previewed plan inside one :meth:`Database.write_transaction`.  A stale preview
is refused with :class:`ConflictError`; blocking conflicts are surfaced in the
preview and refuse apply without touching local data.
"""

from __future__ import annotations

import hashlib
from contextlib import suppress
from dataclasses import asdict, dataclass, field
from decimal import Decimal
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from pharmadesk.application.audit import write_audit
from pharmadesk.application.catalog_keys import CatalogKeyring
from pharmadesk.application.catalog_online import (
    CatalogOnlineError,
    HttpCatalogClient,
    Transport,
)
from pharmadesk.application.catalog_package import (
    read_package_file,
    verify_package_bytes,
    write_package_file,
)
from pharmadesk.application.dto import (
    CatalogAppliedPackageRow,
    CatalogPendingUpdate,
    CatalogSyncApplyResult,
    CatalogSyncConflict,
    CatalogSyncDrugPlan,
    CatalogSyncManufacturerPlan,
    CatalogSyncPreview,
    CatalogSyncStatus,
    CatalogSyncSummary,
    CatalogSyncUnitPlan,
    CatalogUpdateCheckResult,
)
from pharmadesk.application.errors import AppError, ConflictError, ValidationError
from pharmadesk.application.ids import new_uid
from pharmadesk.application.permissions import (
    CATALOGUE_PRICE_CHANGE,
    CATALOGUE_SYNC_APPLY,
    CATALOGUE_SYNC_VIEW,
    Actor,
    require,
)
from pharmadesk.application.unit_pricing import plan_derived_repricing
from pharmadesk.domain.barcode import parse_barcode
from pharmadesk.domain.catalog_package import (
    PACKAGE_EXTENSION,
    CatalogDrug,
    CatalogManufacturer,
    CatalogPackage,
    SignedCatalogPackage,
    canonical_json_text,
)
from pharmadesk.domain.clock import Clock, SystemClock
from pharmadesk.domain.drug import Strength, normalize_ingredient
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.domain.text import compact_text
from pharmadesk.infrastructure.persistence.models import (
    Barcode,
    CatalogAppliedPackage,
    CatalogState,
    Manufacturer,
    Product,
    ProductIngredient,
    ProductPriceHistory,
    ProductUnit,
    PurchaseItem,
    SaleItem,
    User,
)
from pharmadesk.infrastructure.persistence.session import (
    DEFAULT_CATALOG_URL,
    Database,
    get_setting,
    utc_now_iso,
)

_SCALE = 1000
_PLAN_FORMAT = "pharmadesk.catalog.plan/1"

# Background/online update check outcomes.
CATALOG_UPDATE_DISABLED = "disabled"
CATALOG_UPDATE_UP_TO_DATE = "up_to_date"
CATALOG_UPDATE_AVAILABLE = "update_available"
CATALOG_UPDATE_APPLIED = "applied"
CATALOG_UPDATE_ERROR = "error"


def _scaled(value: Decimal) -> int:
    scaled = value.scaleb(3)
    if scaled != scaled.to_integral_value():
        raise ValidationError("تركيز المادة الفعالة يتجاوز ثلاث خانات عشرية")
    return int(scaled)


def _strength_storage(strength: Strength) -> tuple[int, str, int | None, str | None]:
    return (
        _scaled(strength.value),
        strength.unit,
        None if strength.per_quantity is None else _scaled(strength.per_quantity),
        strength.per_unit,
    )


def _row_strength_text(row: ProductIngredient) -> str:
    try:
        strength = Strength(
            value=Decimal(row.strength_value).scaleb(-3),
            unit=row.strength_unit,
            per_quantity=(
                None if row.per_quantity is None else Decimal(row.per_quantity).scaleb(-3)
            ),
            per_unit=row.per_unit,
        )
        return strength.text()
    except Exception:
        return f"{row.strength_value} {row.strength_unit}"


def _money_value_json(value: Money | None) -> str | None:
    return None if value is None else str(value)


def _qty_value_json(value: Quantity | None) -> str | None:
    return None if value is None else str(value)


@dataclass(slots=True)
class _ManufacturerOp:
    entry: CatalogManufacturer
    action: str  # create / update / unchanged / conflict
    manufacturer_id: int | None = None
    old_snapshot: dict[str, object] | None = None


@dataclass(slots=True)
class _UnitOp:
    name_ar: str
    factor_to_base: Quantity
    retail_price: Money
    is_default_sale: bool
    is_default_purchase: bool
    action: str  # create / update / unchanged / conflict
    unit_id: int | None = None
    old_price: Money | None = None
    old_factor: Quantity | None = None
    price_changed: bool = False
    barcodes: tuple[str, ...] = ()
    barcodes_added: tuple[str, ...] = ()
    barcodes_removed: tuple[str, ...] = ()


@dataclass(slots=True)
class _UnitRemovalOp:
    unit_id: int
    name_ar: str


@dataclass(slots=True)
class _IngredientCreateOp:
    name: str
    normalized_name: str
    strength_value: int
    strength_unit: str
    per_quantity: int | None
    per_unit: str | None
    sort_order: int
    strength_text: str


@dataclass(slots=True)
class _IngredientUpdateOp:
    row_id: int
    name: str
    normalized_name: str
    strength_value: int
    strength_unit: str
    per_quantity: int | None
    per_unit: str | None
    sort_order: int


@dataclass(slots=True)
class _IngredientRemoveOp:
    row_id: int
    name: str
    strength_text: str


@dataclass(slots=True)
class _BarcodeCreateOp:
    code: str
    unit_name: str
    is_primary: bool = False


@dataclass(slots=True)
class _BarcodeMoveOp:
    barcode_id: int
    code: str
    unit_name: str
    old_unit_id: int


@dataclass(slots=True)
class _BarcodeRemoveOp:
    barcode_id: int
    code: str
    unit_id: int


@dataclass(slots=True)
class _BarcodePrimaryOp:
    barcode_id: int
    code: str


@dataclass(slots=True)
class _DrugOp:
    drug: CatalogDrug
    action: str = "skip"  # create / update / unchanged / skip / conflict
    product_id: int | None = None
    skipped: bool = False
    conflict: bool = False
    manufacturer_id: int | None = None
    old_snapshot: dict[str, object] | None = None
    old_trade_status: str = ""
    old_name_ar: str = ""
    units: list[_UnitOp] = field(default_factory=list)
    unit_removals: list[_UnitRemovalOp] = field(default_factory=list)
    ingredient_creates: list[_IngredientCreateOp] = field(default_factory=list)
    ingredient_updates: list[_IngredientUpdateOp] = field(default_factory=list)
    ingredient_removes: list[_IngredientRemoveOp] = field(default_factory=list)
    barcode_creates: list[_BarcodeCreateOp] = field(default_factory=list)
    barcode_moves: list[_BarcodeMoveOp] = field(default_factory=list)
    barcode_removes: list[_BarcodeRemoveOp] = field(default_factory=list)
    barcode_primaries: list[_BarcodePrimaryOp] = field(default_factory=list)
    conflicts: list[CatalogSyncConflict] = field(default_factory=list)


@dataclass(slots=True)
class _Plan:
    signed: SignedCatalogPackage
    expected_last_sequence: int
    manufacturers: list[_ManufacturerOp]
    drugs: list[_DrugOp]
    conflicts: list[CatalogSyncConflict]
    observed_barcodes: list[dict[str, object]]
    summary: CatalogSyncSummary = field(default_factory=CatalogSyncSummary)
    requires_price_change: bool = False
    plan_hash: str = ""


class CatalogSyncService:
    def __init__(
        self,
        db: Database,
        clock: Clock | None = None,
        keyring: CatalogKeyring | None = None,
        online: HttpCatalogClient | None = None,
        *,
        staging_dir: Path | str | None = None,
        transport: Transport | None = None,
    ) -> None:
        self._db = db
        self._clock = clock or SystemClock()
        self._keyring = keyring if keyring is not None else CatalogKeyring.empty()
        self._online = online
        self._staging_dir = Path(staging_dir) if staging_dir is not None else None
        self._transport = transport

    @property
    def keyring(self) -> CatalogKeyring:
        return self._keyring

    @property
    def online(self) -> HttpCatalogClient | None:
        return self._online

    def _setting(self, key: str, default: object = None) -> object:
        with self._db.read() as session:
            return get_setting(session, key, default)

    def _client_for_url(self, url: str) -> HttpCatalogClient:
        if self._online is not None and self._online.transport is not None:
            return HttpCatalogClient(
                base_url=url,
                timeout=self._online.timeout,
                transport=self._online.transport,
            )
        return HttpCatalogClient(base_url=url, transport=self._transport)

    @staticmethod
    def _is_default_url(url: str) -> bool:
        return not url.strip() or url.strip().rstrip("/") == DEFAULT_CATALOG_URL.rstrip("/")

    def _resolve_online_client(self) -> HttpCatalogClient | None:
        """Return the effective online client.

        A custom stored URL always wins.  When the stored URL is blank or equals
        the built-in official URL, the configured env client is used if it is
        enabled; otherwise the built-in official catalogue source is used.
        """
        raw_url = self._setting("catalog.online_url", "")
        setting_url = raw_url.strip() if isinstance(raw_url, str) else ""
        if not self._is_default_url(setting_url):
            return self._client_for_url(setting_url)
        if self._online is not None and self._online.enabled:
            return self._online
        return self._client_for_url(DEFAULT_CATALOG_URL)

    def auto_check_configured(self) -> bool:
        """Cheap preflight before spawning the background update check.

        The official catalogue URL is always available, so only an explicit
        ``catalog.auto_check_enabled = false`` disables background checks.
        """
        with self._db.read() as session:
            return bool(get_setting(session, "catalog.auto_check_enabled", True))

    # ------------------------------------------------------------------ reads
    def status(self, actor: Actor) -> CatalogSyncStatus:
        require(actor, CATALOGUE_SYNC_VIEW)
        try:
            online_client = self._resolve_online_client()
        except CatalogOnlineError:
            online_client = None
        with self._db.read() as session:
            state = session.get(CatalogState, 1)
            last_sequence = state.last_sequence if state is not None else 0
            applied_count = len(session.scalars(select(CatalogAppliedPackage.id)).all())
            return CatalogSyncStatus(
                last_sequence=last_sequence,
                last_package_id=state.last_package_id if state is not None else "",
                last_key_id=state.last_key_id if state is not None else "",
                last_plan_hash=state.last_plan_hash if state is not None else "",
                updated_at=state.updated_at if state is not None else "",
                next_sequence=last_sequence + 1,
                applied_package_count=applied_count,
                keyring_key_ids=tuple(sorted(self._keyring.key_ids)),
                online_enabled=online_client is not None,
                online_base_url=online_client.base_url if online_client is not None else "",
            )

    def list_applied(self, actor: Actor, *, limit: int = 200) -> list[CatalogAppliedPackageRow]:
        require(actor, CATALOGUE_SYNC_VIEW)
        limit = max(1, min(limit, 500))
        with self._db.read() as session:
            users = {user.id: user.full_name for user in session.scalars(select(User)).all()}
            rows = session.scalars(
                select(CatalogAppliedPackage)
                .order_by(CatalogAppliedPackage.sequence.desc())
                .limit(limit)
            ).all()
            return [
                CatalogAppliedPackageRow(
                    id=row.id,
                    package_id=row.package_id,
                    sequence=row.sequence,
                    key_id=row.key_id,
                    plan_hash=row.plan_hash,
                    applied_at=row.applied_at,
                    applied_by_name=users.get(row.applied_by or -1, ""),
                    manufacturer_count=row.manufacturer_count,
                    drug_count=row.drug_count,
                    created_product_count=row.created_product_count,
                    updated_product_count=row.updated_product_count,
                    skipped_count=row.skipped_count,
                    summary_json=row.summary_json,
                )
                for row in rows
            ]

    def preview_package(self, actor: Actor, data: bytes | str) -> CatalogSyncPreview:
        require(actor, CATALOGUE_SYNC_VIEW)
        signed = verify_package_bytes(data, self._keyring)
        with self._db.read() as session:
            plan = self._resolve_plan(session, signed)
            return self._preview_from_plan(plan)

    def preview_file(self, actor: Actor, path: Path | str) -> CatalogSyncPreview:
        require(actor, CATALOGUE_SYNC_VIEW)
        signed = read_package_file(path, self._keyring)
        with self._db.read() as session:
            plan = self._resolve_plan(session, signed)
            return self._preview_from_plan(plan)

    # ----------------------------------------------------------------- writes
    def apply_package(
        self,
        actor: Actor,
        data: bytes | str,
        *,
        plan_hash: str,
        expected_sequence: int | None = None,
    ) -> CatalogSyncApplyResult:
        require(actor, CATALOGUE_SYNC_APPLY)
        wanted_hash = plan_hash.strip().lower()
        if len(wanted_hash) != 64 or any(ch not in "0123456789abcdef" for ch in wanted_hash):
            raise ValidationError("بصمة خطة المزامنة (plan_hash) غير صالحة")
        raw = data.encode("utf-8") if isinstance(data, str) else bytes(data)
        with self._db.write_transaction() as session:
            signed = verify_package_bytes(raw, self._keyring)
            plan = self._resolve_plan(session, signed)
            if expected_sequence is not None and expected_sequence != plan.expected_last_sequence:
                raise ConflictError(
                    "تغير تسلسل مزامنة دليل الأدوية منذ فتح المعاينة. أعد معاينة الحزمة."
                )
            if plan.plan_hash != wanted_hash:
                raise ConflictError(
                    "تغيرت حالة البيانات أو الخطة منذ المعاينة الأخيرة. أعد معاينة الحزمة ثم طبقها."
                )
            if plan.conflicts:
                raise ValidationError(self._conflict_message(plan.conflicts))
            if plan.requires_price_change and not actor.can(CATALOGUE_PRICE_CHANGE):
                raise ValidationError(
                    "تطبيق هذه الحزمة يتضمن تغيير أسعار بيع ويتطلب صلاحية تغيير أسعار البيع"
                )
            return self._apply_plan(session, actor, plan)

    def apply_file(
        self,
        actor: Actor,
        path: Path | str,
        *,
        plan_hash: str,
        expected_sequence: int | None = None,
    ) -> CatalogSyncApplyResult:
        require(actor, CATALOGUE_SYNC_APPLY)
        file_path = Path(path)
        if file_path.suffix.lower() != PACKAGE_EXTENSION:
            raise ValidationError(f"امتداد ملف الحزمة يجب أن يكون {PACKAGE_EXTENSION}")
        try:
            raw = file_path.read_bytes()
        except OSError as exc:
            raise ValidationError(f"تعذر قراءة ملف الحزمة: {exc}") from exc
        return self.apply_package(
            actor,
            raw,
            plan_hash=plan_hash,
            expected_sequence=expected_sequence,
        )

    def save_package_file(self, path: Path | str, data: bytes) -> None:
        """Write a package file (utility for offline tooling and tests)."""
        write_package_file(path, data)

    # ------------------------------------------------------- online update check
    def _staging_root(self) -> Path:
        if self._staging_dir is not None:
            return self._staging_dir
        return self._db.path.parent / "catalog_updates"

    def _clear_staging(self) -> None:
        root = self._staging_root()
        with suppress(OSError):
            if root.is_dir():
                for item in root.glob("catalog-update-*.pdcat*"):
                    with suppress(OSError):
                        item.unlink()

    def _stage_package(self, sequence: int, data: bytes) -> str:
        self._clear_staging()
        root = self._staging_root()
        root.mkdir(parents=True, exist_ok=True)
        path = root / f"catalog-update-{sequence:04d}.pdcat"
        temporary = path.with_name(path.name + ".tmp")
        temporary.write_bytes(data)
        temporary.replace(path)
        return str(path)

    def check_for_updates(
        self,
        actor: Actor,
        *,
        force: bool = False,
        auto_apply: bool | None = None,
    ) -> CatalogUpdateCheckResult:
        """Silently check the configured online source for signed new packages.

        Packages are always downloaded, checksum-checked, signature-verified and
        previewed locally.  Applying is **opt-in**: the owner must enable
        ``catalog.auto_apply_enabled`` and the actor must hold the apply
        permission (plus price-change permission when prices change).  Otherwise
        the verified package is staged and returned as ``pending`` so the manager
        can open the preview and apply it explicitly.  This method never raises
        network/validation errors; it returns a ``status="error"`` result.
        """
        require(actor, CATALOGUE_SYNC_VIEW)
        with self._db.read() as session:
            enabled = bool(get_setting(session, "catalog.auto_check_enabled", True))
            auto_apply_setting = bool(get_setting(session, "catalog.auto_apply_enabled", False))
            state = session.get(CatalogState, 1)
            current_last = state.last_sequence if state is not None else 0
        if not force and not enabled:
            return CatalogUpdateCheckResult(
                status=CATALOG_UPDATE_DISABLED,
                last_sequence=current_last,
                latest_sequence=current_last,
                message="الفحص التلقائي لتحديثات دليل الأدوية معطّل.",
            )
        try:
            client = self._resolve_online_client()
        except CatalogOnlineError as exc:
            return CatalogUpdateCheckResult(
                status=CATALOG_UPDATE_ERROR,
                last_sequence=current_last,
                latest_sequence=current_last,
                message=str(exc),
            )
        if client is None or not client.enabled:
            return CatalogUpdateCheckResult(
                status=CATALOG_UPDATE_DISABLED,
                last_sequence=current_last,
                latest_sequence=current_last,
                message="لم يتم ضبط رابط تحديث دليل الأدوية بعد.",
            )
        base_url = client.base_url
        try:
            manifest = client.manifest(since_sequence=current_last)
        except CatalogOnlineError as exc:
            return CatalogUpdateCheckResult(
                status=CATALOG_UPDATE_ERROR,
                last_sequence=current_last,
                latest_sequence=current_last,
                online_base_url=base_url,
                message=str(exc),
            )
        latest = manifest.latest_sequence
        refs = tuple(sorted(manifest.packages, key=lambda item: item.sequence))
        if not refs:
            return CatalogUpdateCheckResult(
                status=CATALOG_UPDATE_UP_TO_DATE,
                last_sequence=current_last,
                latest_sequence=latest,
                online_base_url=base_url,
                message="دليل الأدوية محدّث بالكامل.",
            )
        should_auto_apply = auto_apply_setting if auto_apply is None else bool(auto_apply)
        applied: list[CatalogSyncApplyResult] = []
        for ref in refs:
            if ref.sequence != current_last + 1:
                return CatalogUpdateCheckResult(
                    status=CATALOG_UPDATE_ERROR,
                    last_sequence=current_last,
                    latest_sequence=latest,
                    online_base_url=base_url,
                    applied=tuple(applied),
                    message=(
                        f"تسلسل تحديثات دليل الأدوية غير متصل: وصل {ref.sequence} "
                        f"والمتوقع {current_last + 1}."
                    ),
                )
            try:
                downloaded = client.download_package(ref)
            except CatalogOnlineError as exc:
                return CatalogUpdateCheckResult(
                    status=CATALOG_UPDATE_ERROR,
                    last_sequence=current_last,
                    latest_sequence=latest,
                    online_base_url=base_url,
                    applied=tuple(applied),
                    message=str(exc),
                )
            try:
                preview = self.preview_package(actor, downloaded.data)
            except AppError as exc:
                return CatalogUpdateCheckResult(
                    status=CATALOG_UPDATE_ERROR,
                    last_sequence=current_last,
                    latest_sequence=latest,
                    online_base_url=base_url,
                    applied=tuple(applied),
                    message=str(exc),
                )
            can_auto_apply = (
                should_auto_apply
                and actor.can(CATALOGUE_SYNC_APPLY)
                and not preview.conflicts
                and (not preview.requires_price_change or actor.can(CATALOGUE_PRICE_CHANGE))
            )
            failure = ""
            if can_auto_apply:
                try:
                    result = self.apply_package(
                        actor,
                        downloaded.data,
                        plan_hash=preview.plan_hash,
                        expected_sequence=preview.expected_last_sequence,
                    )
                except AppError as exc:
                    failure = str(exc)
                else:
                    applied.append(result)
                    current_last = ref.sequence
                    continue
            package_path = ""
            try:
                package_path = self._stage_package(ref.sequence, downloaded.data)
            except OSError as exc:
                failure = failure or f"تعذر حفظ الحزمة مؤقتًا للمعاينة: {exc}"
            pending = CatalogPendingUpdate(
                package_id=preview.package_id,
                sequence=preview.sequence,
                key_id=preview.key_id,
                preview=preview,
                package_path=package_path,
            )
            if failure:
                message = f"تعذر التطبيق التلقائي لتحديث دليل الأدوية: {failure}"
            elif preview.conflicts:
                message = (
                    f"يتوفر تحديث لدليل الأدوية ({preview.package_id}) لكن به تعارضات "
                    "تحتاج مراجعة قبل التطبيق."
                )
            elif preview.requires_price_change and not actor.can(CATALOGUE_PRICE_CHANGE):
                message = (
                    f"يتوفر تحديث لدليل الأدوية ({preview.package_id}) يتضمن تغيير أسعار "
                    "يتطلب صلاحية تغيير أسعار البيع."
                )
            else:
                message = (
                    f"يتوفر تحديث لدليل الأدوية ({preview.package_id} — التسلسل "
                    f"{preview.sequence})."
                )
            return CatalogUpdateCheckResult(
                status=CATALOG_UPDATE_AVAILABLE,
                last_sequence=current_last,
                latest_sequence=latest,
                online_base_url=base_url,
                pending=(pending,),
                applied=tuple(applied),
                message=message,
            )
        if applied:
            return CatalogUpdateCheckResult(
                status=CATALOG_UPDATE_APPLIED,
                last_sequence=current_last,
                latest_sequence=latest,
                online_base_url=base_url,
                applied=tuple(applied),
                message=f"تم تطبيق {len(applied)} تحديثًا لدليل الأدوية تلقائيًا.",
            )
        return CatalogUpdateCheckResult(
            status=CATALOG_UPDATE_UP_TO_DATE,
            last_sequence=current_last,
            latest_sequence=latest,
            online_base_url=base_url,
            message="دليل الأدوية محدّث بالكامل.",
        )

    # ---------------------------------------------------------------- planning
    def _resolve_plan(self, session: Session, signed: SignedCatalogPackage) -> _Plan:
        package = signed.package
        state = session.get(CatalogState, 1)
        if state is None:
            raise ConflictError("حالة مزامنة دليل الأدوية غير مهيأة في قاعدة البيانات")
        last = state.last_sequence
        applied_same_id = session.scalar(
            select(CatalogAppliedPackage.id).where(
                CatalogAppliedPackage.package_id == package.package_id
            )
        )
        if applied_same_id is not None or (
            state.last_package_id and state.last_package_id == package.package_id
        ):
            raise ConflictError(f"الحزمة {package.package_id} مطبقة بالفعل")
        if package.sequence <= last:
            raise ConflictError(
                f"تسلسل الحزمة {package.sequence} أقدم من أو يساوي آخر تسلسل مطبق ({last})"
            )
        if package.sequence != last + 1:
            raise ConflictError(
                f"تسلسل الحزمة غير متوقع: وصل {package.sequence} والمتوقع {last + 1}. "
                "يجب تطبيق الحزم بالترتيب دون فجوات."
            )
        applied_same_sequence = session.scalar(
            select(CatalogAppliedPackage.id).where(
                CatalogAppliedPackage.sequence == package.sequence
            )
        )
        if applied_same_sequence is not None:
            raise ConflictError(f"يوجد تسلسل مطبق بالفعل بالرقم {package.sequence}")
        if state.last_sequence < 0:
            raise ConflictError("حالة تسلسل مزامنة دليل الأدوية تالفة")

        conflicts: list[CatalogSyncConflict] = []
        manufacturer_ops: list[_ManufacturerOp] = []
        manufacturer_ids: dict[str, int | None] = {}
        manufacturer_by_code: dict[str, CatalogManufacturer] = {
            item.code: item for item in package.manufacturers
        }
        for entry in package.manufacturers:
            mfr_op, conflict = self._resolve_manufacturer(session, entry)
            manufacturer_ops.append(mfr_op)
            manufacturer_ids[entry.code] = mfr_op.manufacturer_id
            if conflict is not None:
                conflicts.append(conflict)

        drug_ops: list[_DrugOp] = []
        observed_barcodes: list[dict[str, object]] = []
        seen_observed: set[str] = set()
        for drug in package.drugs:
            drug_op = self._resolve_drug(
                session,
                package,
                drug,
                manufacturer_ids,
                manufacturer_by_code,
            )
            drug_ops.append(drug_op)
            conflicts.extend(drug_op.conflicts)
            if not drug_op.skipped:
                for unit in drug.units:
                    for code in unit.barcodes:
                        if code in seen_observed:
                            continue
                        seen_observed.add(code)
                        existing_b = session.scalar(select(Barcode).where(Barcode.barcode == code))
                        observed_barcodes.append(
                            {
                                "code": code,
                                "existing": None
                                if existing_b is None
                                else {
                                    "id": existing_b.id,
                                    "product_id": existing_b.product_id,
                                    "unit_id": existing_b.unit_id,
                                    "catalog_source": existing_b.catalog_source,
                                    "is_primary": existing_b.is_primary,
                                    "symbology": existing_b.symbology,
                                },
                            }
                        )
        observed_barcodes.sort(key=lambda item: str(item["code"]))
        plan = _Plan(
            signed=signed,
            expected_last_sequence=last,
            manufacturers=manufacturer_ops,
            drugs=drug_ops,
            conflicts=conflicts,
            observed_barcodes=observed_barcodes,
        )
        self._finalize_plan(plan)
        return plan

    def _resolve_manufacturer(
        self, session: Session, entry: CatalogManufacturer
    ) -> tuple[_ManufacturerOp, CatalogSyncConflict | None]:
        existing = session.scalar(
            select(Manufacturer).where(Manufacturer.catalog_key == entry.code)
        )
        if existing is None:
            by_name = session.scalar(select(Manufacturer).where(Manufacturer.name == entry.name))
            if by_name is not None:
                if by_name.catalog_key is not None:
                    message = (
                        f"اسم الشركة «{entry.name}» مرتبط بالفعل بمفتاح كتالوج مختلف "
                        f"({by_name.catalog_key}) ولا يمكن ربطه بالكود {entry.code}"
                    )
                    return (
                        _ManufacturerOp(
                            entry=entry,
                            action="conflict",
                            manufacturer_id=by_name.id,
                            old_snapshot=self._manufacturer_snapshot(by_name),
                        ),
                        CatalogSyncConflict(
                            code="manufacturer_name_conflict",
                            message=message,
                        ),
                    )
                changed = (
                    by_name.name != entry.name
                    or by_name.country != entry.country
                    or by_name.catalog_source != "catalog"
                    or by_name.catalog_key != entry.code
                )
                return (
                    _ManufacturerOp(
                        entry=entry,
                        action="update" if changed else "unchanged",
                        manufacturer_id=by_name.id,
                        old_snapshot=self._manufacturer_snapshot(by_name),
                    ),
                    None,
                )
            return (
                _ManufacturerOp(
                    entry=entry,
                    action="create",
                    manufacturer_id=None,
                    old_snapshot=None,
                ),
                None,
            )
        name_conflict = session.scalar(
            select(Manufacturer).where(
                Manufacturer.name == entry.name,
                Manufacturer.id != existing.id,
            )
        )
        if name_conflict is not None:
            message = (
                f"اسم الشركة «{entry.name}» مستخدم لشركة أخرى ولا يمكن تحديث الشركة "
                f"ذات الكود {entry.code}"
            )
            return (
                _ManufacturerOp(
                    entry=entry,
                    action="conflict",
                    manufacturer_id=existing.id,
                    old_snapshot=self._manufacturer_snapshot(existing),
                ),
                CatalogSyncConflict(
                    code="manufacturer_name_conflict",
                    message=message,
                ),
            )
        changed = (
            existing.name != entry.name
            or existing.country != entry.country
            or existing.catalog_source != "catalog"
            or existing.catalog_key != entry.code
        )
        return (
            _ManufacturerOp(
                entry=entry,
                action="update" if changed else "unchanged",
                manufacturer_id=existing.id,
                old_snapshot=self._manufacturer_snapshot(existing),
            ),
            None,
        )

    def _resolve_drug(
        self,
        session: Session,
        package: CatalogPackage,
        drug: CatalogDrug,
        manufacturer_ids: dict[str, int | None],
        manufacturer_by_code: dict[str, CatalogManufacturer],
    ) -> _DrugOp:
        product = session.scalar(
            select(Product).where(Product.catalog_global_code == drug.global_code)
        )
        op = _DrugOp(
            drug=drug,
            product_id=product.id if product is not None else None,
            old_trade_status=product.trade_status if product is not None else "",
            old_name_ar=product.name_ar if product is not None else "",
            manufacturer_id=manufacturer_ids.get(drug.manufacturer_code),
        )
        if drug.global_code in package.skipped_codes:
            op.action = "skip"
            op.skipped = True
            return op
        if product is not None:
            op.old_snapshot = self._product_snapshot(session, product)
            if compact_text(product.base_unit_name) != compact_text(drug.base_unit_name):
                op.conflict = True
                op.conflicts.append(
                    CatalogSyncConflict(
                        code="base_unit_changed",
                        global_code=drug.global_code,
                        product_id=product.id,
                        product_name=product.name_ar,
                        message=(
                            f"الوحدة الأساسية للصنف «{product.name_ar}» هي "
                            f"«{product.base_unit_name}» بينما تطلب الحزمة "
                            f"«{drug.base_unit_name}»؛ "
                            "تغيير الوحدة الأساسية للأصناف المرتبطة ممنوع نهائيًا."
                        ),
                    )
                )
        else:
            missing_mfr = manufacturer_by_code.get(drug.manufacturer_code)
            if missing_mfr is None:
                op.conflict = True
                op.conflicts.append(
                    CatalogSyncConflict(
                        code="manufacturer_missing",
                        global_code=drug.global_code,
                        message=f"الشركة المصنعة للدواء {drug.global_code} غير موجودة في الحزمة",
                    )
                )
        self._resolve_units_and_barcodes(session, product, op)
        self._resolve_ingredients(session, product, op)
        if op.conflict:
            op.action = "conflict"
        elif product is None:
            op.action = "create"
        else:
            changed = self._managed_product_changed(product, op)
            op.action = "update" if changed else "unchanged"
        return op

    def _resolve_units_and_barcodes(
        self,
        session: Session,
        product: Product | None,
        op: _DrugOp,
    ) -> None:
        drug = op.drug
        desired_names = {unit.name_ar for unit in drug.units}
        desired_barcode_codes = {code for unit in drug.units for code in unit.barcodes}
        existing_units: list[ProductUnit] = []
        existing_barcodes: list[Barcode] = []
        existing_by_name: dict[str, ProductUnit] = {}
        existing_barcode_by_code: dict[str, Barcode] = {}
        removal_ids: set[int] = set()
        removed_codes_by_unit: dict[int, list[str]] = {}

        if product is not None:
            existing_units = list(
                session.scalars(
                    select(ProductUnit)
                    .where(ProductUnit.product_id == product.id)
                    .order_by(ProductUnit.id)
                ).all()
            )
            existing_barcodes = list(
                session.scalars(
                    select(Barcode).where(Barcode.product_id == product.id).order_by(Barcode.id)
                ).all()
            )
            existing_by_name = {unit.name_ar: unit for unit in existing_units}
            existing_barcode_by_code = {row.barcode: row for row in existing_barcodes}
            for barcode_row in existing_barcodes:
                if (
                    barcode_row.catalog_source == "catalog"
                    and barcode_row.barcode not in desired_barcode_codes
                ):
                    op.barcode_removes.append(
                        _BarcodeRemoveOp(
                            barcode_id=barcode_row.id,
                            code=barcode_row.barcode,
                            unit_id=barcode_row.unit_id,
                        )
                    )
                    removal_ids.add(barcode_row.id)
                    removed_codes_by_unit.setdefault(barcode_row.unit_id, []).append(
                        barcode_row.barcode
                    )

        for package_unit in drug.units:
            existing_unit = existing_by_name.get(package_unit.name_ar)
            unit_barcodes = tuple(package_unit.barcodes)
            if existing_unit is not None and existing_unit.catalog_source == "local":
                op.conflict = True
                op.conflicts.append(
                    CatalogSyncConflict(
                        code="unit_source_collision",
                        global_code=drug.global_code,
                        product_id=product.id if product is not None else None,
                        product_name=product.name_ar if product is not None else "",
                        message=(
                            f"اسم الوحدة «{package_unit.name_ar}» مستخدم لوحدة محلية على الصنف "
                            "ولا يمكن استبداله بوحدة من دليل الأدوية."
                        ),
                    )
                )
                op.units.append(
                    _UnitOp(
                        name_ar=package_unit.name_ar,
                        factor_to_base=package_unit.factor_to_base,
                        retail_price=package_unit.retail_price,
                        is_default_sale=package_unit.is_default_sale,
                        is_default_purchase=package_unit.is_default_purchase,
                        action="conflict",
                        unit_id=existing_unit.id,
                        old_price=existing_unit.retail_price,
                        old_factor=existing_unit.factor_to_base,
                        barcodes=unit_barcodes,
                        barcodes_removed=tuple(removed_codes_by_unit.get(existing_unit.id, [])),
                    )
                )
                continue

            if existing_unit is not None:
                price_changed = existing_unit.retail_price != package_unit.retail_price
                changed = (
                    existing_unit.factor_to_base != package_unit.factor_to_base
                    or price_changed
                    or existing_unit.is_default_sale != package_unit.is_default_sale
                    or existing_unit.is_default_purchase != package_unit.is_default_purchase
                    or existing_unit.catalog_source != "catalog"
                )
                unit_op = _UnitOp(
                    name_ar=package_unit.name_ar,
                    factor_to_base=package_unit.factor_to_base,
                    retail_price=package_unit.retail_price,
                    is_default_sale=package_unit.is_default_sale,
                    is_default_purchase=package_unit.is_default_purchase,
                    action="update" if changed else "unchanged",
                    unit_id=existing_unit.id,
                    old_price=existing_unit.retail_price if price_changed else None,
                    old_factor=(
                        existing_unit.factor_to_base
                        if existing_unit.factor_to_base != package_unit.factor_to_base
                        else None
                    ),
                    price_changed=price_changed,
                    barcodes=unit_barcodes,
                    barcodes_removed=tuple(removed_codes_by_unit.get(existing_unit.id, [])),
                )
            else:
                unit_op = _UnitOp(
                    name_ar=package_unit.name_ar,
                    factor_to_base=package_unit.factor_to_base,
                    retail_price=package_unit.retail_price,
                    is_default_sale=package_unit.is_default_sale,
                    is_default_purchase=package_unit.is_default_purchase,
                    action="create",
                    barcodes=unit_barcodes,
                )

            added: list[str] = []
            for code in package_unit.barcodes:
                if product is None:
                    other = session.scalar(select(Barcode).where(Barcode.barcode == code))
                    if other is not None:
                        self._add_barcode_conflict(session, op, code, other)
                    else:
                        op.barcode_creates.append(
                            _BarcodeCreateOp(code=code, unit_name=package_unit.name_ar)
                        )
                        added.append(code)
                    continue
                existing_b = existing_barcode_by_code.get(code)
                if existing_b is None:
                    other = session.scalar(select(Barcode).where(Barcode.barcode == code))
                    if other is not None:
                        self._add_barcode_conflict(session, op, code, other)
                        continue
                    op.barcode_creates.append(
                        _BarcodeCreateOp(code=code, unit_name=package_unit.name_ar)
                    )
                    added.append(code)
                    continue
                if existing_unit is not None and existing_b.unit_id == existing_unit.id:
                    continue
                if existing_b.catalog_source == "local":
                    op.conflict = True
                    op.conflicts.append(
                        CatalogSyncConflict(
                            code="barcode_local_collision",
                            global_code=drug.global_code,
                            product_id=product.id,
                            product_name=product.name_ar,
                            message=(
                                f"الباركود {code} مسجل كباركود محلي على وحدة أخرى للصنف "
                                f"«{product.name_ar}» ولا يمكن نقله إلى وحدة دليل الأدوية."
                            ),
                        )
                    )
                    continue
                op.barcode_moves.append(
                    _BarcodeMoveOp(
                        barcode_id=existing_b.id,
                        code=code,
                        unit_name=package_unit.name_ar,
                        old_unit_id=existing_b.unit_id,
                    )
                )
                added.append(code)
            unit_op.barcodes_added = tuple(added)
            op.units.append(unit_op)

        if product is not None:
            moved_ids = {move.barcode_id for move in op.barcode_moves}
            for unit in existing_units:
                if unit.catalog_source != "catalog" or unit.name_ar in desired_names:
                    continue
                refs: list[str] = []
                local_or_unresolved_barcode = any(
                    row.unit_id == unit.id and row.id not in removal_ids and row.id not in moved_ids
                    for row in existing_barcodes
                )
                if local_or_unresolved_barcode:
                    refs.append("باركود")
                if (
                    session.scalar(select(SaleItem.id).where(SaleItem.unit_id == unit.id).limit(1))
                    is not None
                ):
                    refs.append("بنود بيع")
                if (
                    session.scalar(
                        select(PurchaseItem.id).where(PurchaseItem.unit_id == unit.id).limit(1)
                    )
                    is not None
                ):
                    refs.append("بنود شراء")
                if (
                    session.scalar(
                        select(ProductPriceHistory.id)
                        .where(ProductPriceHistory.unit_id == unit.id)
                        .limit(1)
                    )
                    is not None
                ):
                    refs.append("سجل الأسعار")
                if refs:
                    op.conflict = True
                    op.conflicts.append(
                        CatalogSyncConflict(
                            code="obsolete_unit_referenced",
                            global_code=drug.global_code,
                            product_id=product.id,
                            product_name=product.name_ar,
                            message=(
                                f"لا يمكن حذف الوحدة القديمة «{unit.name_ar}» من الصنف "
                                f"«{product.name_ar}» لأنها مستخدمة في: {'، '.join(refs)}."
                            ),
                        )
                    )
                else:
                    op.unit_removals.append(_UnitRemovalOp(unit_id=unit.id, name_ar=unit.name_ar))

            surviving = [row for row in existing_barcodes if row.id not in removal_ids]
            if not any(row.is_primary for row in surviving):
                if surviving:
                    op.barcode_primaries.append(
                        _BarcodePrimaryOp(barcode_id=surviving[0].id, code=surviving[0].barcode)
                    )
                elif op.barcode_creates:
                    op.barcode_creates[0].is_primary = True
        elif op.barcode_creates:
            op.barcode_creates[0].is_primary = True

    def _add_barcode_conflict(
        self,
        session: Session,
        op: _DrugOp,
        code: str,
        existing_b: Barcode,
    ) -> None:
        op.conflict = True
        other = session.get(Product, existing_b.product_id)
        other_name = other.name_ar if other is not None else "صنف آخر"
        op.conflicts.append(
            CatalogSyncConflict(
                code="barcode_conflict",
                global_code=op.drug.global_code,
                product_id=existing_b.product_id,
                product_name=other_name,
                message=(
                    f"الباركود {code} مسجل بالفعل على الصنف «{other_name}» "
                    "ولا يمكن استخدامه في دليل الأدوية."
                ),
            )
        )

    def _resolve_ingredients(
        self,
        session: Session,
        product: Product | None,
        op: _DrugOp,
    ) -> None:
        existing_rows: list[ProductIngredient] = []
        if product is not None:
            existing_rows = list(
                session.scalars(
                    select(ProductIngredient)
                    .where(ProductIngredient.product_id == product.id)
                    .order_by(ProductIngredient.sort_order, ProductIngredient.id)
                ).all()
            )
        local_by_key: dict[tuple[str, int, str, int | None, str | None], ProductIngredient] = {}
        catalog_by_key: dict[tuple[str, int, str, int | None, str | None], ProductIngredient] = {}
        for row in existing_rows:
            key = (
                normalize_ingredient(row.name),
                row.strength_value,
                row.strength_unit,
                row.per_quantity,
                row.per_unit,
            )
            if row.catalog_source == "local":
                local_by_key[key] = row
            else:
                catalog_by_key[key] = row
        matched_central_ids: set[int] = set()
        for index, ingredient in enumerate(op.drug.ingredients):
            strength_value, strength_unit, per_quantity, per_unit = _strength_storage(
                ingredient.strength
            )
            normalized = normalize_ingredient(ingredient.name)
            key = (
                normalized,
                strength_value,
                strength_unit,
                per_quantity,
                per_unit,
            )
            central = catalog_by_key.get(key)
            display_name = compact_text(ingredient.name)
            if central is not None:
                matched_central_ids.add(central.id)
                if (
                    central.name != display_name
                    or central.sort_order != index
                    or central.catalog_source != "catalog"
                    or central.normalized_name != normalized
                ):
                    op.ingredient_updates.append(
                        _IngredientUpdateOp(
                            row_id=central.id,
                            name=display_name,
                            normalized_name=normalized,
                            strength_value=strength_value,
                            strength_unit=strength_unit,
                            per_quantity=per_quantity,
                            per_unit=per_unit,
                            sort_order=index,
                        )
                    )
                continue
            if key in local_by_key:
                # An exact local ingredient already satisfies the catalogue row.
                continue
            op.ingredient_creates.append(
                _IngredientCreateOp(
                    name=display_name,
                    normalized_name=normalized,
                    strength_value=strength_value,
                    strength_unit=strength_unit,
                    per_quantity=per_quantity,
                    per_unit=per_unit,
                    sort_order=index,
                    strength_text=ingredient.strength.text(),
                )
            )
        for row in existing_rows:
            if row.catalog_source == "catalog" and row.id not in matched_central_ids:
                op.ingredient_removes.append(
                    _IngredientRemoveOp(
                        row_id=row.id,
                        name=row.name,
                        strength_text=_row_strength_text(row),
                    )
                )

    def _managed_product_changed(self, product: Product, op: _DrugOp) -> bool:
        drug = op.drug
        managed_pairs = (
            (product.name_ar, drug.name_ar),
            (product.name_en, drug.name_en),
            (product.scientific_name, drug.scientific_name),
            (product.form, drug.form),
            (product.strength, drug.strength),
            (product.route, drug.route),
            (product.pack_size, drug.pack_size),
            (product.atc_code, drug.atc_code),
            (product.registration_no, drug.registration_no),
            (product.storage_conditions, drug.storage_conditions),
            (product.is_prescription, drug.is_prescription),
            (product.trade_status, drug.trade_status),
            (product.manufacturer_id, op.manufacturer_id),
            (product.catalog_source, "catalog"),
        )
        for current, wanted in managed_pairs:
            if current != wanted:
                return True
        default_price = next(
            (unit.retail_price for unit in drug.units if unit.is_default_sale),
            drug.units[0].retail_price,
        )
        if product.retail_price != default_price:
            return True
        if any(unit.action != "unchanged" for unit in op.units):
            return True
        if op.unit_removals:
            return True
        if op.ingredient_creates or op.ingredient_updates or op.ingredient_removes:
            return True
        return bool(
            op.barcode_creates or op.barcode_moves or op.barcode_removes or op.barcode_primaries
        )

    def _finalize_plan(self, plan: _Plan) -> None:
        counts: dict[str, int] = {
            "manufacturers_create": 0,
            "manufacturers_update": 0,
            "manufacturers_unchanged": 0,
            "products_create": 0,
            "products_update": 0,
            "products_unchanged": 0,
            "products_skipped": 0,
            "products_conflict": 0,
            "units_create": 0,
            "units_update": 0,
            "units_unchanged": 0,
            "units_removed": 0,
            "ingredients_added": 0,
            "ingredients_removed": 0,
            "barcodes_added": 0,
            "barcodes_removed": 0,
            "price_changes": 0,
            "conflicts": len(plan.conflicts),
        }
        for manufacturer in plan.manufacturers:
            key = f"manufacturers_{manufacturer.action}"
            if key in counts:
                counts[key] += 1
        requires_price = False
        for op in plan.drugs:
            key = "products_skipped" if op.action == "skip" else f"products_{op.action}"
            if key in counts:
                counts[key] += 1
            if op.skipped:
                continue
            for unit in op.units:
                unit_key = f"units_{unit.action}"
                if unit_key in counts:
                    counts[unit_key] += 1
                if unit.price_changed:
                    counts["price_changes"] += 1
                    requires_price = True
            counts["units_removed"] += len(op.unit_removals)
            counts["ingredients_added"] += len(op.ingredient_creates)
            counts["ingredients_removed"] += len(op.ingredient_removes)
            counts["barcodes_added"] += len(op.barcode_creates)
            counts["barcodes_removed"] += len(op.barcode_removes)
        plan.summary = CatalogSyncSummary(**counts)
        plan.requires_price_change = requires_price
        payload = {
            "format": _PLAN_FORMAT,
            "envelope": plan.signed.envelope_json,
            "expected_last_sequence": plan.expected_last_sequence,
            "operations": self._plan_operations_json(plan),
            "observed_barcodes": plan.observed_barcodes,
        }
        plan.plan_hash = hashlib.sha256(canonical_json_text(payload).encode("utf-8")).hexdigest()

    def _plan_operations_json(self, plan: _Plan) -> dict[str, object]:
        manufacturers: list[dict[str, object]] = []
        for mfr_op in plan.manufacturers:
            manufacturers.append(
                {
                    "code": mfr_op.entry.code,
                    "name": mfr_op.entry.name,
                    "country": mfr_op.entry.country,
                    "action": mfr_op.action,
                    "manufacturer_id": mfr_op.manufacturer_id,
                    "old_snapshot": mfr_op.old_snapshot,
                }
            )
        drugs: list[dict[str, object]] = []
        for drug_op in plan.drugs:
            unit_list: list[dict[str, object]] = []
            for unit in drug_op.units:
                unit_list.append(
                    {
                        "name_ar": unit.name_ar,
                        "factor_to_base": _qty_value_json(unit.factor_to_base),
                        "retail_price": _money_value_json(unit.retail_price),
                        "is_default_sale": unit.is_default_sale,
                        "is_default_purchase": unit.is_default_purchase,
                        "action": unit.action,
                        "unit_id": unit.unit_id,
                        "old_price": _money_value_json(unit.old_price),
                        "old_factor": _qty_value_json(unit.old_factor),
                        "price_changed": unit.price_changed,
                        "barcodes": list(unit.barcodes),
                        "barcodes_added": list(unit.barcodes_added),
                        "barcodes_removed": list(unit.barcodes_removed),
                    }
                )
            drugs.append(
                {
                    "global_code": drug_op.drug.global_code,
                    "action": drug_op.action,
                    "skipped": drug_op.skipped,
                    "conflict": drug_op.conflict,
                    "product_id": drug_op.product_id,
                    "manufacturer_id": drug_op.manufacturer_id,
                    "old_snapshot": drug_op.old_snapshot,
                    "units": unit_list,
                    "unit_removals": [asdict(item) for item in drug_op.unit_removals],
                    "ingredient_creates": [asdict(item) for item in drug_op.ingredient_creates],
                    "ingredient_updates": [asdict(item) for item in drug_op.ingredient_updates],
                    "ingredient_removes": [asdict(item) for item in drug_op.ingredient_removes],
                    "barcode_creates": [asdict(item) for item in drug_op.barcode_creates],
                    "barcode_moves": [asdict(item) for item in drug_op.barcode_moves],
                    "barcode_removes": [asdict(item) for item in drug_op.barcode_removes],
                    "barcode_primaries": [asdict(item) for item in drug_op.barcode_primaries],
                    "conflicts": [
                        {
                            "code": item.code,
                            "message": item.message,
                            "global_code": item.global_code,
                            "product_id": item.product_id,
                        }
                        for item in drug_op.conflicts
                    ],
                }
            )
        return {"manufacturers": manufacturers, "drugs": drugs}

    def _preview_from_plan(self, plan: _Plan) -> CatalogSyncPreview:
        manufacturer_plans = tuple(
            CatalogSyncManufacturerPlan(
                code=mfr_op.entry.code,
                name=mfr_op.entry.name,
                country=mfr_op.entry.country,
                action=mfr_op.action,
                manufacturer_id=mfr_op.manufacturer_id,
                old_name=str((mfr_op.old_snapshot or {}).get("name", "")),
                old_country=str((mfr_op.old_snapshot or {}).get("country", "")),
            )
            for mfr_op in plan.manufacturers
        )
        drug_plans: list[CatalogSyncDrugPlan] = []
        for drug_op in plan.drugs:
            unit_plans = tuple(
                CatalogSyncUnitPlan(
                    name_ar=unit.name_ar,
                    factor_to_base=unit.factor_to_base,
                    retail_price=unit.retail_price,
                    is_default_sale=unit.is_default_sale,
                    is_default_purchase=unit.is_default_purchase,
                    action=unit.action,
                    unit_id=unit.unit_id,
                    old_price=unit.old_price,
                    old_factor=unit.old_factor,
                    price_changed=unit.price_changed,
                    barcodes=unit.barcodes,
                    barcodes_added=unit.barcodes_added,
                    barcodes_removed=unit.barcodes_removed,
                )
                for unit in drug_op.units
            )
            drug_plans.append(
                CatalogSyncDrugPlan(
                    global_code=drug_op.drug.global_code,
                    name_ar=drug_op.drug.name_ar,
                    manufacturer_code=drug_op.drug.manufacturer_code,
                    base_unit_name=drug_op.drug.base_unit_name,
                    trade_status=drug_op.drug.trade_status,
                    action=drug_op.action,
                    product_id=drug_op.product_id,
                    old_trade_status=drug_op.old_trade_status,
                    old_name_ar=drug_op.old_name_ar,
                    units=unit_plans,
                    removed_units=tuple(item.name_ar for item in drug_op.unit_removals),
                    ingredients_added=tuple(
                        f"{item.name} {item.strength_text}" for item in drug_op.ingredient_creates
                    ),
                    ingredients_removed=tuple(
                        f"{item.name} {item.strength_text}" for item in drug_op.ingredient_removes
                    ),
                    skipped=drug_op.skipped,
                    conflict=drug_op.conflict,
                )
            )
        package = plan.signed.package
        return CatalogSyncPreview(
            package_id=package.package_id,
            sequence=package.sequence,
            created_at=package.created_at,
            key_id=plan.signed.key_id,
            plan_hash=plan.plan_hash,
            expected_last_sequence=plan.expected_last_sequence,
            last_sequence=plan.expected_last_sequence,
            manufacturers=manufacturer_plans,
            drugs=tuple(drug_plans),
            conflicts=tuple(plan.conflicts),
            skipped_global_codes=package.skipped_global_codes,
            requires_price_change=plan.requires_price_change,
            summary=plan.summary,
        )

    @staticmethod
    def _conflict_message(conflicts: list[CatalogSyncConflict]) -> str:
        lines = [f"- {item.message}" for item in conflicts[:8]]
        if len(conflicts) > 8:
            lines.append(f"... و{len(conflicts) - 8} تعارضًا إضافيًا")
        return "لا يمكن تطبيق الحزمة لوجود تعارضات حاجزة:\n" + "\n".join(lines)

    # --------------------------------------------------------------- snapshots
    @staticmethod
    def _manufacturer_snapshot(row: Manufacturer) -> dict[str, object]:
        return {
            "id": row.id,
            "name": row.name,
            "country": row.country,
            "catalog_key": row.catalog_key,
            "catalog_source": row.catalog_source,
            "catalog_sequence": row.catalog_sequence,
            "is_active": row.is_active,
        }

    def _product_snapshot(self, session: Session, product: Product) -> dict[str, object]:
        units = session.scalars(
            select(ProductUnit).where(ProductUnit.product_id == product.id).order_by(ProductUnit.id)
        ).all()
        barcodes = session.scalars(
            select(Barcode).where(Barcode.product_id == product.id).order_by(Barcode.id)
        ).all()
        ingredients = session.scalars(
            select(ProductIngredient)
            .where(ProductIngredient.product_id == product.id)
            .order_by(ProductIngredient.sort_order, ProductIngredient.id)
        ).all()
        return {
            "product": {
                "id": product.id,
                "name_ar": product.name_ar,
                "name_en": product.name_en,
                "scientific_name": product.scientific_name,
                "form": product.form,
                "strength": product.strength,
                "route": product.route,
                "pack_size": product.pack_size,
                "atc_code": product.atc_code,
                "registration_no": product.registration_no,
                "storage_conditions": product.storage_conditions,
                "is_prescription": product.is_prescription,
                "base_unit_name": product.base_unit_name,
                "manufacturer_id": product.manufacturer_id,
                "trade_status": product.trade_status,
                "retail_price": str(product.retail_price),
                "catalog_global_code": product.catalog_global_code,
                "catalog_source": product.catalog_source,
                "catalog_sequence": product.catalog_sequence,
            },
            "units": [
                {
                    "id": unit.id,
                    "name_ar": unit.name_ar,
                    "factor_to_base": str(unit.factor_to_base),
                    "retail_price": str(unit.retail_price),
                    "is_default_sale": unit.is_default_sale,
                    "is_default_purchase": unit.is_default_purchase,
                    "catalog_source": unit.catalog_source,
                }
                for unit in units
            ],
            "barcodes": [
                {
                    "id": row.id,
                    "barcode": row.barcode,
                    "unit_id": row.unit_id,
                    "symbology": row.symbology,
                    "is_primary": row.is_primary,
                    "catalog_source": row.catalog_source,
                }
                for row in barcodes
            ],
            "ingredients": [
                {
                    "id": row.id,
                    "name": row.name,
                    "normalized_name": row.normalized_name,
                    "strength_value": row.strength_value,
                    "strength_unit": row.strength_unit,
                    "per_quantity": row.per_quantity,
                    "per_unit": row.per_unit,
                    "sort_order": row.sort_order,
                    "catalog_source": row.catalog_source,
                }
                for row in ingredients
            ],
        }

    # ------------------------------------------------------------------ apply
    def _apply_plan(self, session: Session, actor: Actor, plan: _Plan) -> CatalogSyncApplyResult:
        package = plan.signed.package
        sequence = package.sequence
        package_id = package.package_id
        now = utc_now_iso()
        price_reason = f"تحديث أسعار دليل الأدوية — الحزمة {package_id} (تسلسل {sequence})"
        manufacturer_ids: dict[str, int] = {}
        created_manufacturer_count = 0
        updated_manufacturer_count = 0
        for mfr_op in plan.manufacturers:
            if mfr_op.action == "conflict":
                continue
            if mfr_op.manufacturer_id is not None:
                mfr_row = session.get(Manufacturer, mfr_op.manufacturer_id)
                if mfr_row is None:
                    raise ConflictError(
                        "تغيرت بيانات الشركة المصنعة أثناء التطبيق. أعد معاينة الحزمة."
                    )
                mfr_row.name = mfr_op.entry.name
                mfr_row.country = mfr_op.entry.country
                mfr_row.catalog_key = mfr_op.entry.code
                mfr_row.catalog_source = "catalog"
                mfr_row.catalog_sequence = sequence
                manufacturer_ids[mfr_op.entry.code] = mfr_row.id
                if mfr_op.action == "update":
                    updated_manufacturer_count += 1
            else:
                new_mfr = Manufacturer(
                    name=mfr_op.entry.name,
                    country=mfr_op.entry.country,
                    catalog_key=mfr_op.entry.code,
                    catalog_source="catalog",
                    catalog_sequence=sequence,
                    is_active=True,
                )
                session.add(new_mfr)
                session.flush()
                manufacturer_ids[mfr_op.entry.code] = new_mfr.id
                created_manufacturer_count += 1
        session.flush()

        created_product_ids: list[int] = []
        updated_product_ids: list[int] = []
        for drug_op in plan.drugs:
            if drug_op.skipped or drug_op.action == "conflict":
                continue
            drug = drug_op.drug
            manufacturer_id = manufacturer_ids.get(drug.manufacturer_code)
            if manufacturer_id is None:
                raise ConflictError(
                    f"تعذر تحديد الشركة المصنعة للدواء {drug.global_code} أثناء التطبيق"
                )
            default_price = next(
                (unit.retail_price for unit in drug.units if unit.is_default_sale),
                drug.units[0].retail_price,
            )
            product: Product
            if drug_op.product_id is None:
                product = Product(
                    uid=new_uid(),
                    internal_code=None,
                    name_ar=drug.name_ar,
                    name_en=drug.name_en,
                    scientific_name=drug.scientific_name,
                    form=drug.form,
                    strength=drug.strength,
                    route=drug.route,
                    pack_size=drug.pack_size,
                    atc_code=drug.atc_code,
                    registration_no=drug.registration_no,
                    storage_conditions=drug.storage_conditions,
                    manufacturer_id=manufacturer_id,
                    category_id=None,
                    base_unit_name=drug.base_unit_name or "قرص",
                    is_prescription=drug.is_prescription,
                    min_stock_base=Quantity.zero(),
                    is_active=True,
                    cost_wac=Money.zero(),
                    retail_price=default_price,
                    on_hand_base=Quantity.zero(),
                    catalog_global_code=drug.global_code,
                    catalog_source="catalog",
                    catalog_sequence=sequence,
                    trade_status=drug.trade_status,
                    created_at=now,
                    updated_at=now,
                )
                session.add(product)
                session.flush()
                created_product_ids.append(product.id)
            else:
                existing = session.get(Product, drug_op.product_id)
                if existing is None:
                    raise ConflictError(
                        f"اختفى الصنف المرتبط بالدواء {drug.global_code} أثناء التطبيق. "
                        "أعد معاينة الحزمة."
                    )
                product = existing
                product.name_ar = drug.name_ar
                product.name_en = drug.name_en
                product.scientific_name = drug.scientific_name
                product.form = drug.form
                product.strength = drug.strength
                product.route = drug.route
                product.pack_size = drug.pack_size
                product.atc_code = drug.atc_code
                product.registration_no = drug.registration_no
                product.storage_conditions = drug.storage_conditions
                product.manufacturer_id = manufacturer_id
                product.is_prescription = drug.is_prescription
                product.trade_status = drug.trade_status
                product.catalog_source = "catalog"
                product.catalog_sequence = sequence
                product.retail_price = default_price
                product.updated_at = now

            unit_by_name: dict[str, ProductUnit] = {}
            if drug_op.product_id is not None:
                for existing_unit in session.scalars(
                    select(ProductUnit).where(ProductUnit.product_id == product.id)
                ).all():
                    unit_by_name[existing_unit.name_ar] = existing_unit
            repriced_references: list[ProductUnit] = []
            for unit_op in drug_op.units:
                if unit_op.action == "conflict":
                    continue
                if unit_op.action == "create":
                    unit_row = ProductUnit(
                        product_id=product.id,
                        name_ar=unit_op.name_ar,
                        factor_to_base=unit_op.factor_to_base,
                        retail_price=unit_op.retail_price,
                        is_default_sale=unit_op.is_default_sale,
                        is_default_purchase=unit_op.is_default_purchase,
                        catalog_source="catalog",
                    )
                    session.add(unit_row)
                    session.flush()
                    unit_by_name[unit_op.name_ar] = unit_row
                else:
                    found_unit = unit_by_name.get(unit_op.name_ar)
                    if found_unit is None:
                        raise ConflictError(
                            f"اختفى وحدة «{unit_op.name_ar}» للصنف {drug.global_code} "
                            "أثناء التطبيق. أعد معاينة الحزمة."
                        )
                    unit_row = found_unit
                    factor_changed = unit_row.factor_to_base != unit_op.factor_to_base
                    unit_row.factor_to_base = unit_op.factor_to_base
                    unit_row.retail_price = unit_op.retail_price
                    unit_row.is_default_sale = unit_op.is_default_sale
                    unit_row.is_default_purchase = unit_op.is_default_purchase
                    unit_row.catalog_source = "catalog"
                    if unit_op.price_changed:
                        old_price = (
                            unit_op.old_price
                            if unit_op.old_price is not None
                            else unit_op.retail_price
                        )
                        session.add(
                            ProductPriceHistory(
                                product_id=product.id,
                                unit_id=unit_row.id,
                                old_price=old_price,
                                new_price=unit_op.retail_price,
                                changed_by=actor.user_id,
                                changed_at=now,
                                reason=price_reason,
                                source="catalog",
                                catalog_sequence=sequence,
                            )
                        )
                        # Local sub-units (e.g. strips) follow the package price.
                        # A changed factor breaks the known integer ratio, so
                        # only repricing is attempted when the factor is steady.
                        if not factor_changed:
                            repriced_references.append(unit_row)
            if repriced_references:
                product_units = list(
                    session.scalars(
                        select(ProductUnit).where(ProductUnit.product_id == product.id)
                    ).all()
                )
                for reference_unit in repriced_references:
                    for derived in plan_derived_repricing(
                        product_units, reference_unit, reference_unit.retail_price
                    ):
                        candidate = derived.unit
                        candidate.retail_price = derived.new_price
                        session.add(
                            ProductPriceHistory(
                                product_id=product.id,
                                unit_id=candidate.id,
                                old_price=derived.old_price,
                                new_price=derived.new_price,
                                changed_by=actor.user_id,
                                changed_at=now,
                                reason=price_reason,
                                source="catalog",
                                catalog_sequence=sequence,
                            )
                        )
                        write_audit(
                            session,
                            actor=actor,
                            action="product_unit.reprice_derived",
                            entity_type="product_unit",
                            entity_uid=product.uid,
                            before={
                                "name_ar": candidate.name_ar,
                                "retail_price": str(derived.old_price),
                            },
                            after={
                                "name_ar": candidate.name_ar,
                                "retail_price": str(derived.new_price),
                                "reference_unit": reference_unit.name_ar,
                                "sub_unit_count": derived.sub_unit_count,
                            },
                            reason=price_reason,
                        )
            session.flush()

            for removal in drug_op.barcode_removes:
                barcode_row = session.get(Barcode, removal.barcode_id)
                if barcode_row is not None:
                    session.delete(barcode_row)
            session.flush()
            for move in drug_op.barcode_moves:
                move_row = session.get(Barcode, move.barcode_id)
                target = unit_by_name.get(move.unit_name)
                if move_row is None or target is None:
                    raise ConflictError(
                        f"تعذر نقل الباركود {move.code} أثناء التطبيق. أعد معاينة الحزمة."
                    )
                move_row.unit_id = target.id
            for create in drug_op.barcode_creates:
                target = unit_by_name.get(create.unit_name)
                if target is None:
                    raise ConflictError(f"تعذر تحديد وحدة الباركود {create.code} أثناء التطبيق")
                parsed = parse_barcode(create.code)
                session.add(
                    Barcode(
                        barcode=parsed.value,
                        product_id=product.id,
                        unit_id=target.id,
                        symbology=parsed.symbology.value,
                        is_primary=create.is_primary,
                        catalog_source="catalog",
                        created_at=now,
                    )
                )
            for primary in drug_op.barcode_primaries:
                primary_row = session.get(Barcode, primary.barcode_id)
                if primary_row is not None:
                    primary_row.is_primary = True
            session.flush()

            for unit_removal in drug_op.unit_removals:
                removed_unit = session.get(ProductUnit, unit_removal.unit_id)
                if removed_unit is not None:
                    session.delete(removed_unit)
            session.flush()

            for ingredient_removal in drug_op.ingredient_removes:
                removed_ing = session.get(ProductIngredient, ingredient_removal.row_id)
                if removed_ing is not None:
                    session.delete(removed_ing)
            session.flush()
            for update in drug_op.ingredient_updates:
                update_row = session.get(ProductIngredient, update.row_id)
                if update_row is None:
                    raise ConflictError(
                        "تغيرت بيانات المواد الفعالة أثناء التطبيق. أعد معاينة الحزمة."
                    )
                update_row.name = update.name
                update_row.normalized_name = update.normalized_name
                update_row.strength_value = update.strength_value
                update_row.strength_unit = update.strength_unit
                update_row.per_quantity = update.per_quantity
                update_row.per_unit = update.per_unit
                update_row.sort_order = update.sort_order
                update_row.catalog_source = "catalog"
            for ingredient_create in drug_op.ingredient_creates:
                session.add(
                    ProductIngredient(
                        product_id=product.id,
                        name=ingredient_create.name,
                        normalized_name=ingredient_create.normalized_name,
                        strength_value=ingredient_create.strength_value,
                        strength_unit=ingredient_create.strength_unit,
                        per_quantity=ingredient_create.per_quantity,
                        per_unit=ingredient_create.per_unit,
                        sort_order=ingredient_create.sort_order,
                        catalog_source="catalog",
                        created_at=now,
                    )
                )
            session.flush()
            if drug_op.action == "update":
                updated_product_ids.append(product.id)

        state = session.get(CatalogState, 1)
        if state is None:
            raise ConflictError("حالة مزامنة دليل الأدوية غير مهيأة في قاعدة البيانات")
        previous_state = {
            "last_sequence": state.last_sequence,
            "last_package_id": state.last_package_id,
            "last_key_id": state.last_key_id,
            "last_plan_hash": state.last_plan_hash,
        }
        state.last_sequence = sequence
        state.last_package_id = package_id
        state.last_key_id = plan.signed.key_id
        state.last_plan_hash = plan.plan_hash
        state.updated_at = now
        summary_dict = asdict(plan.summary)
        applied = CatalogAppliedPackage(
            package_id=package_id,
            sequence=sequence,
            key_id=plan.signed.key_id,
            plan_hash=plan.plan_hash,
            applied_at=now,
            applied_by=actor.user_id,
            manufacturer_count=(
                plan.summary.manufacturers_create
                + plan.summary.manufacturers_update
                + plan.summary.manufacturers_unchanged
            ),
            drug_count=len(package.drugs),
            created_product_count=plan.summary.products_create,
            updated_product_count=plan.summary.products_update,
            skipped_count=plan.summary.products_skipped,
            summary_json=canonical_json_text(summary_dict),
        )
        session.add(applied)
        write_audit(
            session,
            actor=actor,
            action="catalogue.sync.apply",
            entity_type="catalog_package",
            entity_uid=package_id,
            before=previous_state,
            after={
                "sequence": sequence,
                "package_id": package_id,
                "key_id": plan.signed.key_id,
                "plan_hash": plan.plan_hash,
                "summary": summary_dict,
                "skipped_global_codes": list(package.skipped_global_codes),
            },
            reason=f"تطبيق حزمة دليل الأدوية {package_id} (تسلسل {sequence})",
        )
        return CatalogSyncApplyResult(
            package_id=package_id,
            sequence=sequence,
            key_id=plan.signed.key_id,
            plan_hash=plan.plan_hash,
            applied_at=now,
            created_manufacturer_count=created_manufacturer_count,
            updated_manufacturer_count=updated_manufacturer_count,
            created_product_ids=tuple(created_product_ids),
            updated_product_ids=tuple(updated_product_ids),
            skipped_global_codes=package.skipped_global_codes,
            summary=plan.summary,
        )


__all__ = ["CatalogSyncService"]
