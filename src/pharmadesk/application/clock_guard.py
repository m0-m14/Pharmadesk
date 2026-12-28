"""Clock integrity guard: high-water mark, monotonic session check, audit.

The goal is detective, not cryptographic: an offline workstation can always have
its clock changed.  What this module guarantees is that a backward clock change
is noticed, persisted and fails closed for date-sensitive writes, and that only
a documented correction can resume normal operation.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from pharmadesk.application.audit import write_audit
from pharmadesk.application.errors import ClockIntegrityError, ValidationError
from pharmadesk.application.permissions import ADMIN_SETTINGS, Actor, require
from pharmadesk.domain.clock import Clock
from pharmadesk.infrastructure.persistence.models import AppMeta, Batch
from pharmadesk.infrastructure.persistence.session import Database

STATE_OK = "ok"
STATE_SUSPECT = "suspect"
STATE_BLOCKED = "blocked"

LOGGER = logging.getLogger("pharmadesk.clock")

_RANK = {STATE_OK: 0, STATE_SUSPECT: 1, STATE_BLOCKED: 2}

#: Incidents detected inside a write transaction are queued here and flushed by
#: :class:`~pharmadesk.infrastructure.persistence.session.Database` *after* the
#: transaction releases the SQLite write lock.  Writing them immediately from a
#: second connection would block until ``busy_timeout`` and then fail with
#: ``database is locked`` while the caller legitimately holds ``BEGIN IMMEDIATE``.
_PENDING_INCIDENTS: ContextVar[tuple[Callable[[], None], ...]] = ContextVar(
    "pharmadesk_pending_clock_incidents", default=()
)


def schedule_incident(write: Callable[[], None]) -> None:
    """Queue an incident write that must run after the current transaction ends."""
    _PENDING_INCIDENTS.set((*_PENDING_INCIDENTS.get(), write))


def flush_pending_incidents() -> None:
    """Persist queued clock incidents now that the write lock has been released."""
    pending = _PENDING_INCIDENTS.get()
    if not pending:
        return
    _PENDING_INCIDENTS.set(())
    for write in pending:
        try:
            write()
        except Exception:  # never mask the original failure
            LOGGER.exception("failed to persist a deferred clock incident")


HWM_UTC_KEY = "clock.hwm_utc"
HWM_DAY_KEY = "clock.hwm_day"
OFFSET_KEY = "clock.last_offset_min"
STATE_KEY = "clock.state"
STATE_REASON_KEY = "clock.state_reason"
LAST_CHECK_KEY = "clock.last_check_utc"
ANOMALY_SEQ_KEY = "clock.anomaly_seq"

# Thresholds from docs/CLOCK_INTEGRITY_DESIGN.md §5.1 (CD-01).
SESSION_ROLLBACK_SECONDS = 120
SESSION_FORWARD_SECONDS = 24 * 60 * 60
RESTART_ROLLBACK_SUSPECT = timedelta(minutes=5)
RESTART_ROLLBACK_BLOCKED = timedelta(minutes=60)
DST_TOLERANCE_MINUTES = 60


@dataclass(frozen=True, slots=True)
class ClockVerdict:
    """The outcome of one clock evaluation."""

    state: str
    reason: str
    observed_utc: datetime
    observed_day: date
    offset_minutes: int
    hwm_utc: datetime | None
    hwm_day: date | None

    @property
    def trusted(self) -> bool:
        return self.state == STATE_OK

    @property
    def label(self) -> str:
        return f"clock_{self.state}"


def _meta(session: Session, key: str) -> str | None:
    row = session.get(AppMeta, key)
    return None if row is None else row.value


def _set_meta(session: Session, key: str, value: str) -> None:
    row = session.get(AppMeta, key)
    if row is None:
        session.add(AppMeta(key=key, value=value))
    else:
        row.value = value


def _parse_utc(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _parse_day(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


class ClockGuard:
    """Evaluate the system clock and fail closed for date-sensitive writes."""

    def __init__(
        self,
        db: Database,
        clock: Clock,
        *,
        monotonic: Callable[[], float] = time.monotonic,
        enforce_monotonic: bool = True,
    ) -> None:
        self._db = db
        self._clock = clock
        self._monotonic = monotonic
        self._enforce_monotonic = enforce_monotonic
        self._anchor_mono = monotonic()
        self._anchor_wall = clock.now()
        self._last_state = STATE_OK
        self._last_reason = ""

    # ------------------------------------------------------------- evaluation
    def _evaluate(self, session: Session, *, source: str) -> ClockVerdict:
        observed_utc = self._clock.now()
        if observed_utc.tzinfo is None:
            observed_utc = observed_utc.replace(tzinfo=UTC)
        observed_utc = observed_utc.astimezone(UTC)
        observed_day = self._clock.today()
        offset = self._clock.utc_offset_minutes()

        hwm_utc = _parse_utc(_meta(session, HWM_UTC_KEY))
        hwm_day = _parse_day(_meta(session, HWM_DAY_KEY))
        last_offset = _meta(session, OFFSET_KEY)
        stored_state = _meta(session, STATE_KEY) or STATE_OK
        stored_reason = _meta(session, STATE_REASON_KEY) or ""

        state = STATE_OK
        reason = ""

        if hwm_day is not None and observed_day < hwm_day:
            state, reason = STATE_BLOCKED, "local_day_rollback"
        elif hwm_utc is not None:
            delta = observed_utc - hwm_utc
            if delta < -RESTART_ROLLBACK_BLOCKED:
                state, reason = STATE_BLOCKED, "utc_rollback"
            elif delta < -RESTART_ROLLBACK_SUSPECT:
                state, reason = STATE_SUSPECT, "utc_rollback_minor"

        if state == STATE_OK and last_offset is not None:
            try:
                previous_offset = int(last_offset)
            except ValueError:
                previous_offset = offset
            shift = abs(offset - previous_offset)
            if shift:
                # A DST step or a small offset adjustment is expected; it is
                # only suspicious when it is large or moves the business day.
                if shift > DST_TOLERANCE_MINUTES:
                    state, reason = STATE_SUSPECT, "timezone_change"
                elif hwm_day is not None and observed_day < hwm_day:
                    state, reason = STATE_BLOCKED, "timezone_day_rollback"

        if state == STATE_OK and self._enforce_monotonic:
            deviation = (observed_utc - self._anchor_wall).total_seconds() - (
                self._monotonic() - self._anchor_mono
            )
            if deviation <= -SESSION_ROLLBACK_SECONDS:
                state, reason = STATE_SUSPECT, "session_rollback"
            elif deviation > SESSION_FORWARD_SECONDS:
                state, reason = STATE_SUSPECT, "session_forward"

        # A persisted incident never downgrades automatically: fixing the
        # Windows clock alone is not a correction.
        if _RANK.get(stored_state, 0) > _RANK[state]:
            state = stored_state
            reason = stored_reason or "unresolved_incident"

        if source == "startup" and state == STATE_OK and stored_state != STATE_OK:
            # Startup observes a consistent clock but the previous incident is
            # still unresolved; keep it visible.
            state = stored_state
            reason = stored_reason or "unresolved_incident"

        return ClockVerdict(
            state=state,
            reason=reason,
            observed_utc=observed_utc,
            observed_day=observed_day,
            offset_minutes=offset,
            hwm_utc=hwm_utc,
            hwm_day=hwm_day,
        )

    def _persist_trusted(self, session: Session, verdict: ClockVerdict) -> None:
        hwm_utc = verdict.hwm_utc
        if hwm_utc is None or verdict.observed_utc > hwm_utc:
            hwm_utc = verdict.observed_utc
        hwm_day = verdict.hwm_day
        if hwm_day is None or verdict.observed_day > hwm_day:
            hwm_day = verdict.observed_day
        _set_meta(session, HWM_UTC_KEY, hwm_utc.isoformat().replace("+00:00", "Z"))
        _set_meta(session, HWM_DAY_KEY, hwm_day.isoformat())
        _set_meta(session, OFFSET_KEY, str(verdict.offset_minutes))
        _set_meta(session, LAST_CHECK_KEY, verdict.observed_utc.isoformat().replace("+00:00", "Z"))
        _set_meta(session, STATE_KEY, STATE_OK)
        _set_meta(session, STATE_REASON_KEY, "")
        self._last_state = STATE_OK
        self._last_reason = ""

    def _record_incident(
        self, *, verdict: ClockVerdict, actor: Actor | None, operation: str, source: str
    ) -> None:
        """Queue an incident to be persisted after the caller transaction ends.

        A detection usually happens *inside* a write transaction that already
        holds the SQLite write lock; opening a second connection right now would
        block until ``busy_timeout`` and then fail with ``database is locked``.
        The queued write runs once the lock is released (see
        :func:`flush_pending_incidents`), so the incident still survives the
        rollback of the rejected business operation.
        """
        self._last_state = verdict.state
        self._last_reason = verdict.reason
        schedule_incident(
            lambda: self._persist_incident(
                verdict=verdict, actor=actor, operation=operation, source=source
            )
        )

    def _persist_incident(
        self, *, verdict: ClockVerdict, actor: Actor | None, operation: str, source: str
    ) -> None:
        """Write one incident row in its own transaction (lock must be free)."""
        with self._db.transaction() as session:
            seq_row = session.get(AppMeta, ANOMALY_SEQ_KEY)
            seq = int(seq_row.value) + 1 if seq_row is not None else 1
            _set_meta(session, ANOMALY_SEQ_KEY, str(seq))
            _set_meta(session, STATE_KEY, verdict.state)
            _set_meta(session, STATE_REASON_KEY, verdict.reason)
            _set_meta(
                session, LAST_CHECK_KEY, verdict.observed_utc.isoformat().replace("+00:00", "Z")
            )
            write_audit(
                session,
                actor=actor,
                action="clock.anomaly_detected",
                entity_type="clock",
                entity_uid=f"anomaly-{seq}",
                before={
                    "hwm_utc": verdict.hwm_utc.isoformat() if verdict.hwm_utc else None,
                    "hwm_day": verdict.hwm_day.isoformat() if verdict.hwm_day else None,
                },
                after={
                    "observed_utc": verdict.observed_utc.isoformat(),
                    "observed_day": verdict.observed_day.isoformat(),
                    "offset_minutes": verdict.offset_minutes,
                    "source": source,
                    "operation": operation,
                    "severity": verdict.state,
                    "reason": verdict.reason,
                },
                reason=verdict.reason,
            )
        self._last_state = verdict.state
        self._last_reason = verdict.reason

    # ------------------------------------------------------------------- api
    def initialize(self) -> ClockVerdict:
        """Evaluate at startup, persist the HWM and record any incident."""
        with self._db.transaction() as session:
            verdict = self._evaluate(session, source="startup")
            if verdict.state == STATE_OK:
                self._persist_trusted(session, verdict)
                return verdict
        self._persist_incident(verdict=verdict, actor=None, operation="startup", source="startup")
        return verdict

    def status(self) -> ClockVerdict:
        """Read-only status for the UI banner; never mutates persisted state."""
        with self._db.read() as session:
            return self._evaluate(session, source="status")

    def check(self, session: Session, *, actor: Actor, operation: str) -> ClockVerdict:
        """Fail closed for a date-sensitive write, and advance the HWM on success.

        The HWM is written through ``session`` so a rolled-back business
        transaction also rolls back the HWM advance.
        """
        verdict = self._evaluate(session, source="operation")
        if verdict.state != STATE_OK:
            if self._last_state != verdict.state or self._last_reason != verdict.reason:
                self._record_incident(
                    verdict=verdict, actor=actor, operation=operation, source="operation"
                )
            else:
                self._record_blocked(actor=actor, operation=operation, verdict=verdict)
            raise ClockIntegrityError(self._message(verdict))
        self._persist_trusted(session, verdict)
        return verdict

    def _record_blocked(self, *, actor: Actor, operation: str, verdict: ClockVerdict) -> None:
        schedule_incident(
            lambda: self._persist_blocked(actor=actor, operation=operation, verdict=verdict)
        )

    def _persist_blocked(self, *, actor: Actor, operation: str, verdict: ClockVerdict) -> None:
        with self._db.transaction() as session:
            write_audit(
                session,
                actor=actor,
                action="clock.operation_blocked",
                entity_type="clock",
                entity_uid=f"clock-{verdict.state}",
                after={
                    "operation": operation,
                    "state": verdict.state,
                    "reason": verdict.reason,
                    "observed_day": verdict.observed_day.isoformat(),
                    "hwm_day": verdict.hwm_day.isoformat() if verdict.hwm_day else None,
                },
                reason=self._message(verdict),
            )

    @staticmethod
    def _message(verdict: ClockVerdict) -> str:
        return (
            f"ساعة الجهاز غير موثوقة ({verdict.label}: {verdict.reason}). "
            "لا يمكن تسجيل بيع أو مرتجع أو استلام أو تحصيل أو فتح وردية الآن. "
            "صحّح تاريخ ووقت Windows من مصدر موثوق ثم أجرِ تصحيحًا موثقًا. "
            "القراءة والتقارير والنسخ الاحتياطي متاحة."
        )

    # ------------------------------------------------------------- correction
    def correct(
        self,
        actor: Actor,
        *,
        reason: str,
        verified_source: str,
        backup_ref: str = "",
    ) -> ClockVerdict:
        """Documented recovery: verify the source, quarantine the disputed window.

        This is deliberately *not* an override: it requires a reason and a
        verified external source, writes an audit trail, and quarantines every
        batch whose expiry falls inside a backward window before accepting the
        new time.
        """
        require(actor, ADMIN_SETTINGS)
        if len(reason.strip()) < 10:
            raise ValidationError("سبب تصحيح الساعة مطلوب ومفصّل")
        if not verified_source.strip():
            raise ValidationError("مصدر التحقق من الوقت مطلوب")
        with self._db.transaction() as session:
            verdict = self._evaluate(session, source="correction")
            old_hwm_day = verdict.hwm_day
            old_hwm_utc = verdict.hwm_utc
            disputed: list[dict[str, str]] = []
            disputed_from: date | None = None
            if old_hwm_day is not None and verdict.observed_day < old_hwm_day:
                disputed_from = verdict.observed_day
                batches = session.scalars(
                    select(Batch).where(
                        Batch.expiry_date.is_not(None),
                        Batch.expiry_date >= verdict.observed_day.isoformat(),
                        Batch.expiry_date < old_hwm_day.isoformat(),
                        Batch.status.not_in({"writeoff", "recalled", "depleted"}),
                    )
                ).all()
                for batch in batches:
                    if batch.status != "quarantined":
                        batch.status = "quarantined"
                    disputed.append(
                        {
                            "batch_id": str(batch.id),
                            "batch_no": batch.batch_no,
                            "expiry_date": batch.expiry_date or "",
                            "qty_on_hand": str(batch.qty_on_hand_base),
                        }
                    )
            write_audit(
                session,
                actor=actor,
                action="clock.correction_started",
                entity_type="clock",
                before={
                    "hwm_utc": old_hwm_utc.isoformat() if old_hwm_utc else None,
                    "hwm_day": old_hwm_day.isoformat() if old_hwm_day else None,
                },
                after={
                    "observed_day": verdict.observed_day.isoformat(),
                    "observed_utc": verdict.observed_utc.isoformat(),
                },
                reason=reason.strip(),
            )
            if disputed:
                write_audit(
                    session,
                    actor=actor,
                    action="clock.disputed_batches_quarantined",
                    entity_type="clock",
                    before={"window_from": disputed_from.isoformat() if disputed_from else None},
                    after={
                        "window_to": old_hwm_day.isoformat() if old_hwm_day else None,
                        "batches": disputed,
                    },
                    reason="clock_disputed_window",
                )
            _set_meta(session, HWM_UTC_KEY, verdict.observed_utc.isoformat().replace("+00:00", "Z"))
            _set_meta(session, HWM_DAY_KEY, verdict.observed_day.isoformat())
            _set_meta(session, OFFSET_KEY, str(verdict.offset_minutes))
            _set_meta(session, STATE_KEY, STATE_OK)
            _set_meta(session, STATE_REASON_KEY, "")
            _set_meta(
                session, LAST_CHECK_KEY, verdict.observed_utc.isoformat().replace("+00:00", "Z")
            )
            write_audit(
                session,
                actor=actor,
                action="clock.correction_applied",
                entity_type="clock",
                before={
                    "hwm_utc": old_hwm_utc.isoformat() if old_hwm_utc else None,
                    "hwm_day": old_hwm_day.isoformat() if old_hwm_day else None,
                },
                after={
                    "hwm_utc": verdict.observed_utc.isoformat(),
                    "hwm_day": verdict.observed_day.isoformat(),
                    "offset_minutes": verdict.offset_minutes,
                    "result": STATE_OK,
                    "verified_source": verified_source.strip(),
                    "backup_ref": backup_ref.strip(),
                    "disputed_window": [
                        disputed_from.isoformat() if disputed_from else None,
                        old_hwm_day.isoformat() if old_hwm_day else None,
                    ],
                },
                reason=reason.strip(),
            )
        self._anchor_mono = self._monotonic()
        self._anchor_wall = self._clock.now()
        self._last_state = STATE_OK
        self._last_reason = ""
        return ClockVerdict(
            state=STATE_OK,
            reason="",
            observed_utc=verdict.observed_utc,
            observed_day=verdict.observed_day,
            offset_minutes=verdict.offset_minutes,
            hwm_utc=verdict.observed_utc,
            hwm_day=verdict.observed_day,
        )


__all__ = [
    "ANOMALY_SEQ_KEY",
    "STATE_BLOCKED",
    "STATE_OK",
    "STATE_SUSPECT",
    "ClockGuard",
    "ClockVerdict",
]
