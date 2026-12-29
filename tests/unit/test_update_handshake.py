"""Tests for the startup handshake file used by the update helper."""

from __future__ import annotations

from pathlib import Path

import pytest

from pharmadesk.domain.update_handshake import (
    HANDSHAKE_FLAG,
    MAX_HANDSHAKE_BYTES,
    parse_update_handshake_argument,
    read_update_handshake,
    write_update_handshake,
)


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        ([], None),
        (["--other"], None),
        (["--update-handshake", "C:/temp/handshake.json"], Path("C:/temp/handshake.json")),
        (
            ["--foo", "--update-handshake", "relative.json", "--bar"],
            Path("relative.json"),
        ),
        (["--update-handshake=elsewhere.json"], Path("elsewhere.json")),
        (["--update-handshake=  spaced.json  "], Path("spaced.json")),
    ],
)
def test_parse_update_handshake_argument(argv: list[str], expected: Path | None) -> None:
    assert parse_update_handshake_argument(argv) == expected


def test_parse_update_handshake_argument_rejects_missing_or_empty_values() -> None:
    with pytest.raises(ValueError, match="مطلوب"):
        parse_update_handshake_argument([HANDSHAKE_FLAG])
    with pytest.raises(ValueError, match="مطلوب"):
        parse_update_handshake_argument([HANDSHAKE_FLAG, "   "])
    with pytest.raises(ValueError, match="مطلوب"):
        parse_update_handshake_argument([f"{HANDSHAKE_FLAG}="])
    with pytest.raises(ValueError, match="مطلوب"):
        parse_update_handshake_argument([f"{HANDSHAKE_FLAG}=  "])


def test_write_and_read_roundtrip_and_atomicity(tmp_path: Path) -> None:
    target = tmp_path / "nested" / "handshake.json"
    write_update_handshake(target, ok=True, version="0.2.0")
    assert read_update_handshake(target) == {
        "ok": True,
        "version": "0.2.0",
        "message": "",
    }
    assert not list(target.parent.glob("*.tmp"))

    write_update_handshake(target, ok=False, version="0.1.0", message="فشل" * 1000)
    marker = read_update_handshake(target)
    assert marker is not None
    assert marker["ok"] is False
    assert marker["version"] == "0.1.0"
    assert len(str(marker["message"])) == 2000

    # Overwrites existing marker atomically.
    write_update_handshake(target, ok=True, version="0.3.0", message="ok")
    assert read_update_handshake(target)["ok"] is True


def test_read_update_handshake_returns_none_for_invalid_content(tmp_path: Path) -> None:
    target = tmp_path / "handshake.json"
    assert read_update_handshake(target) is None
    assert read_update_handshake(tmp_path) is None

    target.write_text("not json", encoding="utf-8")
    assert read_update_handshake(target) is None

    target.write_bytes(b"\xff\xfe")
    assert read_update_handshake(target) is None

    target.write_text("[]", encoding="utf-8")
    assert read_update_handshake(target) is None

    target.write_text('{"ok": "yes"}', encoding="utf-8")
    assert read_update_handshake(target) is None

    target.write_text('{"ok": true, "version": 3}', encoding="utf-8")
    assert read_update_handshake(target) is not None

    target.write_text("", encoding="utf-8")
    assert read_update_handshake(target) is None

    target.write_text(" " * (MAX_HANDSHAKE_BYTES + 1), encoding="utf-8")
    assert read_update_handshake(target) is None


def test_write_update_handshake_rejects_unserializable_message(tmp_path: Path) -> None:
    # A non-string message is rejected by JSON serialisation and leaves no partial file.
    target = tmp_path / "h.json"
    with pytest.raises(TypeError):
        write_update_handshake(target, ok=True, version="0.2.0", message=object())  # type: ignore[arg-type]
    assert not target.exists()
    assert not list(tmp_path.glob("*.tmp"))
