"""Keyboard-wedge assembler: bursts, terminators, prefix/suffix, duplicates."""

from __future__ import annotations

from pharmadesk.application.scanning import FeedResult, ScanAssembler, ScanConfig


def feed_burst(
    assembler: ScanAssembler, text: str, *, start_ms: int = 0, gap_ms: int = 5
) -> tuple[list[FeedResult], int]:
    results: list[FeedResult] = []
    now = start_ms
    for character in text:
        results.append(assembler.feed(character, now))
        now += gap_ms
    return results, now


def scan(assembler: ScanAssembler, code: str, *, start_ms: int = 0) -> FeedResult:
    results, now = feed_burst(assembler, code, start_ms=start_ms)
    assert all(result.consume for result in results)
    terminator = assembler.feed("\r" if assembler.config.terminator != "tab" else "\t", now)
    return terminator


def test_fast_burst_with_enter_is_a_scan() -> None:
    assembler = ScanAssembler()
    code = "6221031123450"
    results, now = feed_burst(assembler, code)
    assert all(result.consume for result in results)
    done = assembler.feed("\r", now)
    assert done.consume is True
    assert done.scan == code
    assert assembler.pending == ""


def test_human_typing_is_released_to_the_widget() -> None:
    assembler = ScanAssembler(ScanConfig(max_gap_ms=60))
    first = assembler.feed("a", 0)
    assert first.consume is True
    second = assembler.feed("b", 500)
    assert second.consume is False
    assert second.release == "a"
    assert assembler.pending == ""


def test_tab_terminator_is_respected_when_configured() -> None:
    assembler = ScanAssembler(ScanConfig(terminator="tab"))
    _, now = feed_burst(assembler, "654321")
    assert assembler.feed("\r", now).consume is False
    assert assembler.feed("\r", now).scan is None
    assembler.reset()
    _, now = feed_burst(assembler, "654321", start_ms=now + 1000)
    done = assembler.feed("\t", now)
    assert done.scan == "654321"


def test_prefix_and_suffix_are_stripped() -> None:
    assembler = ScanAssembler(ScanConfig(prefix="<", suffix=">"))
    _, now = feed_burst(assembler, "<123456>")
    done = assembler.feed("\r", now)
    assert done.scan == "123456"


def test_prefix_mismatch_is_not_a_scan() -> None:
    assembler = ScanAssembler(ScanConfig(prefix="<"))
    _, now = feed_burst(assembler, "123456>")
    assert assembler.feed("\r", now).scan is None


def test_short_burst_below_min_length_is_ignored() -> None:
    assembler = ScanAssembler(ScanConfig(min_length=6))
    _, now = feed_burst(assembler, "123")
    assert assembler.feed("\r", now).scan is None


def test_duplicate_scan_within_window_is_suppressed() -> None:
    assembler = ScanAssembler(ScanConfig(duplicate_window_ms=250))
    first = scan(assembler, "123456")
    assert first.scan == "123456"
    second = scan(assembler, "123456", start_ms=100)
    assert second.scan is None
    assert second.duplicate is True


def test_duplicate_after_window_is_accepted_again() -> None:
    assembler = ScanAssembler(ScanConfig(duplicate_window_ms=250))
    assert scan(assembler, "123456").scan == "123456"
    again = scan(assembler, "123456", start_ms=10_000)
    assert again.scan == "123456"


def test_non_printable_key_ends_a_burst_without_scan() -> None:
    assembler = ScanAssembler()
    feed_burst(assembler, "123456")
    result = assembler.feed("\x1b", 50)
    assert result.consume is False
    assert result.release == "123456"
    assert assembler.pending == ""


def test_poll_releases_a_stale_buffer() -> None:
    assembler = ScanAssembler(ScanConfig(max_gap_ms=60))
    assembler.feed("7", 0)
    assert assembler.poll(30).release == ""
    stale = assembler.poll(200)
    assert stale.release == "7"
    assert assembler.pending == ""
