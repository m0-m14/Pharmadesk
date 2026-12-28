"""Runtime catalogue keyring and environment parsing tests."""

from __future__ import annotations

import json

import pytest

from pharmadesk.application.catalog_keys import (
    CATALOG_PUBLIC_KEYS,
    ENV_CATALOG_PUBLIC_KEYS,
    CatalogKeyError,
    CatalogKeyring,
    parse_catalog_public_keys,
)
from pharmadesk.application.license_key import PUBLIC_KEY_HEX
from pharmadesk.domain import ed25519

SEED_A = bytes([1]) * 32
SEED_B = bytes([2]) * 32
KEY_A = ed25519.public_key_from_seed(SEED_A)
KEY_B = ed25519.public_key_from_seed(SEED_B)
HEX_A = KEY_A.hex()
HEX_B = KEY_B.hex()


def test_empty_or_missing_env_keeps_embedded_production_keyring() -> None:
    assert parse_catalog_public_keys(None) == {}
    assert parse_catalog_public_keys("") == {}
    assert parse_catalog_public_keys("  \n\t ") == {}

    assert "catalog-2026" in CATALOG_PUBLIC_KEYS
    assert CATALOG_PUBLIC_KEYS["catalog-2026"] != PUBLIC_KEY_HEX.lower()
    keyring = CatalogKeyring.from_env({})
    assert keyring
    assert len(keyring) == len(CATALOG_PUBLIC_KEYS)
    assert keyring.key_ids == tuple(CATALOG_PUBLIC_KEYS)
    for key_id, public_hex in CATALOG_PUBLIC_KEYS.items():
        assert keyring.has_key(key_id) is True
        assert keyring.public_key(key_id) == bytes.fromhex(public_hex)
    assert CatalogKeyring.empty() == CatalogKeyring.from_raw(None)
    assert not CatalogKeyring.empty()


def test_environment_merges_with_embedded_keys_and_can_add_keys() -> None:
    keyring = CatalogKeyring.from_env(
        {ENV_CATALOG_PUBLIC_KEYS: f"catalog-2025={HEX_B}"}
    )
    assert keyring.key_ids == (*tuple(CATALOG_PUBLIC_KEYS), "catalog-2025")
    assert keyring.public_key("catalog-2025") == KEY_B
    for key_id, public_hex in CATALOG_PUBLIC_KEYS.items():
        assert keyring.public_key(key_id) == bytes.fromhex(public_hex)


def test_json_and_list_forms_parse_the_same_keys() -> None:
    as_json = json.dumps({"catalog-2026": HEX_A.upper(), "catalog-2025": HEX_B})
    as_list = f"catalog-2026={HEX_A}; catalog-2025 = {HEX_B}"
    as_lines = f"catalog-2026={HEX_A}\ncatalog-2025={HEX_B}\n"
    expected = {"catalog-2026": KEY_A, "catalog-2025": KEY_B}

    assert parse_catalog_public_keys(as_json) == expected
    assert parse_catalog_public_keys(as_list) == expected
    assert parse_catalog_public_keys(as_lines) == expected

    keyring = CatalogKeyring.from_raw(as_json)
    assert keyring.key_ids == ("catalog-2026", "catalog-2025")
    assert keyring.public_key("catalog-2026") == KEY_A
    assert keyring.public_key("catalog-2025") == KEY_B

    from_env = CatalogKeyring.from_env({ENV_CATALOG_PUBLIC_KEYS: as_list})
    assert from_env.key_ids == ("catalog-2026", "catalog-2025")
    assert bool(from_env) is True


@pytest.mark.parametrize(
    "raw",
    [
        "catalog-2026",
        "{not json",
        "[1, 2]",
        "catalog-2026=",
        "catalog-2026=" + "a" * 63,
        "catalog-2026=" + "a" * 65,
        "catalog-2026=" + "z" * 64,
        "= " + HEX_A,
        "catalog 2026=" + HEX_A,
        "catalog-2026=" + HEX_A + "=" + HEX_B,
        "catalog-2026=" + HEX_A + ",catalog-2026=" + HEX_B,
        json.dumps({"catalog-2026": 123}),
        json.dumps({"catalog-2026": HEX_A[:60]}),
        json.dumps({"": HEX_A}),
        json.dumps({"a=b": HEX_A}),
        json.dumps({"catalog 2026": HEX_A}),
        json.dumps({"x" * 81: HEX_A}),
        '{"catalog-2026": "' + HEX_A + '", "catalog-2026": "' + HEX_B + '"}',
    ],
)
def test_malformed_environment_values_are_rejected(raw: str) -> None:
    with pytest.raises(CatalogKeyError):
        parse_catalog_public_keys(raw)
    with pytest.raises(CatalogKeyError):
        CatalogKeyring.from_env({ENV_CATALOG_PUBLIC_KEYS: raw})


def test_license_key_can_never_be_reused_for_catalogue_packages() -> None:
    assert len(PUBLIC_KEY_HEX) == 64
    for raw in (
        f"catalog-2026={PUBLIC_KEY_HEX}",
        f"catalog-2026={PUBLIC_KEY_HEX.upper()}",
        json.dumps({"catalog-2026": PUBLIC_KEY_HEX}),
    ):
        with pytest.raises(CatalogKeyError):
            parse_catalog_public_keys(raw)
    with pytest.raises(CatalogKeyError):
        CatalogKeyring.from_mapping({"catalog-2026": PUBLIC_KEY_HEX})
    with pytest.raises(CatalogKeyError):
        CatalogKeyring.from_mapping({"catalog-2026": bytes.fromhex(PUBLIC_KEY_HEX)})


def test_mapping_accepts_hex_and_bytes_and_verifies_signatures() -> None:
    keyring = CatalogKeyring.from_mapping({"catalog-a": HEX_A, "catalog-b": KEY_B})
    assert keyring.key_ids == ("catalog-a", "catalog-b")
    assert len(keyring) == 2
    assert keyring.has_key("catalog-a") is True
    assert keyring.public_key("catalog-b") == KEY_B
    assert keyring.public_key("missing") is None

    message = "حمولة موقعة".encode()
    signature_a = ed25519.sign(SEED_A, message)
    signature_b = ed25519.sign(SEED_B, message)
    assert keyring.verify("catalog-a", message, signature_a) is True
    assert keyring.verify("catalog-b", message, signature_b) is True
    assert keyring.verify("catalog-a", message, signature_b) is False
    assert keyring.verify("catalog-a", b"other", signature_a) is False
    assert keyring.verify("unknown", message, signature_a) is False


def test_mapping_rejects_invalid_byte_keys_duplicates_and_bad_ids() -> None:
    with pytest.raises(CatalogKeyError):
        CatalogKeyring.from_mapping({"catalog-a": b"\x01" * 31})
    with pytest.raises(CatalogKeyError):
        CatalogKeyring.from_mapping({"catalog-a": b"\x01" * 33})
    with pytest.raises(CatalogKeyError):
        CatalogKeyring.from_mapping({"catalog-a": 123})  # type: ignore[dict-item]
    with pytest.raises(CatalogKeyError):
        CatalogKeyring.from_mapping({"catalog-a": HEX_A, " catalog-a ": HEX_B})
    with pytest.raises(CatalogKeyError):
        CatalogKeyring.from_mapping({"catalog a": HEX_A})
    with pytest.raises(CatalogKeyError):
        CatalogKeyring.from_mapping({"": HEX_A})
    with pytest.raises(CatalogKeyError):
        CatalogKeyring.from_mapping({"x" * 81: HEX_A})
