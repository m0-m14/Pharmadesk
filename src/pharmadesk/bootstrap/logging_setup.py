"""Application logging with rotation and secret redaction."""

from __future__ import annotations

import logging
import re
from logging.handlers import RotatingFileHandler
from pathlib import Path

_OWNED_HANDLER = "_pharmadesk_owned_handler"
_SECRET_PATTERN = re.compile(r"(?i)\b(password|passwd|secret|token|api[_-]?key)\b\s*[=:]\s*\S+")


class RedactionFilter(logging.Filter):
    """Remove obvious credential values before a record reaches disk."""

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        redacted = _SECRET_PATTERN.sub(lambda match: f"{match.group(1)}=***", message)
        if redacted != message:
            record.msg = redacted
            record.args = ()
        return True


def configure_logging(
    logs_dir: Path, level: int = logging.INFO, *, name: str = "pharmadesk"
) -> logging.Logger:
    """Configure the file handler for ``logs_dir`` idempotently.

    Repeated calls keep exactly one handler owned by this function.  Calling
    again with a different directory replaces that handler so records never
    silently continue going to the old path.  Handlers added by other code are
    left untouched, and failures to create the file propagate to the caller.
    """
    logs_dir.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger(name)
    logger.setLevel(level)
    logger.propagate = False

    handler = RotatingFileHandler(
        logs_dir / "pharmadesk.log",
        maxBytes=5 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    setattr(handler, _OWNED_HANDLER, True)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    handler.addFilter(RedactionFilter())

    for previous in list(logger.handlers):
        if getattr(previous, _OWNED_HANDLER, False):
            logger.removeHandler(previous)
            previous.close()
    logger.addHandler(handler)
    return logger
