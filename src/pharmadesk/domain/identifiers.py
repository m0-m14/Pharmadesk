"""Client-generated document identity using ULID.

The architecture requires a 26-character ``uid`` on every document.  ULID is
used because it fits that fixed width while remaining time-sortable.  Clock and
entropy are supplied by the caller so the domain layer stays free of OS clock
and I/O access.  Human-facing document numbering depends on OD-06 and is
deliberately not implemented here.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Self

from pharmadesk.domain.errors import InvalidDocumentUidError

_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_DECODE = {character: index for index, character in enumerate(_ALPHABET)}
_UID_LENGTH = 26
_TIMESTAMP_LENGTH = 10
_RANDOM_LENGTH = 16
_RANDOM_BYTES = 10
_MAX_TIMESTAMP_MS = (1 << 48) - 1


def _encode(value: int, length: int) -> str:
    characters: list[str] = []
    for _ in range(length):
        characters.append(_ALPHABET[value & 0x1F])
        value >>= 5
    if value:
        raise ValueError("value does not fit in the requested length")
    return "".join(reversed(characters))


def _decode_character(character: str) -> int:
    try:
        return _DECODE[character]
    except KeyError as exc:
        raise InvalidDocumentUidError(f"invalid Crockford Base32 character: {character!r}") from exc


@dataclass(frozen=True, slots=True, order=True)
class DocumentUid:
    """A validated, immutable 26-character ULID for a document."""

    value: str

    def __post_init__(self) -> None:
        if type(self.value) is not str:
            raise InvalidDocumentUidError("document uid must be a string")
        raw = self.value
        if not raw.isascii() or len(raw) != _UID_LENGTH:
            raise InvalidDocumentUidError(f"document uid must be {_UID_LENGTH} ASCII characters")
        normalized = raw.upper()
        object.__setattr__(self, "value", normalized)
        for character in normalized:
            _decode_character(character)
        if _decode_character(normalized[0]) > 0x07:
            raise InvalidDocumentUidError("document uid exceeds the 128-bit ULID range")

    @classmethod
    def new(cls, *, timestamp_ms: int, random_bytes: bytes) -> Self:
        if type(timestamp_ms) is not int:
            raise InvalidDocumentUidError("timestamp_ms must be an integer")
        if not 0 <= timestamp_ms <= _MAX_TIMESTAMP_MS:
            raise InvalidDocumentUidError("timestamp_ms is outside the ULID range")
        if type(random_bytes) is not bytes or len(random_bytes) != _RANDOM_BYTES:
            raise InvalidDocumentUidError("random_bytes must be exactly 10 bytes")
        timestamp = _encode(timestamp_ms, _TIMESTAMP_LENGTH)
        randomness = _encode(int.from_bytes(random_bytes, "big"), _RANDOM_LENGTH)
        return cls(timestamp + randomness)

    @property
    def timestamp_ms(self) -> int:
        timestamp = 0
        for character in self.value[:_TIMESTAMP_LENGTH]:
            timestamp = (timestamp << 5) | _decode_character(character)
        return timestamp

    @property
    def random_bytes(self) -> bytes:
        """Return the 80-bit ULID randomness supplied by the caller."""
        randomness = 0
        for character in self.value[_TIMESTAMP_LENGTH:]:
            randomness = (randomness << 5) | _decode_character(character)
        return randomness.to_bytes(_RANDOM_BYTES, "big")

    def __str__(self) -> str:
        return self.value

    def __repr__(self) -> str:
        return f"DocumentUid('{self.value}')"
