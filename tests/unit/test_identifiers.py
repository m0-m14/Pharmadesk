from __future__ import annotations

import re

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from pharmadesk.domain import DocumentUid, InvalidDocumentUidError

ULID_PATTERN = re.compile(r"^[0-9A-HJKMNP-TV-Z]{26}$")
GOLDEN_UID = "01ARYZ6S410000000000000000"
GOLDEN_TIMESTAMP_MS = 1_469_918_176_385


def test_new_uid_has_ulid_shape() -> None:
    uid = DocumentUid.new(timestamp_ms=1_700_000_000_000, random_bytes=b"\x01" * 10)
    assert len(uid.value) == 26
    assert ULID_PATTERN.fullmatch(uid.value)


def test_new_uid_can_be_deterministic() -> None:
    uid = DocumentUid.new(
        timestamp_ms=GOLDEN_TIMESTAMP_MS,
        random_bytes=b"\x00" * 10,
    )
    assert uid.value == GOLDEN_UID
    assert uid.timestamp_ms == GOLDEN_TIMESTAMP_MS


def test_timestamp_is_extracted_from_a_known_uid() -> None:
    assert DocumentUid(GOLDEN_UID).timestamp_ms == GOLDEN_TIMESTAMP_MS


def test_lowercase_is_normalized() -> None:
    assert DocumentUid(GOLDEN_UID.lower()) == DocumentUid(GOLDEN_UID)


def test_uids_are_lexicographically_time_sortable() -> None:
    earlier = DocumentUid.new(timestamp_ms=1_000, random_bytes=b"\x00" * 10)
    later = DocumentUid.new(timestamp_ms=1_001, random_bytes=b"\x00" * 10)
    assert earlier < later


def test_same_timestamp_orders_by_randomness() -> None:
    first = DocumentUid.new(timestamp_ms=1_000, random_bytes=b"\x00" * 9 + b"\x00")
    second = DocumentUid.new(timestamp_ms=1_000, random_bytes=b"\x00" * 9 + b"\x01")
    assert first < second


def test_generated_uids_are_unique() -> None:
    uids = {
        DocumentUid.new(
            timestamp_ms=1_700_000_000_000,
            random_bytes=index.to_bytes(10, "big"),
        ).value
        for index in range(1_000)
    }
    assert len(uids) == 1_000


@pytest.mark.parametrize(
    "value",
    [
        "",
        "0" * 25,
        "0" * 27,
        "0" * 25 + "I",
        "0" * 25 + "L",
        "0" * 25 + "O",
        "0" * 25 + "U",
        "0" * 25 + "-",
        "0" * 25 + " ",
        "8" + "0" * 25,
    ],
)
def test_invalid_uid_text_is_rejected(value: str) -> None:
    with pytest.raises(InvalidDocumentUidError):
        DocumentUid(value)


@pytest.mark.parametrize(
    ("value", "description"),
    [
        ("0" * 25 + "\u017f", "Latin small long s (U+017F) maps to S via upper()"),
        ("0" * 24 + "\u00df", "Latin small sharp s (ß) maps to SS via upper()"),
        ("0" * 24 + "\ufb05", "Latin small ligature long st (ﬅ) maps to ST via upper()"),
    ],
)
def test_unicode_case_mapping_bypass_is_rejected(value: str, description: str) -> None:
    """Non-ASCII characters that upper() maps to valid Crockford Base32 must
    be caught before case conversion.  See: Unicode case-mapping bypass."""
    with pytest.raises(InvalidDocumentUidError):
        DocumentUid(value)


@pytest.mark.parametrize(
    "value",
    [
        "0" * 25 + "\u0660",  # Arabic-Indic digit zero
        "0" * 25 + "\u0410",  # Cyrillic A
        "0" * 25 + "\u00c9",  # Latin É
        "\u200e" + "0" * 25,  # LTR mark prefix
    ],
)
def test_non_ascii_characters_are_rejected(value: str) -> None:
    with pytest.raises(InvalidDocumentUidError):
        DocumentUid(value)


def test_non_string_uid_is_rejected() -> None:
    with pytest.raises(InvalidDocumentUidError):
        DocumentUid(123)  # type: ignore[arg-type]


