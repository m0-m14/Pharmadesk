"""Tests for pure-Python RFC 8032 Ed25519 and offline licensing (OD-25)."""

from __future__ import annotations

from datetime import date

import pytest

from pharmadesk.application.errors import ValidationError
from pharmadesk.application.licensing import (
    LicenseService,
    LicenseStatus,
    decode_and_verify_license,
    encode_license,
)
from pharmadesk.domain.clock import FixedClock
from pharmadesk.domain.ed25519 import generate_seed, public_key_from_seed, sign, verify
from pharmadesk.infrastructure.persistence.session import Database


def test_ed25519_rfc8032_test_vector_1() -> None:
    seed = bytes.fromhex("9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60")
    expected_pub = bytes.fromhex("d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a")
    expected_sig = bytes.fromhex(
        "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e06522490155"
        "5fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b"
    )
    assert public_key_from_seed(seed) == expected_pub
    assert sign(seed, b"") == expected_sig
    assert verify(expected_pub, b"", expected_sig) is True
    assert verify(expected_pub, b"x", expected_sig) is False


def test_ed25519_rfc8032_test_vector_2() -> None:
    seed = bytes.fromhex("4ccd089b28ff96da9db6c346ec114e0f5b8a319f35aba624da8cf6ed4fb8a6fb")
    expected_pub = bytes.fromhex("3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c")
    expected_sig = bytes.fromhex(
        "92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da"
        "085ac1e43e15996e458f3613d0f11d8c387b2eaeb4302aeeb00d291612bb0c00"
    )
    assert public_key_from_seed(seed) == expected_pub
    assert sign(seed, b"\x72") == expected_sig
    assert verify(expected_pub, b"\x72", expected_sig) is True


def test_license_encode_decode_and_tamper_rejection() -> None:
    seed = generate_seed()
    pub = public_key_from_seed(seed)
    other_pub = public_key_from_seed(generate_seed())

    key = encode_license(
        seed,
        customer="صيدلية النور",
        machine_id="PD-1111-2222-3333-4444",
        issued_at="2026-12-01",
        expires_at="2027-12-01",
        tier="pro",
    )
    payload = decode_and_verify_license(key, public_key=pub)
    assert payload is not None
    assert payload.customer == "صيدلية النور"
    assert payload.machine_id == "PD-1111-2222-3333-4444"
    assert payload.tier == "pro"
    assert payload.expires_at == "2027-12-01"

    assert decode_and_verify_license(key, public_key=other_pub) is None
    tampered = key[:-10] + ("A" if key[-10] != "A" else "B") + key[-9:]
    assert tampered != key
    assert decode_and_verify_license(tampered, public_key=pub) is None
    assert decode_and_verify_license("invalid-key", public_key=pub) is None


def test_license_service_trial_expiry_and_activation() -> None:
    seed = generate_seed()
    pub = public_key_from_seed(seed)
    clock = FixedClock(date(2026, 12, 1))
    db = Database(":memory:", clock=clock)
    db.create_schema()
    try:
        svc = LicenseService(
            db,
            clock,
            public_key=pub,
            machine_id="PD-AAAA-BBBB-CCCC-DDDD",
            trial_days=14,
        )
        trial = svc.status()
        assert trial.status is LicenseStatus.TRIAL
        assert trial.is_allowed is True
        assert trial.days_remaining == 14

        # Day 15: trial expires.
        clock.advance(14)
        expired = svc.status()
        assert expired.status is LicenseStatus.EXPIRED
        assert expired.is_allowed is False

        # Wrong machine key rejected.
        wrong_key = encode_license(
            seed,
            customer="صيدلية أخرى",
            machine_id="PD-0000-0000-0000-0000",
            issued_at="2026-12-15",
        )
        with pytest.raises(ValidationError):
            svc.activate(wrong_key)

        # Valid perpetual key activates cleanly.
        valid_key = encode_license(
            seed,
            customer="صيدلية الشفاء",
            machine_id="PD-AAAA-BBBB-CCCC-DDDD",
            issued_at="2026-12-15",
            expires_at=None,
        )
        state = svc.activate(valid_key)
        assert state.status is LicenseStatus.VALID
        assert state.is_allowed is True
        assert state.customer == "صيدلية الشفاء"
        assert svc.status().status is LicenseStatus.VALID
    finally:
        db.close()
