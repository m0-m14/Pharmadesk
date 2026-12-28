from __future__ import annotations

import logging
import uuid
from pathlib import Path

import pytest

from pharmadesk.bootstrap.logging_setup import configure_logging
from pharmadesk.bootstrap.paths import is_within, project_root


def test_secrets_are_redacted_and_logs_stay_inside_the_project(
    tmp_path: Path,
) -> None:
    logs_dir = tmp_path / "logs"
    logger = configure_logging(logs_dir, name="pharmadesk.test")
    try:
        logger.info("login password=Secret123 token: abc")
        for handler in logger.handlers:
            handler.flush()

        text = (logs_dir / "pharmadesk.log").read_text(encoding="utf-8")
        assert "Secret123" not in text
        assert "password=***" in text
        assert "token=***" in text
        assert is_within(project_root(), logs_dir)
    finally:
        for handler in list(logger.handlers):
            logger.removeHandler(handler)
            handler.close()


def _cleanup(logger: logging.Logger) -> None:
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()


def test_reconfigure_replaces_handler_path_without_duplicates(tmp_path: Path) -> None:
    name = f"pharmadesk.reconfigure.{uuid.uuid4().hex}"
    first = tmp_path / "first"
    second = tmp_path / "second"
    logger = configure_logging(first, name=name)
    try:
        logger.info("first message")
        for handler in logger.handlers:
            handler.flush()
        assert "first message" in (first / "pharmadesk.log").read_text(encoding="utf-8")

        again = configure_logging(second, name=name)
        assert again is logger
        owned = [h for h in logger.handlers if getattr(h, "_pharmadesk_owned_handler", False)]
        assert len(owned) == 1
        assert Path(owned[0].baseFilename) == second / "pharmadesk.log"

        logger.info("second message")
        for handler in logger.handlers:
            handler.flush()
        second_text = (second / "pharmadesk.log").read_text(encoding="utf-8")
        first_text = (first / "pharmadesk.log").read_text(encoding="utf-8")
        assert "second message" in second_text
        assert "second message" not in first_text
    finally:
        _cleanup(logger)


def test_repeated_configuration_keeps_one_handler(tmp_path: Path) -> None:
    name = f"pharmadesk.repeat.{uuid.uuid4().hex}"
    logs_dir = tmp_path / "logs"
    configure_logging(logs_dir, name=name)
    logger = configure_logging(logs_dir, name=name)
    try:
        owned = [h for h in logger.handlers if getattr(h, "_pharmadesk_owned_handler", False)]
        assert len(owned) == 1
        logger.info("still logged")
        for handler in logger.handlers:
            handler.flush()
        text = (logs_dir / "pharmadesk.log").read_text(encoding="utf-8")
        assert text.count("still logged") == 1
    finally:
        _cleanup(logger)


def test_unrelated_handlers_are_preserved(tmp_path: Path) -> None:
    name = f"pharmadesk.foreign.{uuid.uuid4().hex}"
    logger = logging.getLogger(name)
    extra = logging.StreamHandler()
    logger.addHandler(extra)
    try:
        configure_logging(tmp_path / "logs", name=name)
        assert extra in logger.handlers
    finally:
        _cleanup(logger)


def test_log_directory_failure_is_propagated(tmp_path: Path) -> None:
    name = f"pharmadesk.failure.{uuid.uuid4().hex}"
    blocked = tmp_path / "not-a-directory"
    blocked.write_text("blocked", encoding="utf-8")
    with pytest.raises(FileExistsError):
        configure_logging(blocked, name=name)
    assert logging.getLogger(name).handlers == []
