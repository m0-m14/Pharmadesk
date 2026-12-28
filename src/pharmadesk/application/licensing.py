"""Offline, machine-bound licensing and trial management (OD-25).

License keys are Ed25519-signed JSON payloads formatted as::

    PD1.<base64url(canonical_json)>.<base64url(signature_64_bytes)>

Only the Ed25519 public key is bundled with the application.  The private seed
stays exclusively inside the owner's offline ``scripts/keygen.py`` tool.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import platform
import sys
from dataclasses import dataclass
from datetime import date
from enum import StrEnum

from pharmadesk.application.audit import write_audit
from pharmadesk.application.errors import AppError, ValidationError
from pharmadesk.application.license_key import PUBLIC_KEY_HEX
from pharmadesk.application.permissions import Actor
from pharmadesk.domain.clock import Clock, SystemClock
from pharmadesk.domain.ed25519 import sign, verify
from pharmadesk.infrastructure.persistence.models import AppMeta, User
from pharmadesk.infrastructure.persistence.session import Database

LICENSE_PREFIX = "PD1"
LICENSE_SCHEMA = "pharmadesk.license/1"
META_LICENSE_KEY = "license.key"
META_TRIAL_STARTED = "license.trial_started_at"
TRIAL_DAYS = 14


class LicenseError(AppError):
    code = "license"


class LicenseStatus(StrEnum):
    VALID = "valid"
    TRIAL = "trial"
    EXPIRED = "expired"
    MACHINE_MISMATCH = "machine_mismatch"
    INVALID = "invalid"


@dataclass(frozen=True, slots=True)
class LicensePayload:
    customer: str
    machine_id: str
    tier: str
    issued_at: str
    expires_at: str | None


@dataclass(frozen=True, slots=True)
class LicenseState:
    status: LicenseStatus
    machine_id: str
    message_ar: str
    customer: str = ""
    tier: str = ""
    expires_at: str | None = None
    days_remaining: int | None = None

    @property
    def is_allowed(self) -> bool:
        return self.status in (LicenseStatus.VALID, LicenseStatus.TRIAL)


def _b64_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64_decode(text: str) -> bytes:
    padding = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode((text + padding).encode("ascii"))


def _canonical_json(payload: dict[str, object]) -> bytes:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
        "utf-8"
    )


def _read_windows_machine_guid() -> str:
    if sys.platform != "win32":
        return ""
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"SOFTWARE\Microsoft\Cryptography",
            0,
            winreg.KEY_READ | winreg.KEY_WOW64_64KEY,
        ) as key:
            value, _kind = winreg.QueryValueEx(key, "MachineGuid")
            return str(value).strip()
    except OSError:
        return ""


def machine_fingerprint() -> str:
    """Return a stable, non-reversible identifier for the current computer."""
    guid = _read_windows_machine_guid()
    raw = "|".join(
        [
            "pharmadesk-machine-v1",
            guid or platform.node(),
            platform.machine(),
            os.environ.get("PROCESSOR_IDENTIFIER", ""),
        ]
    )
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest().upper()[:16]
    return f"PD-{digest[0:4]}-{digest[4:8]}-{digest[8:12]}-{digest[12:16]}"


def encode_license(
    seed: bytes,
    *,
    customer: str,
    machine_id: str,
    issued_at: str,
    expires_at: str | None = None,
    tier: str = "standard",
) -> str:
    """Create a signed offline license key using the owner's private seed."""
    clean_customer = customer.strip()
    clean_machine = machine_id.strip().upper()
    if not clean_customer:
        raise ValueError("اسم العميل مطلوب لإصدار الترخيص")
    if not clean_machine:
        raise ValueError("بصمة الجهاز مطلوبة لإصدار الترخيص")
    if expires_at is not None:
        date.fromisoformat(expires_at)
    date.fromisoformat(issued_at)
    payload: dict[str, object] = {
        "schema": LICENSE_SCHEMA,
        "customer": clean_customer,
        "machine_id": clean_machine,
        "tier": tier.strip() or "standard",
        "issued_at": issued_at,
        "expires_at": expires_at,
    }
    raw_payload = _canonical_json(payload)
    signature = sign(seed, raw_payload)
    return f"{LICENSE_PREFIX}.{_b64_encode(raw_payload)}.{_b64_encode(signature)}"