@pytest.mark.parametrize("timestamp_ms", [-1, 2**48, 1.0, True, None])
def test_invalid_timestamp_is_rejected(timestamp_ms: object) -> None:
    with pytest.raises(InvalidDocumentUidError):
        DocumentUid.new(  # type: ignore[arg-type]
            timestamp_ms=timestamp_ms,
            random_bytes=b"\x00" * 10,
        )


@pytest.mark.parametrize("random_bytes", [b"short", b"\x00" * 11, bytearray(10), "x" * 10, None])
def test_invalid_random_bytes_are_rejected(random_bytes: object) -> None:
    with pytest.raises(InvalidDocumentUidError):
        DocumentUid.new(  # type: ignore[arg-type]
            timestamp_ms=1,
            random_bytes=random_bytes,
        )


def test_string_representations() -> None:
    uid = DocumentUid(GOLDEN_UID)
    assert str(uid) == GOLDEN_UID
    assert repr(uid) == f"DocumentUid('{GOLDEN_UID}')"


def test_uid_is_immutable() -> None:
    uid = DocumentUid(GOLDEN_UID)
    with pytest.raises(AttributeError):
        uid.value = GOLDEN_UID  # type: ignore[misc]


@settings(max_examples=100, deadline=None)
@given(
    st.integers(min_value=0, max_value=2**48 - 1),
    st.binary(min_size=10, max_size=10),
)
def test_uid_round_trip(timestamp_ms: int, random_bytes: bytes) -> None:
    uid = DocumentUid.new(timestamp_ms=timestamp_ms, random_bytes=random_bytes)
    assert uid.timestamp_ms == timestamp_ms
    assert len(uid.value) == 26
    assert ULID_PATTERN.fullmatch(uid.value)
    assert DocumentUid(uid.value) == uid


# ---------------------------------------------------------------------------
# Independent ULID verification (value NOT generated by this project)
# ---------------------------------------------------------------------------
# Reference: ULID spec (github.com/ulid/spec), Crockford Base32.
# ULID: 01ARZ3NDEKTSV4RRFFQ69G5FAV
# This is a well-known example from the ULID specification.
# Timestamp part: 01ARZ3NDEK -> 1469922850259 ms (2016-07-31T01:54:10.259Z)
# The value is independently verifiable against any ULID decoder.

INDEPENDENT_ULID = "01ARZ3NDEKTSV4RRFFQ69G5FAV"
INDEPENDENT_TIMESTAMP_MS = 1_469_922_850_259
INDEPENDENT_RANDOM_BYTES = bytes.fromhex("d6764c61efb99302bd5b")


def test_independent_ulid_timestamp_extraction() -> None:
    """Verify timestamp extraction against a known ULID from the specification."""
    uid = DocumentUid(INDEPENDENT_ULID)
    assert uid.timestamp_ms == INDEPENDENT_TIMESTAMP_MS


def test_independent_ulid_randomness_extraction() -> None:
    """Verify randomness against the published ULID test vector."""
    uid = DocumentUid(INDEPENDENT_ULID)
    assert uid.random_bytes == INDEPENDENT_RANDOM_BYTES


# ---------------------------------------------------------------------------
# Timestamp and randomness boundary tests
# ---------------------------------------------------------------------------


def test_timestamp_zero() -> None:
    uid = DocumentUid.new(timestamp_ms=0, random_bytes=b"\x00" * 10)
    assert uid.timestamp_ms == 0
    assert uid.value[:10] == "0" * 10


def test_timestamp_maximum() -> None:
    max_ts = 2**48 - 1
    uid = DocumentUid.new(timestamp_ms=max_ts, random_bytes=b"\x00" * 10)
    assert uid.timestamp_ms == max_ts


def test_randomness_all_ones() -> None:
    uid = DocumentUid.new(timestamp_ms=0, random_bytes=b"\xff" * 10)
    assert len(uid.value) == 26
    assert ULID_PATTERN.fullmatch(uid.value)


def test_max_valid_ulid_first_char_is_7() -> None:
    """The first character encodes the high 5 bits of the 48-bit timestamp.
    The maximum allowed first character is '7' (value 7) since the ULID
    fits in 128 bits."""
    uid = DocumentUid("7" + "Z" * 25)
    assert uid.value[0] == "7"


def test_first_char_above_7_is_rejected() -> None:
    """Characters with value > 7 in the first position would overflow 128 bits."""
    with pytest.raises(InvalidDocumentUidError):
        DocumentUid("8" + "0" * 25)
