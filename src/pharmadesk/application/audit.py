"""Append-only, hash-chained audit trail."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from pharmadesk.application.permissions import Actor
from pharmadesk.domain.clock import Clock
from pharmadesk.infrastructure.persistence.models import AuditLog
from pharmadesk.infrastructure.persistence.session import utc_now_iso

_GENESIS = "0" * 64


def _canonical(payload: dict[str, Any]) -> str:
    return json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str
    )


def write_audit(
    session: Session,
    *,
    actor: Actor | None,
    action: str,
    entity_type: str,
    entity_uid: str = "",
    before: dict[str, Any] | None = None,
    after: dict[str, Any] | None = None,
    reason: str = "",
    clock: Clock | None = None,
) -> AuditLog:
    previous = session.scalar(select(AuditLog).order_by(AuditLog.id.desc()).limit(1))
    prev_hash = previous.chain_hash if previous is not None else _GENESIS
    timestamp = utc_now_iso(clock)
    payload = {
        "ts": timestamp,
        "user_id": actor.user_id if actor is not None else None,
        "action": action,
        "entity_type": entity_type,
        "entity_uid": entity_uid,
        "before": before,
        "after": after,
        "reason": reason,
    }
    chain_hash = hashlib.sha256((prev_hash + _canonical(payload)).encode("utf-8")).hexdigest()
    entry = AuditLog(
        ts=timestamp,
        user_id=actor.user_id if actor is not None else None,
        action=action,
        entity_type=entity_type,
        entity_uid=entity_uid,
        before_json=_canonical(before) if before is not None else None,
        after_json=_canonical(after) if after is not None else None,
        reason=reason,
        prev_hash=prev_hash,
        chain_hash=chain_hash,
    )
    session.add(entry)
    session.flush()
    return entry


def verify_audit_chain(session: Session) -> tuple[bool, str]:
    """Recompute the chain and return the first broken entry id, if any."""
    prev_hash = _GENESIS
    for entry in session.scalars(select(AuditLog).order_by(AuditLog.id)).all():
        payload = {
            "ts": entry.ts,
            "user_id": entry.user_id,
            "action": entry.action,
            "entity_type": entry.entity_type,
            "entity_uid": entry.entity_uid,
            "before": json.loads(entry.before_json) if entry.before_json else None,
            "after": json.loads(entry.after_json) if entry.after_json else None,
            "reason": entry.reason,
        }
        expected = hashlib.sha256((prev_hash + _canonical(payload)).encode("utf-8")).hexdigest()
        if entry.prev_hash != prev_hash or entry.chain_hash != expected:
            return False, f"سجل التدقيق مكسور عند السطر {entry.id}"
        prev_hash = entry.chain_hash
    return True, "سجل التدقيق سليم"
