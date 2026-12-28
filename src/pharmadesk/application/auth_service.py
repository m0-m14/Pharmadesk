"""Authentication, password hashing, lockout and user administration."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerifyMismatchError
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from pharmadesk.application.audit import write_audit
from pharmadesk.application.dto import UserRow
from pharmadesk.application.errors import (
    AuthenticationError,
    ConflictError,
    NotFoundError,
    ValidationError,
)
from pharmadesk.application.permissions import (
    ADMIN_USERS,
    PERMISSION_LABELS,
    ROLE_LABELS,
    Actor,
    require,
)
from pharmadesk.domain.clock import Clock, SystemClock
from pharmadesk.domain.identifiers import DocumentUid
from pharmadesk.infrastructure.persistence.models import (
    Permission,
    Role,
    RolePermission,
    User,
)
from pharmadesk.infrastructure.persistence.session import Database, utc_now_iso

_HASHER = PasswordHasher(time_cost=3, memory_cost=65536, parallelism=4)
_MAX_FAILED = 5
_LOCK_MINUTES = 15
_MIN_PASSWORD = 8


class AuthService:
    def __init__(self, db: Database, clock: Clock | None = None) -> None:
        self._db = db
        self._clock = clock or SystemClock()

    def user_count(self) -> int:
        with self._db.read() as session:
            return int(session.scalar(select(func.count()).select_from(User)) or 0)

    def _actor_from_user(self, session: Session, user: User) -> Actor:
        permissions = set(
            session.scalars(
                select(RolePermission.permission_id).where(RolePermission.role_id == user.role_id)
            ).all()
        )
        role = session.get(Role, user.role_id)
        return Actor(
            user_id=user.id,
            username=user.username,
            full_name=user.full_name,
            role_code=role.code if role is not None else "",
            permissions=frozenset(permissions),
            must_change_password=user.must_change_password,
        )

    def create_initial_admin(self, *, full_name: str, username: str, password: str) -> Actor:
        full_name = full_name.strip()
        username = username.strip()
        self._validate_password(password)
        if not full_name:
            raise ValidationError("اسم المستخدم الكامل مطلوب")
        if not username:
            raise ValidationError("اسم الدخول مطلوب")
        with self._db.transaction() as session:
            if int(session.scalar(select(func.count()).select_from(User)) or 0) > 0:
                raise ConflictError("تم إعداد النظام بالفعل. استخدم شاشة تسجيل الدخول.")
            role = session.scalar(select(Role).where(Role.code == "ADMIN"))
            if role is None:
                raise NotFoundError("دور مدير النظام غير موجود")
            user = User(
                uid=str(DocumentUid.new(timestamp_ms=_now_ms(), random_bytes=_random_bytes())),
                username=username,
                full_name=full_name,
                password_hash=_HASHER.hash(password),
                role_id=role.id,
                is_active=True,
                must_change_password=False,
                failed_count=0,
                created_at=utc_now_iso(),
                updated_at=utc_now_iso(),
            )
            session.add(user)
            session.flush()
            write_audit(
                session,
                actor=None,
                action="user.create_initial_admin",
                entity_type="user",
                entity_uid=user.uid,
                after={"username": username},
                reason="تهيئة أول تشغيل",
            )
            actor = self._actor_from_user(session, user)
            return actor

    def authenticate(self, username: str, password: str) -> Actor:
        username = username.strip()
        failure: AuthenticationError | None = None
        result: Actor | None = None
        audit_record: dict[str, object] | None = None
        with self._db.transaction() as session:
            user = session.scalar(select(User).where(User.username == username))
            now = self._clock.now()
            if now.tzinfo is None:
                now = now.replace(tzinfo=UTC)
            if user is None or not user.is_active:
                audit_record = {
                    "action": "auth.login_failed",
                    "entity_uid": username or "unknown",
                    "reason": "مستخدم غير موجود أو غير نشط",
                }
                failure = AuthenticationError("اسم الدخول أو كلمة المرور غير صحيحة")
            elif (
                user.locked_until
                and datetime.fromisoformat(user.locked_until.replace("Z", "+00:00")) > now
            ):
                remaining = (
                    int(
                        (
                            datetime.fromisoformat(user.locked_until.replace("Z", "+00:00")) - now
                        ).total_seconds()
                        // 60
                    )
                    + 1
                )
                audit_record = {
                    "action": "auth.login_blocked",
                    "entity_uid": user.uid,
                    "reason": "محاولة دخول لحساب مقفل",
                }
                failure = AuthenticationError(
                    f"الحساب مقفل مؤقتًا بسبب محاولات دخول خاطئة. حاول بعد {remaining} دقيقة."
                )
            else:
                valid: bool
                try:
                    valid = _HASHER.verify(user.password_hash, password)
                except (VerifyMismatchError, InvalidHashError):
                    valid = False
                if not valid:
                    user.failed_count += 1
                    if user.failed_count >= _MAX_FAILED:
                        user.locked_until = (
                            (now + timedelta(minutes=_LOCK_MINUTES))
                            .isoformat(timespec="milliseconds")
                            .replace("+00:00", "Z")
                        )
                        audit_record = {
                            "action": "auth.account_locked",
                            "entity_uid": user.uid,
                            "reason": f"قفل الحساب بعد {_MAX_FAILED} محاولات خاطئة",
                        }
                    else:
                        audit_record = {
                            "action": "auth.login_failed",
                            "entity_uid": user.uid,
                            "reason": f"كلمة مرور خاطئة ({user.failed_count}/{_MAX_FAILED})",
                        }
                    user.updated_at = utc_now_iso()
                    failure = AuthenticationError(
                        "اسم الدخول أو كلمة المرور غير صحيحة"
                        if user.failed_count < _MAX_FAILED
                        else "تم قفل الحساب 15 دقيقة بعد 5 محاولات خاطئة."
                    )
                else:
                    user.failed_count = 0
                    user.locked_until = None
                    user.last_login_at = utc_now_iso()
                    user.updated_at = utc_now_iso()
                    if _HASHER.check_needs_rehash(user.password_hash):
                        user.password_hash = _HASHER.hash(password)
                    result = self._actor_from_user(session, user)
                    audit_record = {
                        "action": "auth.login_success",
                        "entity_uid": user.uid,
                        "reason": "",
                    }
            if audit_record is not None:
                write_audit(
                    session,
                    actor=result,
                    action=str(audit_record["action"]),
                    entity_type="user",
                    entity_uid=str(audit_record["entity_uid"]),
                    after={"username": username},
                    reason=str(audit_record["reason"]),
                )
        if failure is not None:
            raise failure
        if result is None:
            raise AuthenticationError("تعذر تسجيل الدخول")
        return result

    def list_users(self, actor: Actor) -> list[UserRow]:
        require(actor, ADMIN_USERS)
        with self._db.read() as session:
            rows = session.execute(
                select(User, Role).join(Role, Role.id == User.role_id).order_by(User.username)
            ).all()
            return [
                UserRow(
                    id=user.id,
                    username=user.username,
                    full_name=user.full_name,
                    role_code=role.code,
                    role_name=role.name_ar,
                    is_active=user.is_active,
                    last_login_at=user.last_login_at,
                )
                for user, role in rows
            ]

    def create_user(
        self, actor: Actor, *, username: str, full_name: str, password: str, role_code: str
    ) -> int:
        require(actor, ADMIN_USERS)
        username = username.strip()
        full_name = full_name.strip()
        if not username or not full_name:
            raise ValidationError("اسم الدخول والاسم الكامل مطلوبان")
        self._validate_password(password)
        with self._db.transaction() as session:
            if session.scalar(select(User).where(User.username == username)) is not None:
                raise ConflictError("اسم الدخول مستخدم بالفعل")
            role = session.scalar(select(Role).where(Role.code == role_code))
            if role is None:
                raise NotFoundError("الدور المحدد غير موجود")
            user = User(
                uid=str(DocumentUid.new(timestamp_ms=_now_ms(), random_bytes=_random_bytes())),
                username=username,
                full_name=full_name,
                password_hash=_HASHER.hash(password),
                role_id=role.id,
                is_active=True,
                must_change_password=True,
                failed_count=0,
                created_at=utc_now_iso(),
                updated_at=utc_now_iso(),
            )
            session.add(user)
            session.flush()
            write_audit(
                session,
                actor=actor,
                action="user.create",
                entity_type="user",
                entity_uid=user.uid,
                after={"username": username, "role": role_code},
            )
            return user.id

    def set_active(self, actor: Actor, user_id: int, active: bool, reason: str) -> int:
        require(actor, ADMIN_USERS)
        if not reason.strip():
            raise ValidationError("سبب تغيير حالة المستخدم مطلوب")
        with self._db.transaction() as session:
            user = session.get(User, user_id)
            if user is None:
                raise NotFoundError("المستخدم غير موجود")
            if user.id == actor.user_id and not active:
                raise ValidationError("لا يمكنك تعطيل حسابك الحالي")
            before = {"is_active": user.is_active}
            user.is_active = active
            user.updated_at = utc_now_iso()
            write_audit(
                session,
                actor=actor,
                action="user.set_active",
                entity_type="user",
                entity_uid=user.uid,
                before=before,
                after={"is_active": active},
                reason=reason,
            )
            return user.id

    def reset_password(self, actor: Actor, user_id: int, new_password: str) -> int:
        require(actor, ADMIN_USERS)
        self._validate_password(new_password)
        with self._db.transaction() as session:
            user = session.get(User, user_id)
            if user is None:
                raise NotFoundError("المستخدم غير موجود")
            user.password_hash = _HASHER.hash(new_password)
            user.must_change_password = True
            user.failed_count = 0
            user.locked_until = None
            user.updated_at = utc_now_iso()
            write_audit(
                session,
                actor=actor,
                action="user.reset_password",
                entity_type="user",
                entity_uid=user.uid,
                reason="إعادة تعيين كلمة المرور بواسطة المدير",
            )
            return user.id

    def change_own_password(self, actor: Actor, old_password: str, new_password: str) -> Actor:
        self._validate_password(new_password)
        failure: ValidationError | None = None
        updated: Actor | None = None
        with self._db.transaction() as session:
            user = session.get(User, actor.user_id)
            if user is None:
                raise NotFoundError("المستخدم غير موجود")
            valid: bool
            try:
                valid = _HASHER.verify(user.password_hash, old_password)
            except (VerifyMismatchError, InvalidHashError):
                valid = False
            if not valid:
                failure = ValidationError("كلمة المرور الحالية غير صحيحة")
            else:
                user.password_hash = _HASHER.hash(new_password)
                user.must_change_password = False
                user.updated_at = utc_now_iso()
                write_audit(
                    session,
                    actor=actor,
                    action="user.change_password",
                    entity_type="user",
                    entity_uid=user.uid,
                )
                updated = self._actor_from_user(session, user)
        if failure is not None:
            raise failure
        assert updated is not None
        return updated

    def roles(self) -> list[tuple[str, str]]:
        with self._db.read() as session:
            return [
                (role.code, role.name_ar)
                for role in session.scalars(select(Role).order_by(Role.id)).all()
            ]

    def permission_labels(self) -> dict[str, str]:
        return dict(PERMISSION_LABELS)

    def role_labels(self) -> dict[str, str]:
        return dict(ROLE_LABELS)

    def list_permissions_for_role(self, role_code: str, *, actor: Actor) -> list[str]:
        require(actor, ADMIN_USERS)
        with self._db.read() as session:
            role = session.scalar(select(Role).where(Role.code == role_code))
            if role is None:
                return []
            return list(
                session.scalars(
                    select(RolePermission.permission_id)
                    .join(Permission, Permission.code == RolePermission.permission_id)
                    .where(RolePermission.role_id == role.id)
                    .order_by(Permission.code)
                ).all()
            )

    @staticmethod
    def _validate_password(password: str) -> None:
        if len(password) < _MIN_PASSWORD:
            raise ValidationError(f"كلمة المرور يجب ألا تقل عن {_MIN_PASSWORD} محارف")
        if password.isdigit():
            raise ValidationError("كلمة المرور لا تكون أرقامًا فقط")


def _now_ms() -> int:
    return int(datetime.now(UTC).timestamp() * 1000)


def _random_bytes() -> bytes:
    import secrets

    return secrets.token_bytes(10)
