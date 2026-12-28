"""Keyboard-wedge barcode scanner assembly (no Qt dependency).

A USB HID scanner behaves like a very fast keyboard: it types the code and then
sends Enter or Tab.  This assembler buffers rapid printable keystrokes, honours a
configurable terminator, prefix and suffix, and suppresses the duplicate event
stream produced by some devices.

The UI installs a Qt event filter that feeds every key here.  Because the
assembler reports whether a key was consumed, buffered scanner digits never leak
into an unrelated field, while slow human typing is released back to the focused
widget by the filter.
"""

from __future__ import annotations

from dataclasses import dataclass

_ENTER_KEYS = {"\r", "\n"}
_TAB_KEY = "\t"
_GS1_SEPARATOR = "\x1d"


@dataclass(frozen=True, slots=True)
class ScanConfig:
    min_length: int = 6
    max_gap_ms: int = 60
    terminator: str = "enter"
    prefix: str = ""
    suffix: str = ""
    duplicate_window_ms: int = 250
    max_length: int = 128

    def accepts(self, key: str) -> bool:
        if key in _ENTER_KEYS:
            return self.terminator in {"enter", "both"}
        if key == _TAB_KEY:
            return self.terminator in {"tab", "both"}
        return False


@dataclass(frozen=True, slots=True)
class FeedResult:
    """Outcome of feeding one key.

    ``consume`` tells the UI event filter to swallow the key.
    ``release`` is text that must be delivered to the focused widget because it
    turned out to be human typing rather than a scanner burst.
    ``scan`` is a completed, validated-for-length barcode.
    """

    consume: bool
    scan: str | None = None
    release: str = ""
    duplicate: bool = False


class ScanAssembler:
    def __init__(self, config: ScanConfig | None = None) -> None:
        self.config = config or ScanConfig()
        self._buffer: list[str] = []
        self._last_key_ms = 0
        self._last_scan: str | None = None
        self._last_scan_ms = -10_000

    @property
    def pending(self) -> str:
        return "".join(self._buffer)

    def reset(self) -> None:
        self._buffer.clear()
        self._last_key_ms = 0

    def feed(self, key: str, now_ms: int) -> FeedResult:
        if key == "":
            return FeedResult(consume=False)
        if len(key) != 1:
            # Pasted text is treated as manual input, never as a scanner burst.
            return FeedResult(consume=False, release=key)

        if key == _GS1_SEPARATOR:
            # GS1 FNC1 arrives as ASCII 29 from USB HID readers.  It is part of
            # the element string, not the end of a scan.
            if not self._buffer:
                return FeedResult(consume=False)
            self._buffer.append(key)
            self._last_key_ms = now_ms
            if len(self._buffer) > self.config.max_length:
                released = self.pending
                self.reset()
                return FeedResult(consume=False, release=released)
            return FeedResult(consume=True)

        if self.config.accepts(key):
            if not self._buffer:
                return FeedResult(consume=False)
            candidate = self._finish_candidate()
            self.reset()
            if candidate is None:
                return FeedResult(consume=False)
            if self._is_duplicate(candidate, now_ms):
                return FeedResult(consume=True, duplicate=True)
            self._last_scan = candidate
            self._last_scan_ms = now_ms
            return FeedResult(consume=True, scan=candidate)

        if 32 <= ord(key) <= 126:
            if not self._buffer:
                self._buffer.append(key)
                self._last_key_ms = now_ms
                return FeedResult(consume=True)
            gap = now_ms - self._last_key_ms
            if gap > self.config.max_gap_ms:
                released = self.pending
                self.reset()
                return FeedResult(consume=False, release=released)
            self._buffer.append(key)
            self._last_key_ms = now_ms
            if len(self._buffer) > self.config.max_length:
                released = self.pending
                self.reset()
                return FeedResult(consume=False, release=released)
            return FeedResult(consume=True)

        # A non-printable key (arrows, backspace, Alt) ends a scanner burst and
        # belongs to the focused widget.
        if self._buffer:
            released = self.pending
            self.reset()
            return FeedResult(consume=False, release=released)
        return FeedResult(consume=False)

    def poll(self, now_ms: int) -> FeedResult:
        """Release a stale buffer; the UI calls this from a short timer."""
        if not self._buffer:
            return FeedResult(consume=False)
        if now_ms - self._last_key_ms <= self.config.max_gap_ms:
            return FeedResult(consume=False)
        released = self.pending
        self.reset()
        return FeedResult(consume=False, release=released)

    def _finish_candidate(self) -> str | None:
        text = self.pending
        if len(text) < self.config.min_length:
            return None
        if self.config.prefix:
            if not text.startswith(self.config.prefix):
                return None
            text = text[len(self.config.prefix) :]
        if self.config.suffix:
            if not text.endswith(self.config.suffix):
                return None
            text = text[: -len(self.config.suffix)]
        text = text.strip()
        if not text:
            return None
        return text

    def _is_duplicate(self, code: str, now_ms: int) -> bool:
        return (
            code == self._last_scan
            and now_ms - self._last_scan_ms <= self.config.duplicate_window_ms
        )