def decode_and_verify_license(
    key_text: str,
    *,
    public_key: bytes,
) -> LicensePayload | None:
    """Verify signature and schema of a license key; returns ``None`` if invalid."""
    cleaned = "".join(key_text.strip().split())
    parts = cleaned.split(".")
    if len(parts) != 3 or parts[0] != LICENSE_PREFIX:
        return None
    try:
        raw_payload = _b64_decode(parts[1])
        signature = _b64_decode(parts[2])
    except Exception:
        return None
    if not verify(public_key, raw_payload, signature):
        return None
    try:
        parsed = json.loads(raw_payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(parsed, dict) or parsed.get("schema") != LICENSE_SCHEMA:
        return None
    customer = str(parsed.get("customer", "")).strip()
    machine_id = str(parsed.get("machine_id", "")).strip().upper()
    tier = str(parsed.get("tier", "standard")).strip() or "standard"
    issued_at = str(parsed.get("issued_at", "")).strip()
    expires_raw = parsed.get("expires_at")
    expires_at = None if expires_raw in (None, "") else str(expires_raw).strip()
    if not customer or not machine_id or not issued_at:
        return None
    try:
        date.fromisoformat(issued_at)
        if expires_at is not None:
            date.fromisoformat(expires_at)
    except ValueError:
        return None
    return LicensePayload(
        customer=customer,
        machine_id=machine_id,
        tier=tier,
        issued_at=issued_at,
        expires_at=expires_at,
    )


def _configured_public_key() -> bytes | None:
    cleaned = PUBLIC_KEY_HEX.strip()
    if not cleaned:
        return None
    try:
        data = bytes.fromhex(cleaned)
    except ValueError:
        return None
    return data if len(data) == 32 else None


class LicenseService:
    """Validate, activate and inspect offline licenses stored in ``app_meta``."""

    def __init__(
        self,
        db: Database,
        clock: Clock | None = None,
        *,
        public_key: bytes | None = None,
        machine_id: str | None = None,
        trial_days: int = TRIAL_DAYS,
    ) -> None:
        self._db = db
        self._clock = clock or SystemClock()
        self._public_key = public_key if public_key is not None else _configured_public_key()
        self._machine_id = (machine_id or machine_fingerprint()).upper()
        self._trial_days = max(0, int(trial_days))

    @property
    def machine_id(self) -> str:
        return self._machine_id

    def _get_meta(self, key: str) -> str:
        with self._db.read() as session:
            row = session.get(AppMeta, key)
            return row.value if row is not None else ""

    def _set_meta(self, key: str, value: str) -> None:
        with self._db.write_transaction() as session:
            row = session.get(AppMeta, key)
            if row is None:
                session.add(AppMeta(key=key, value=value))
            else:
                row.value = value

    def _ensure_trial_started(self) -> date:
        existing = self._get_meta(META_TRIAL_STARTED).strip()
        if existing:
            try:
                return date.fromisoformat(existing)
            except ValueError:
                # Tampered marker must be treated as expired rather than reset.
                return date(1970, 1, 1)
        today = self._clock.today()
        self._set_meta(META_TRIAL_STARTED, today.isoformat())
        return today

    def evaluate_key(self, key_text: str) -> LicenseState:
        """Evaluate a candidate key without persisting it."""
        if self._public_key is None:
            return LicenseState(
                status=LicenseStatus.INVALID,
                machine_id=self._machine_id,
                message_ar="مفتاح التحقق من الترخيص غير مضبوط في هذا البناء.",
            )
        payload = decode_and_verify_license(key_text, public_key=self._public_key)
        if payload is None:
            return LicenseState(
                status=LicenseStatus.INVALID,
                machine_id=self._machine_id,
                message_ar="مفتاح التفعيل غير صالح أو تم تعديله.",
            )
        if payload.machine_id != self._machine_id:
            return LicenseState(
                status=LicenseStatus.MACHINE_MISMATCH,
                machine_id=self._machine_id,
                customer=payload.customer,
                tier=payload.tier,
                expires_at=payload.expires_at,
                message_ar="هذا المفتاح مخصص لجهاز آخر ولا يعمل على هذا الجهاز.",
            )
        today = self._clock.today()
        if payload.expires_at is not None:
            expiry = date.fromisoformat(payload.expires_at)
            days_left = (expiry - today).days
            if days_left < 0:
                return LicenseState(
                    status=LicenseStatus.EXPIRED,
                    machine_id=self._machine_id,
                    customer=payload.customer,
                    tier=payload.tier,
                    expires_at=payload.expires_at,
                    days_remaining=0,
                    message_ar=f"انتهت صلاحية الترخيص في {payload.expires_at}.",
                )
            return LicenseState(
                status=LicenseStatus.VALID,
                machine_id=self._machine_id,
                customer=payload.customer,
                tier=payload.tier,
                expires_at=payload.expires_at,
                days_remaining=days_left,
                message_ar=f"مرخّص لـ {payload.customer} (متبقي {days_left} يوم).",
            )
        return LicenseState(
            status=LicenseStatus.VALID,
            machine_id=self._machine_id,
            customer=payload.customer,
            tier=payload.tier,
            expires_at=None,
            days_remaining=None,
            message_ar=f"ترخيص دائم مفعّل لـ {payload.customer}.",
        )

    def status(self) -> LicenseState:
        """Return the current persisted license or trial state."""
        stored = self._get_meta(META_LICENSE_KEY).strip()
        if stored:
            return self.evaluate_key(stored)
        started = self._ensure_trial_started()
        today = self._clock.today()
        elapsed = (today - started).days
        remaining = self._trial_days - elapsed
        if remaining > 0:
            expiry = date.fromordinal(started.toordinal() + self._trial_days).isoformat()
            return LicenseState(
                status=LicenseStatus.TRIAL,
                machine_id=self._machine_id,
                tier="trial",
                expires_at=expiry,
                days_remaining=remaining,
                message_ar=f"فترة تجريبية نشطة — متبقي {remaining} يوم (حتى {expiry}).",
            )
        return LicenseState(
            status=LicenseStatus.EXPIRED,
            machine_id=self._machine_id,
            tier="trial",
            expires_at=date.fromordinal(started.toordinal() + self._trial_days).isoformat(),
            days_remaining=0,
            message_ar="انتهت الفترة التجريبية. أدخل مفتاح تفعيل صالح للمتابعة.",
        )

    def activate(self, key_text: str, *, actor: Actor | None = None) -> LicenseState:
        """Validate and persist an activation key."""
        state = self.evaluate_key(key_text)
        if state.status is not LicenseStatus.VALID:
            raise ValidationError(state.message_ar)
        cleaned = "".join(key_text.strip().split())
        with self._db.write_transaction() as session:
            row = session.get(AppMeta, META_LICENSE_KEY)
            if row is None:
                session.add(AppMeta(key=META_LICENSE_KEY, value=cleaned))
            else:
                row.value = cleaned
            audit_actor = (
                actor
                if actor is not None and session.get(User, actor.user_id) is not None
                else None
            )
            write_audit(
                session,
                actor=audit_actor,
                action="license.activate",
                entity_type="license",
                entity_uid=state.machine_id,
                after={
                    "customer": state.customer,
                    "tier": state.tier,
                    "expires_at": state.expires_at,
                },
                reason="تفعيل ترخيص أوفلاين",
            )
        return state


__all__ = [
    "LICENSE_PREFIX",
    "LICENSE_SCHEMA",
    "META_LICENSE_KEY",
    "META_TRIAL_STARTED",
    "TRIAL_DAYS",
    "LicenseError",
    "LicensePayload",
    "LicenseService",
    "LicenseStatus",
    "decode_and_verify_license",
    "encode_license",
    "machine_fingerprint",
]
