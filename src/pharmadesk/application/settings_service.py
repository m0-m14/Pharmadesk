"""Typed access to persisted application settings with audited updates."""

from __future__ import annotations

from typing import Any

from pharmadesk.application.audit import write_audit
from pharmadesk.application.catalog_online import HttpCatalogClient
from pharmadesk.application.errors import ValidationError
from pharmadesk.application.permissions import ADMIN_SETTINGS, Actor, require
from pharmadesk.infrastructure.persistence.session import (
    DEFAULT_CATALOG_URL,
    DEFAULT_SETTINGS,
    Database,
    get_setting,
    set_setting,
)


def _effective_value(key: str, value: object) -> object:
    """Apply read-time defaults for databases created before a default existed."""
    if key == "catalog.online_url":
        text = value.strip() if isinstance(value, str) else ""
        return text or DEFAULT_CATALOG_URL
    return value


class SettingsService:
    def __init__(self, db: Database) -> None:
        self._db = db

    def all(self, actor: Actor) -> dict[str, Any]:
        require(actor, ADMIN_SETTINGS)
        with self._db.read() as session:
            return {
                key: _effective_value(key, get_setting(session, key))
                for key in DEFAULT_SETTINGS
            }

    def get(self, actor: Actor, key: str, default: object = None) -> Any:
        require(actor, ADMIN_SETTINGS)
        return self._get(key, default)

    def _get(self, key: str, default: object = None) -> Any:
        with self._db.read() as session:
            return _effective_value(key, get_setting(session, key, default))

    def get_str(self, key: str, default: str = "") -> str:
        value = self._get(key, default)
        return str(value) if value is not None else default

    def get_int(self, key: str, default: int = 0) -> int:
        value = self._get(key, default)
        if isinstance(value, bool):
            return int(value)
        try:
            return int(str(value))
        except (TypeError, ValueError):
            return default

    def get_bool(self, key: str, default: bool = False) -> bool:
        value = self._get(key, default)
        if isinstance(value, bool):
            return value
        return str(value).strip().lower() in {"1", "true", "yes", "on"}

    def update(self, actor: Actor, values: dict[str, object]) -> None:
        """Persist a batch of settings atomically; unknown keys are rejected."""
        require(actor, ADMIN_SETTINGS)
        unknown = sorted(set(values) - set(DEFAULT_SETTINGS))
        if unknown:
            raise ValidationError(f"إعدادات غير معروفة: {', '.join(unknown)}")
        normalized = dict(values)
        if "tax.rate_bp" in normalized:
            raw = normalized["tax.rate_bp"]
            if isinstance(raw, (bool, float)):
                raise ValidationError(
                    "قيمة نسبة الضريبة العامة يجب أن تكون عددًا صحيحًا بين 0 و10000"
                )
            try:
                if isinstance(raw, str):
                    text = raw.strip()
                    if not text or not text.isascii() or not text.isdigit():
                        raise ValueError
                    rate_bp = int(text)
                elif isinstance(raw, int):
                    rate_bp = raw
                else:
                    raise TypeError
            except (TypeError, ValueError) as exc:
                raise ValidationError(
                    "قيمة نسبة الضريبة العامة يجب أن تكون عددًا صحيحًا بين 0 و10000"
                ) from exc
            if not 0 <= rate_bp <= 10000:
                raise ValidationError("نسبة الضريبة العامة يجب أن تكون بين 0 و10000 نقطة أساس")
            normalized["tax.rate_bp"] = rate_bp
        for bool_key in (
            "receipt.show_tax",
            "receipt.show_discount",
            "catalog.auto_check_enabled",
            "catalog.auto_apply_enabled",
        ):
            if bool_key not in normalized:
                continue
            raw = normalized[bool_key]
            if isinstance(raw, bool):
                flag = raw
            elif isinstance(raw, int) and raw in (0, 1):
                flag = bool(raw)
            elif isinstance(raw, str) and raw.strip().lower() in {
                "1",
                "true",
                "yes",
                "on",
                "0",
                "false",
                "no",
                "off",
            }:
                flag = raw.strip().lower() in {"1", "true", "yes", "on"}
            else:
                raise ValidationError("قيمة الخيار يجب أن تكون منطقية (true أو false).")
            normalized[bool_key] = flag
        if "catalog.online_url" in normalized:
            raw_url = normalized["catalog.online_url"]
            if not isinstance(raw_url, str):
                raise ValidationError("رابط تحديث دليل الأدوية يجب أن يكون نصًا")
            cleaned_url = raw_url.strip()
            if not cleaned_url:
                # Blank resets to the official built-in catalogue source.
                normalized["catalog.online_url"] = DEFAULT_CATALOG_URL
            else:
                # Raises a clear CatalogOnlineError (a ValidationError subclass)
                # for insecure or malformed URLs; stores the normalized form.
                candidate = HttpCatalogClient(base_url=cleaned_url).base_url
                if candidate.rstrip("/") == DEFAULT_CATALOG_URL.rstrip("/"):
                    normalized["catalog.online_url"] = DEFAULT_CATALOG_URL
                else:
                    normalized["catalog.online_url"] = candidate
        if "catalog.auto_check_enabled" in normalized or "catalog.auto_apply_enabled" in normalized:
            effective_check = normalized.get(
                "catalog.auto_check_enabled",
                self.get_bool("catalog.auto_check_enabled", True),
            )
            effective_apply = normalized.get(
                "catalog.auto_apply_enabled",
                self.get_bool("catalog.auto_apply_enabled", False),
            )
            if bool(effective_apply) and not bool(effective_check):
                raise ValidationError(
                    "لا يمكن تفعيل التطبيق التلقائي لتحديثات دليل الأدوية "
                    "أثناء تعطيل الفحص التلقائي."
                )
        with self._db.transaction() as session:
            before = {key: get_setting(session, key) for key in normalized}
            for key, value in normalized.items():
                set_setting(session, key, value, user_id=actor.user_id)
            write_audit(
                session,
                actor=actor,
                action="settings.update",
                entity_type="settings",
                before={key: str(value) for key, value in before.items()},
                after={key: str(value) for key, value in normalized.items()},
            )

    def preference(self, key: str, default: object = None) -> Any:
        """Read a per-user interface preference without the admin permission."""
        if not key.startswith("ui.") or key not in DEFAULT_SETTINGS:
            raise ValidationError("تفضيل واجهة غير معروف")
        return self._get(key, default)

    def set_preference(self, actor: Actor, key: str, value: object) -> None:
        """Persist a harmless interface preference (sidebar state, etc.)."""
        if not key.startswith("ui.") or key not in DEFAULT_SETTINGS:
            raise ValidationError("تفضيل واجهة غير معروف")
        with self._db.transaction() as session:
            before = get_setting(session, key)
            set_setting(session, key, value, user_id=actor.user_id)
            write_audit(
                session,
                actor=actor,
                action="ui.preference",
                entity_type="settings",
                entity_uid=key,
                before={"value": str(before)},
                after={"value": str(value)},
            )
