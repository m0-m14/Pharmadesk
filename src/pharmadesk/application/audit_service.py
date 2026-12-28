"""Read-only access to the append-only audit trail and its hash chain."""

from __future__ import annotations

from sqlalchemy import select

from pharmadesk.application.audit import verify_audit_chain
from pharmadesk.application.dto import AuditRow
from pharmadesk.application.permissions import ADMIN_AUDIT, Actor, require
from pharmadesk.infrastructure.persistence.models import AuditLog, User
from pharmadesk.infrastructure.persistence.session import Database


class AuditService:
    def __init__(self, db: Database) -> None:
        self._db = db

    def verify(self, actor: Actor) -> tuple[bool, str]:
        require(actor, ADMIN_AUDIT)
        with self._db.read() as session:
            return verify_audit_chain(session)

    def entries(self, actor: Actor, *, limit: int = 300) -> list[AuditRow]:
        require(actor, ADMIN_AUDIT)
        with self._db.read() as session:
            rows = session.execute(
                select(AuditLog, User.username)
                .outerjoin(User, User.id == AuditLog.user_id)
                .order_by(AuditLog.id.desc())
                .limit(max(1, min(limit, 5000)))
            ).all()
            return [
                AuditRow(
                    id=entry.id,
                    ts=entry.ts,
                    username=username or (f"user#{entry.user_id}" if entry.user_id else "نظام"),
                    action=entry.action,
                    entity_type=entry.entity_type,
                    entity_uid=entry.entity_uid,
                    reason=entry.reason,
                )
                for entry, username in rows
            ]


__all__ = ["AuditService"]
