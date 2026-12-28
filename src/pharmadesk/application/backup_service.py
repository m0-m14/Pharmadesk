"""Verified, WAL-safe SQLite backups and guarded restores.

A backup is a ZIP archive that contains an exact snapshot taken through the
SQLite online backup API plus a JSON manifest.  A file is reported as successful
only after the archive has been re-opened, its checksum recomputed, and its
database passed ``PRAGMA integrity_check``.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import uuid
import zipfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import cast

from sqlalchemy import select

from pharmadesk.application.audit import write_audit
from pharmadesk.application.errors import AppError, ValidationError
from pharmadesk.application.permissions import (
    ADMIN_BACKUP,
    ADMIN_RESTORE,
    Actor,
    require,
    require_any,
)
from pharmadesk.bootstrap.paths import WorkspacePaths, is_within
from pharmadesk.domain.clock import Clock, SystemClock, local_now
from pharmadesk.infrastructure.persistence.models import (
    BackupLog,
    Role,
    RolePermission,
    Setting,
    User,
)
from pharmadesk.infrastructure.persistence.session import (
    APP_VERSION,
    CURRENT_SCHEMA_VERSION,
    Database,
    utc_now_iso,
)

MANIFEST_FORMAT = 1
MANIFEST_NAME = "manifest.json"
DATABASE_NAME = "database.sqlite"
BACKUP_SUFFIX = ".pdbk.zip"
RESTORE_PHRASE = "استعادة"


class BackupError(AppError):
    code = "backup"


@dataclass(frozen=True, slots=True)
class BackupInfo:
    path: str
    file_name: str
    created_at: str
    schema_version: int
    app_version: str
    size_bytes: int
    sha256: str
    kind: str = "manual"
    note: str = ""
    verified: bool = True


@dataclass(frozen=True, slots=True)
class RetentionReport:
    kept: int
    deleted: tuple[str, ...]
    skipped_pre_restore: int
    blocked_reason: str = ""


@dataclass(frozen=True, slots=True)
class BackupHealth:
    backup_count: int
    latest_local_at: str
    external_dir: str
    latest_external_at: str
    local_overdue: bool
    external_overdue: bool
    message_ar: str


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _int_value(value: object, default: int = 0) -> int:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return default


@dataclass(frozen=True, slots=True)
class BackupFile:
    """A verified backup archive produced outside an authenticated session."""

    path: Path
    sha256: str
    size_bytes: int
    created_at: str
    schema_version: int


def inspect_sqlite_database(path: Path) -> tuple[bool, str, int]:
    """Return ``(ok, detail, schema_version)`` for one SQLite file."""
    connection = sqlite3.connect(str(path))
    try:
        row = connection.execute("PRAGMA integrity_check").fetchone()
        result = str(row[0]) if row else "unknown"
        if result != "ok":
            return False, result, 0
        try:
            version_row = connection.execute(
                "SELECT value FROM app_meta WHERE key = 'schema_version'"
            ).fetchone()
        except sqlite3.DatabaseError as exc:
            return False, f"جدول إصدار المخطط غير موجود: {exc}", 0
        if version_row is None:
            return False, "إصدار المخطط غير مسجل", 0
        return True, "ok", int(version_row[0])
    finally:
        connection.close()


def verify_backup_archive(path: Path, scratch_root: Path) -> tuple[bool, str, dict[str, object]]:
    """Re-open a backup archive, recompute its hash and check the database."""
    if not path.exists() or not path.is_file():
        return False, "الملف غير موجود", {}
    if not path.name.endswith(BACKUP_SUFFIX):
        return False, "امتداد ملف النسخة غير معروف", {}
    try:
        with zipfile.ZipFile(path) as archive:
            names = set(archive.namelist())
            if MANIFEST_NAME not in names or DATABASE_NAME not in names:
                return False, "النسخة تفتقد البيان أو قاعدة البيانات", {}
            manifest = cast(
                dict[str, object],
                json.loads(archive.read(MANIFEST_NAME).decode("utf-8")),
            )
            if _int_value(manifest.get("format")) != MANIFEST_FORMAT:
                return False, "إصدار صيغة النسخة غير مدعوم", manifest
            schema_version = _int_value(manifest.get("schema_version"))
            if schema_version <= 0:
                return False, "إصدار المخطط غير مذكور في البيان", manifest
            if schema_version > CURRENT_SCHEMA_VERSION:
                return False, "النسخة أحدث من إصدار البرنامج المثبّت", manifest
            extract_dir = scratch_root / f".verify-{uuid.uuid4().hex}"
            extract_dir.mkdir(parents=True, exist_ok=True)
            try:
                extracted = extract_dir / DATABASE_NAME
                with archive.open(DATABASE_NAME) as source, extracted.open("wb") as dest:
                    shutil.copyfileobj(source, dest)
                expected = str(manifest.get("sha256", ""))
                if not expected or _sha256(extracted) != expected:
                    return False, "بصمة قاعدة البيانات لا تطابق البيان", manifest
                ok, detail, version = inspect_sqlite_database(extracted)
                if not ok:
                    return False, detail, manifest
                if version != schema_version:
                    return False, "إصدار المخطط لا يطابق البيان", manifest
            finally:
                shutil.rmtree(extract_dir, ignore_errors=True)
    except (OSError, KeyError, ValueError, zipfile.BadZipFile) as exc:
        return False, f"تعذر قراءة النسخة: {exc}", {}
    return True, "النسخة سليمة وقابلة للاستعادة", manifest


def snapshot_database(db: Database, destination_path: Path) -> None:
    """Copy the live database into ``destination_path`` through the backup API."""
    destination = sqlite3.connect(str(destination_path))
    try:
        if db.is_memory:
            raw = db.engine.raw_connection()
            try:
                source = cast(sqlite3.Connection, raw.connection)
                source.backup(destination)
            finally:
                raw.close()
        else:
            source = sqlite3.connect(f"file:{db.path.as_posix()}?mode=ro", uri=True)
            try:
                source.backup(destination)
            finally:
                source.close()
    finally:
        destination.close()


def create_verified_backup_file(
    db: Database,
    backup_dir: Path,
    *,
    note: str = "",
    kind: str = "manual",
    clock: Clock | None = None,
) -> BackupFile:
    """Create a verified archive and return it, or raise :class:`BackupError`.

    The archive is reported as successful only after it has been re-opened, its
    checksum recomputed and its database passed ``PRAGMA integrity_check``.
    """
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = local_now(clock or db.clock).strftime("%Y%m%d-%H%M%S")
    unique = uuid.uuid4().hex[:6]
    file_name = f"pharmadesk-{stamp}-{unique}{BACKUP_SUFFIX}"
    archive_path = backup_dir / file_name
    snapshot_path = backup_dir / f".{file_name}.snapshot"
    partial_archive = backup_dir / f".{file_name}.partial"
    try:
        snapshot_database(db, snapshot_path)
        ok, detail, schema_version = inspect_sqlite_database(snapshot_path)
        if not ok:
            raise BackupError(f"لقطة قاعدة البيانات غير سليمة: {detail}")
        checksum = _sha256(snapshot_path)
        size_bytes = snapshot_path.stat().st_size
        created_at = utc_now_iso(clock or db.clock)
        manifest = {
            "format": MANIFEST_FORMAT,
            "app_version": APP_VERSION,
            "schema_version": schema_version,
            "created_at": created_at,
            "database": DATABASE_NAME,
            "sha256": checksum,
            "size_bytes": size_bytes,
            "note": note.strip(),
            "kind": kind,
        }
        with zipfile.ZipFile(partial_archive, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.write(snapshot_path, DATABASE_NAME)
            archive.writestr(
                MANIFEST_NAME,
                json.dumps(manifest, ensure_ascii=False, indent=2),
            )
        os.replace(partial_archive, archive_path)
        verified, message, _manifest = verify_backup_archive(archive_path, backup_dir)
        if not verified:
            archive_path.unlink(missing_ok=True)
            raise BackupError(f"فشل التحقق من النسخة الاحتياطية: {message}")
        return BackupFile(
            path=archive_path,
            sha256=checksum,
            size_bytes=size_bytes,
            created_at=created_at,
            schema_version=schema_version,
        )
    finally:
        snapshot_path.unlink(missing_ok=True)
        partial_archive.unlink(missing_ok=True)


class BackupService:
    def __init__(self, db: Database, paths: WorkspacePaths, clock: Clock | None = None) -> None:
        self._db = db
        self._paths = paths
        self._clock = clock or SystemClock()

    # ------------------------------------------------------------------ create
    def create_backup(self, actor: Actor, *, note: str = "", kind: str = "manual") -> BackupInfo:
        require(actor, ADMIN_BACKUP)
        return self._create_backup(actor, note=note, kind=kind)

    def _create_backup(self, actor: Actor, *, note: str = "", kind: str = "manual") -> BackupInfo:
        backup = create_verified_backup_file(
            self._db,
            self._paths.backups,
            note=note,
            kind=kind,
            clock=self._clock,
        )
        with self._db.transaction() as session:
            session.add(
                BackupLog(
                    path=str(backup.path),
                    sha256=backup.sha256,
                    size_bytes=backup.size_bytes,
                    kind=kind,
                    app_version=APP_VERSION,
                    schema_version=backup.schema_version,
                    created_at=backup.created_at,
                    verified_at=utc_now_iso(self._clock),
                )
            )
            write_audit(
                session,
                actor=actor if session.get(User, actor.user_id) is not None else None,
                action="backup.create",
                entity_type="backup",
                entity_uid=backup.path.name,
                after={"sha256": backup.sha256, "schema_version": backup.schema_version},
                reason=note,
            )
        return BackupInfo(
            path=str(backup.path),
            file_name=backup.path.name,
            created_at=backup.created_at,
            schema_version=backup.schema_version,
            app_version=APP_VERSION,
            size_bytes=backup.size_bytes,
            sha256=backup.sha256,
            kind=kind,
            note=note.strip(),
        )

    # ------------------------------------------------------------------- read
    def list_backups(self, actor: Actor) -> list[BackupInfo]:
        require_any(actor, (ADMIN_BACKUP, ADMIN_RESTORE))
        if not self._paths.backups.exists():
            return []
        result: list[BackupInfo] = []
        for path in sorted(self._paths.backups.glob(f"*{BACKUP_SUFFIX}")):
            try:
                with zipfile.ZipFile(path) as archive:
                    manifest = json.loads(archive.read(MANIFEST_NAME).decode("utf-8"))
                result.append(
                    BackupInfo(
                        path=str(path),
                        file_name=path.name,
                        created_at=str(manifest.get("created_at", "")),
                        schema_version=int(manifest.get("schema_version", 0)),
                        app_version=str(manifest.get("app_version", "")),
                        size_bytes=int(manifest.get("size_bytes", path.stat().st_size)),
                        sha256=str(manifest.get("sha256", "")),
                        kind=str(manifest.get("kind", "manual")),
                        note=str(manifest.get("note", "")),
                    )
                )
            except (OSError, KeyError, ValueError, zipfile.BadZipFile):
                result.append(
                    BackupInfo(
                        path=str(path),
                        file_name=path.name,
                        created_at="",
                        schema_version=0,
                        app_version="",
                        size_bytes=path.stat().st_size if path.exists() else 0,
                        sha256="",
                        kind="unknown",
                        note="ملف نسخة احتياطية تالف",
                        verified=False,
                    )
                )
        result.sort(key=lambda info: (info.created_at, info.file_name), reverse=True)
        return result

    def verify_backup(self, path: Path | str, *, actor: Actor) -> tuple[bool, str]:
        require_any(actor, (ADMIN_BACKUP, ADMIN_RESTORE))
        ok, message, _manifest = self._verify_archive(Path(path))
        return ok, message

    # ---------------------------------------------------------------- restore
    def restore_backup(self, actor: Actor, backup_path: Path | str, *, confirmation: str) -> str:
        require(actor, ADMIN_RESTORE)
        if confirmation.strip() != RESTORE_PHRASE:
            raise ValidationError(
                f"اكتب كلمة «{RESTORE_PHRASE}» لتأكيد استبدال قاعدة البيانات الحالية."
            )
        path = Path(backup_path)
        if not path.exists():
            raise ValidationError("ملف النسخة الاحتياطية غير موجود")
        if not is_within(self._paths.backups, path):
            raise ValidationError("يجب أن تكون النسخة داخل مجلد النسخ الاحتياطي للمشروع")
        ok, message, manifest = self._verify_archive(path)
        if not ok:
            raise BackupError(f"لا يمكن استعادة نسخة غير صالحة: {message}")
        if self._db.is_memory:
            raise ValidationError("لا يمكن استعادة نسخة فوق قاعدة بيانات مؤقتة")
        target = self._db.path
        pre_restore = self._create_backup(
            actor, note="نسخة تلقائية قبل الاستعادة", kind="pre_restore"
        )

        stamp = uuid.uuid4().hex
        staging = target.with_name(f".restore-{stamp}.tmp")
        original = target.with_name(f".prerestore-{stamp}.sqlite")
        moved_original = False
        try:
            with (
                zipfile.ZipFile(path) as archive,
                archive.open(DATABASE_NAME) as source,
                staging.open("wb") as destination,
            ):
                shutil.copyfileobj(source, destination)
            database_ok, detail, schema_version = inspect_sqlite_database(staging)
            if not database_ok:
                raise BackupError(f"قاعدة البيانات داخل النسخة غير سليمة: {detail}")
            expected = _int_value(manifest.get("schema_version", 0))
            if schema_version != expected:
                raise BackupError("إصدار المخطط داخل النسخة لا يطابق البيان")
            if schema_version > CURRENT_SCHEMA_VERSION:
                raise BackupError("النسخة أحدث من إصدار البرنامج المثبّت")
            self._db.close()
            if target.exists():
                shutil.copy2(target, original)
            for suffix in ("-wal", "-shm"):
                target.with_name(target.name + suffix).unlink(missing_ok=True)
            os.replace(staging, target)
            moved_original = True
            # A restored archive may predate the current schema; upgrade it with
            # the same verified migration path used at startup.
            self._db.migrate_if_needed(self._paths.backups)
            self._db.verify_schema()
            valid, detail = self._db.integrity_check()
            if not valid:
                raise BackupError(f"فحص قاعدة البيانات بعد الاستعادة فشل: {detail}")
        except Exception:
            if moved_original and original.exists():
                os.replace(original, target)
            raise
        finally:
            staging.unlink(missing_ok=True)
            original.unlink(missing_ok=True)

        with self._db.transaction() as session:
            restored_user = session.scalar(select(User).where(User.username == actor.username))
            restored_actor: Actor | None = None
            if restored_user is not None:
                restored_role = session.get(Role, restored_user.role_id)
                restored_permissions = frozenset(
                    session.scalars(
                        select(RolePermission.permission_id).where(
                            RolePermission.role_id == restored_user.role_id
                        )
                    ).all()
                )
                restored_actor = Actor(
                    user_id=restored_user.id,
                    username=restored_user.username,
                    full_name=restored_user.full_name,
                    role_code=restored_role.code if restored_role is not None else "",
                    permissions=restored_permissions,
                    must_change_password=restored_user.must_change_password,
                )
            write_audit(
                session,
                actor=restored_actor,
                action="backup.restore",
                entity_type="backup",
                entity_uid=path.name,
                after={
                    "schema_version": manifest.get("schema_version"),
                    "performed_by": actor.username,
                    "performed_by_user_id": actor.user_id,
                    "performed_by_role": actor.role_code,
                    "pre_restore_backup": pre_restore.file_name,
                    "operator_present_in_restored_db": restored_actor is not None,
                },
                reason=(
                    f"استعادة نسخة احتياطية بواسطة {actor.full_name} "
                    f"({actor.username}) بعد تأكيد المستخدم"
                ),
            )
        return f"تمت استعادة قاعدة البيانات من {path.name}"

    # --------------------------------------------------------------- internal
    def _setting_str(self, key: str, default: str = "") -> str:
        with self._db.read() as session:
            row = session.get(Setting, key)
            if row is None:
                return default
            try:
                value = json.loads(row.value_json)
            except ValueError:
                return default
            return str(value) if value is not None else default

    def _setting_int(self, key: str, default: int) -> int:
        raw = self._setting_str(key, str(default)).strip()
        try:
            return int(raw)
        except ValueError:
            return default

    def _parse_iso(self, raw: str) -> datetime | None:
        if not raw:
            return None
        try:
            return datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return None

    # ------------------------------------------------------ external & policy
    def copy_to_external(
        self,
        actor: Actor,
        backup_path: Path | str,
        *,
        external_dir: Path | str | None = None,
    ) -> Path:
        """Copy a verified backup archive to an external directory and verify SHA-256."""
        require(actor, ADMIN_BACKUP)
        source = Path(backup_path)
        if not source.is_file():
            raise ValidationError("ملف النسخة الاحتياطية غير موجود")
        raw_dir = (
            str(external_dir).strip()
            if external_dir is not None
            else self._setting_str("backup.external_dir").strip()
        )
        if not raw_dir:
            raise ValidationError("حدّد مجلد النسخة الخارجية أولًا من الإعدادات")
        dest_dir = Path(raw_dir)
        if dest_dir.resolve() == self._paths.backups.resolve() or is_within(
            self._paths.backups, dest_dir
        ):
            raise ValidationError("مجلد النسخة الخارجية يجب أن يكون مختلفًا عن مجلد النسخ المحلي")
        try:
            dest_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise BackupError(f"تعذر الوصول إلى مجلد النسخة الخارجية: {exc}") from exc
        target = dest_dir / source.name
        partial = dest_dir / f".{source.name}.{uuid.uuid4().hex[:6]}.partial"
        try:
            shutil.copy2(source, partial)
            source_hash = _sha256(source)
            copied_hash = _sha256(partial)
            if source_hash != copied_hash:
                raise BackupError("بصمة النسخة الخارجية لا تطابق الأصل؛ أُلغيت العملية")
            os.replace(partial, target)
        except OSError as exc:
            raise BackupError(f"تعذر نسخ الملف إلى المسار الخارجي: {exc}") from exc
        finally:
            partial.unlink(missing_ok=True)
        with self._db.transaction() as session:
            write_audit(
                session,
                actor=actor if session.get(User, actor.user_id) is not None else None,
                action="backup.external_copy",
                entity_type="backup",
                entity_uid=source.name,
                after={"destination": str(target), "sha256": source_hash},
                reason="نسخ احتياطي خارجي (OD-26)",
            )
        return target

    def apply_retention(
        self,
        actor: Actor,
        *,
        keep_daily: int | None = None,
        keep_monthly: int | None = None,
        keep_minimum: int = 5,
        dry_run: bool = False,
    ) -> RetentionReport:
        """Apply the approved retention policy (30 daily + 12 monthly) safely.

        Pre-restore safety archives and unverified files are never auto-deleted,
        and at least ``keep_minimum`` newest verified backups always remain.
        """
        require(actor, ADMIN_BACKUP)
        daily = (
            self._setting_int("backup.retention_days", 30)
            if keep_daily is None
            else max(0, keep_daily)
        )
        monthly = (
            self._setting_int("backup.retention_monthly", 12)
            if keep_monthly is None
            else max(0, keep_monthly)
        )
        backups = self.list_backups(actor)
        if daily == 0 and monthly == 0:
            return RetentionReport(
                kept=len(backups),
                deleted=(),
                skipped_pre_restore=sum(1 for b in backups if b.kind == "pre_restore"),
                blocked_reason="الحذف التلقائي معطّل (0 يوم و0 شهر).",
            )
        if not backups:
            return RetentionReport(kept=0, deleted=(), skipped_pre_restore=0)

        newest = backups[0]
        ok, message, _manifest = self._verify_archive(Path(newest.path))
        if not ok:
            return RetentionReport(
                kept=len(backups),
                deleted=(),
                skipped_pre_restore=sum(1 for b in backups if b.kind == "pre_restore"),
                blocked_reason=f"أُوقف التنظيف لأن أحدث نسخة غير سليمة: {message}",
            )

        keep_paths: set[str] = set()
        daily_buckets: set[str] = set()
        monthly_buckets: set[str] = set()
        candidates: list[BackupInfo] = []
        skipped_pre_restore = 0
        now_dt = local_now(self._clock)

        for index, info in enumerate(backups):
            if info.kind == "pre_restore":
                skipped_pre_restore += 1
                keep_paths.add(info.path)
                continue
            if not info.verified:
                keep_paths.add(info.path)
                continue
            if index < max(1, keep_minimum):
                keep_paths.add(info.path)
            dt = self._parse_iso(info.created_at)
            if dt is None:
                keep_paths.add(info.path)
                continue
            local_dt = dt.astimezone(now_dt.tzinfo)
            age_days = (now_dt.date() - local_dt.date()).days
            day_key = local_dt.strftime("%Y-%m-%d")
            month_key = local_dt.strftime("%Y-%m")
            if daily > 0 and age_days <= daily and day_key not in daily_buckets:
                daily_buckets.add(day_key)
                keep_paths.add(info.path)
            month_age = (now_dt.year - local_dt.year) * 12 + (now_dt.month - local_dt.month)
            if monthly > 0 and month_age <= monthly and month_key not in monthly_buckets:
                monthly_buckets.add(month_key)
                keep_paths.add(info.path)
            if info.path not in keep_paths:
                candidates.append(info)

        deleted: list[str] = []
        if not dry_run:
            for item in candidates:
                path = Path(item.path)
                if path.is_file() and is_within(self._paths.backups, path):
                    path.unlink(missing_ok=True)
                    deleted.append(item.file_name)
            if deleted:
                with self._db.transaction() as session:
                    write_audit(
                        session,
                        actor=actor if session.get(User, actor.user_id) is not None else None,
                        action="backup.retention_prune",
                        entity_type="backup",
                        entity_uid=f"pruned-{len(deleted)}",
                        after={
                            "deleted": deleted,
                            "keep_daily": daily,
                            "keep_monthly": monthly,
                        },
                        reason="تطبيق سياسة الاحتفاظ بالنسخ الاحتياطية (OD-26)",
                    )
        else:
            deleted = [item.file_name for item in candidates]

        return RetentionReport(
            kept=len(keep_paths),
            deleted=tuple(deleted),
            skipped_pre_restore=skipped_pre_restore,
        )

    def health_status(self, actor: Actor) -> BackupHealth:
        """Report recency of local and external backups for operator alerts."""
        require_any(actor, (ADMIN_BACKUP, ADMIN_RESTORE))
        backups = self.list_backups(actor)
        now_dt = local_now(self._clock)
        latest_local_at = backups[0].created_at if backups else ""
        local_dt = self._parse_iso(latest_local_at)
        local_overdue = (
            local_dt is None
            or (now_dt - local_dt.astimezone(now_dt.tzinfo)).total_seconds() > 86400
        )

        external_dir = self._setting_str("backup.external_dir").strip()
        latest_external_at = ""
        external_overdue = True
        if external_dir:
            ext_path = Path(external_dir)
            if ext_path.is_dir():
                ext_files = sorted(
                    ext_path.glob(f"*{BACKUP_SUFFIX}"),
                    key=lambda p: p.stat().st_mtime,
                    reverse=True,
                )
                if ext_files:
                    mtime = datetime.fromtimestamp(ext_files[0].stat().st_mtime, tz=now_dt.tzinfo)
                    latest_external_at = mtime.isoformat()
                    external_overdue = (now_dt - mtime).total_seconds() > 86400

        warnings: list[str] = []
        if not backups:
            warnings.append("لا توجد نسخة احتياطية محلية بعد.")
        elif local_overdue:
            warnings.append("مضى أكثر من 24 ساعة على آخر نسخة محلية.")
        if not external_dir:
            warnings.append("لم يُضبط مجلد نسخة خارجية بعد (الإعدادات ← النسخ الخارجي).")
        elif external_overdue:
            warnings.append("النسخة الخارجية غير محدثة (أكثر من 24 ساعة أو المجلد غير متصل).")

        message = (
            " · ".join(warnings) if warnings else "النسخ المحلية والخارجية محدثة (آخر 24 ساعة)."
        )
        return BackupHealth(
            backup_count=len(backups),
            latest_local_at=latest_local_at,
            external_dir=external_dir,
            latest_external_at=latest_external_at,
            local_overdue=local_overdue,
            external_overdue=external_overdue,
            message_ar=message,
        )

    def _verify_archive(self, path: Path) -> tuple[bool, str, dict[str, object]]:
        return verify_backup_archive(path, self._paths.backups)


__all__ = [
    "BACKUP_SUFFIX",
    "DATABASE_NAME",
    "MANIFEST_NAME",
    "RESTORE_PHRASE",
    "BackupError",
    "BackupFile",
    "BackupHealth",
    "BackupInfo",
    "BackupService",
    "RetentionReport",
    "create_verified_backup_file",
    "inspect_sqlite_database",
    "snapshot_database",
    "verify_backup_archive",
]
