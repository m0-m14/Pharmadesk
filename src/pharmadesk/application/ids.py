"""Document identity helpers for the application layer."""

from __future__ import annotations

import secrets
from datetime import UTC, datetime

from pharmadesk.domain.identifiers import DocumentUid


def now_ms() -> int:
    return int(datetime.now(UTC).timestamp() * 1000)


def new_uid() -> str:
    return str(DocumentUid.new(timestamp_ms=now_ms(), random_bytes=secrets.token_bytes(10)))
