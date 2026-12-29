"""Pure tests for the signed application-update manifest and keyring."""

from __future__ import annotations

import json

import pytest
from tests.support import (
    UPDATE_KEY_ID,
    UPDATE_PUBLIC_KEY,
    UPDATE_SEED,
    update_keyring,
    update_manifest_bytes,
)

from pharmadesk.application.catalog_keys import CATALOG_PUBLIC_KEYS
from pharmadesk.application.license_key import PUBLIC_KEY_HEX as LICENSE_PUBLIC_KEY
from pharmadesk.application.update_keys import (
    ENV_UPDATE_PUBLIC_KEYS,
    UPDATE_PUBLIC_KEYS,
    UpdateKeyError,
    UpdateKeyring,
    parse_update_public_keys,
)
from pharmadesk.application.update_package import (
    AppUpdateVerificationError,
    sign_manifest,
    verify_manifest_bytes,
)
from pharmadesk.domain import ed25519
from pharmadesk.domain.app_update import (
    MAX_RELEASE_NOTES_LENGTH,
    MAX_UPDATE_FILE_BYTES,
    REQUIRED_UPDATE_EXECUTABLES,
    UPDATE_FORMAT,
    AppUpdateError,
    AppUpdateManifest,
    UpdateFileEntry,
    app_update_signing_message,
    build_manifest_envelope,
    canonical_json_bytes,
    canonical_json_text,
    compare_versions,
    forbidden_update_path_reason,
    load_manifest_envelope,
    manifest_to_payload,
    parse_manifest_payload,
    parse_version,
    validate_manifest_file_set,
    validate_release_date,
    validate_release_notes,
    validate_update_path,
    validate_update_relative_path,
    validate_version,
)


def _entries(*paths: str) -> tuple[UpdateFileEntry, ...]:
    return tuple(
        UpdateFileEntry(
            path=path,
            sha256="a" * 64,
            size=1,
        )
        for path in paths
    )


def _payload(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "schema_version": 1,
        "version": "0.2.0",
        "release_date": "2026-12-29",
        "release_notes": "ملاحظات",
        "files": [
            {"path": "PharmaDesk.exe", "sha256": "a" * 64, "size": 10},
            {"path": "PharmaDeskUpdater.exe", "sha256": "b" * 64, "size": 20},
        ],
    }
    base.update(overrides)
    return base


# ----------------------------------------------------------------- canonical JSON
def test_canonical_json_is_sorted_compact_and_preserves_arabic() -> None:
    text = canonical_json_text({"b": 1, "a": "تحديث", "nested": {"y": 2, "x": 3}})
    assert text == '{"a":"تحديث","b":1,"nested":{"x":3,"y":2}}'
    assert canonical_json_bytes({"a": 1}) == b'{"a":1}'


def test_signing_message_covers_format_key_id_and_payload() -> None:
    payload = {"v": 1}
    message = app_update_signing_message(UPDATE_FORMAT, UPDATE_KEY_ID, payload)
    assert message == (
        b'{"format":"pharmadesk.app_update.manifest/1","key_id":"update-2026",'
        b'"payload":{"v":1}}'
    )


# ------------------------------------------------------------------ version rules
@pytest.mark.parametrize(
    ("left", "right", "expected"),
    [
        ("0.1.0", "0.1.0", 0),
        ("0.1.0.0", "0.1.0", 0),
        ("0.2.0", "0.1.9", 1),
        ("0.1.0", "0.2.0", -1),
        ("1.0.0", "0.9.99", 1),
        ("0.1.0.1", "0.1.0", 1),
    ],
)
def test_compare_versions(left: str, right: str, expected: int) -> None:
    assert compare_versions(left, right) == expected


def test_parse_version_padding_and_validation() -> None:
    assert parse_version("0.1.0") == (0, 1, 0, 0)
    assert parse_version(" 2.3.4.5 ") == (2, 3, 4, 5)
    for bad in ("", "1", "0.1", "v0.1.0", "0.01.0", "0.1.0-beta", "0.1.0 ", "1.2.3.4.5"):
        if bad == "0.1.0 ":
            assert validate_version(bad) == "0.1.0"
            continue
        with pytest.raises(AppUpdateError):
            validate_version(bad)
    with pytest.raises(AppUpdateError):
        validate_version(123)  # type: ignore[arg-type]
    with pytest.raises(AppUpdateError):
        validate_version("1.0.0" * 20)


def test_release_date_and_notes_validation() -> None:
    assert validate_release_date(" 2026-12-29 ") == "2026-12-29"
    for bad in ("2026-13-01", "2026/12/29", "29-12-2026", "2026-12-29x", 20261229):
        with pytest.raises(AppUpdateError):
            validate_release_date(bad)
    assert validate_release_notes(None) == ""
    assert validate_release_notes(" سطر1\r\nسطر2 ").endswith("سطر1\nسطر2")
    with pytest.raises(AppUpdateError):
        validate_release_notes("x" * (MAX_RELEASE_NOTES_LENGTH + 1))
    with pytest.raises(AppUpdateError):
        validate_release_notes("bad\x00char")
    with pytest.raises(AppUpdateError):
        validate_release_notes(123)


# --------------------------------------------------------------------- path rules
@pytest.mark.parametrize(
    "path",
    [
        "PharmaDesk.exe",
        "PharmaDeskUpdater.exe",
        "_internal/PySide6/qt.conf",
        "_internal/PySide6/Qt/qml/QtQuick/Controls/Settings/qmldir",
        "dir with space/file name.txt",
    ],
)
def test_safe_relative_paths_are_accepted(path: str) -> None:
    assert validate_update_relative_path(path) == path


@pytest.mark.parametrize(
    "path",
    [
        "",
        " leading",
        "trailing ",
        "a\\b.exe",
        "/abs.exe",
        "dir/",
        "a//b",
        "C:/x.exe",
        "a/../b.exe",
        "a/./b.exe",
        "con.txt",
        "NUL",
        "COM1.log",
        "lpt9",
        "aux",
        "bad<name.txt",
        'bad"name.txt',
        "bad|name.txt",
        "bad?name.txt",
        "bad*name.txt",
        "trailing.",
        "a/" + "x" * 400,
    ],
)
def test_unsafe_relative_paths_are_rejected(path: str) -> None:
    with pytest.raises(AppUpdateError):
        validate_update_relative_path(path)
    with pytest.raises(AppUpdateError):
        validate_update_relative_path(123)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "path",
    [
        "ProgramData/PharmaDesk/data/pharmadesk.db",
        "foo/programdata/anything.txt",
        "data/file.txt",
        "logs/app.txt",
        "backups/old.db",
        "exports/report.txt",
        "cache/x.bin",
        "tmp/x.tmp",
        "rollback/PharmaDesk.exe",
        "pharmadesk.db",
        "pharmadesk.db-wal",
        "pharmadesk.db-shm",
        "something.sqlite",
        "something.sqlite3",
        "backup.pdbk",
        "backup.pdbk.zip",
        "settings.json",
        "local-settings.json",
        "pharmadesk-settings.json",
        "app.log",
        "app.ini",
        "secrets.env",
        "private.key",
        "cert.pfx",
        "cert.p12",
        ".acl-v1",
        "sub/.acl-v2",
    ],
)
def test_data_and_local_settings_paths_are_forbidden(path: str) -> None:
    assert forbidden_update_path_reason(path) is not None
    with pytest.raises(AppUpdateError):
        validate_update_path(path)


def test_required_executables_and_path_rules_work_for_business_paths() -> None:
    assert REQUIRED_UPDATE_EXECUTABLES == ("PharmaDesk.exe", "PharmaDeskUpdater.exe")
    for path in (
        "PharmaDesk.exe",
        "PharmaDeskUpdater.exe",
        "_internal/app.dll",
        "QML/Settings/Page.qml",
        "_internal/PySide6/qt.conf",
    ):
        assert forbidden_update_path_reason(path) is None
        assert validate_update_path(path) == path


def test_manifest_requires_both_root_executables() -> None:
    ok = validate_manifest_file_set(_entries("PharmaDesk.exe", "PharmaDeskUpdater.exe"))
    assert len(ok) == 2
    with pytest.raises(AppUpdateError, match=r"PharmaDeskUpdater\.exe"):
        validate_manifest_file_set(_entries("PharmaDesk.exe", "sub/PharmaDeskUpdater.exe"))
    with pytest.raises(AppUpdateError, match=r"PharmaDesk\.exe"):
        validate_manifest_file_set(_entries("PharmaDeskUpdater.exe"))
    # Case-insensitive uniqueness and parent/child conflicts.
    with pytest.raises(AppUpdateError):
        validate_manifest_file_set(
            _entries("PharmaDesk.exe", "pharmadesk.exe", "PharmaDeskUpdater.exe")
        )
    with pytest.raises(AppUpdateError):
        validate_manifest_file_set(
            _entries("PharmaDesk.exe", "PharmaDeskUpdater.exe", "a", "a/b")
        )
    with pytest.raises(AppUpdateError):
        validate_manifest_file_set(
            _entries("PharmaDesk.exe", "PharmaDeskUpdater.exe", "a/b", "a")
        )


# -------------------------------------------------------------- manifest parsing
def test_valid_manifest_parses_and_serializes_sorted() -> None:
    manifest = parse_manifest_payload(_payload())
    assert manifest.version == "0.2.0"
    assert manifest.total_bytes == 30
    assert [entry.path for entry in manifest.files] == [
        "PharmaDesk.exe",
        "PharmaDeskUpdater.exe",
    ]
    payload = manifest_to_payload(manifest)
    assert payload["schema_version"] == 1
    assert payload["files"][0]["path"] == "PharmaDesk.exe"


@pytest.mark.parametrize(
    ("overrides", "match"),
    [
        ({"schema_version": 2}, "غير مدعوم"),
        ({"schema_version": True}, "صحيح"),
        ({"version": "bad"}, "إصدار"),
        ({"release_date": "bad"}, "تاريخ"),
        ({"release_notes": 12}, "ملاحظات"),
        ({"files": "x"}, "قائمة"),
        ({"files": []}, "ملف واحد"),
        ({"files": [{"path": "PharmaDesk.exe"}]}, "مفقودة"),
        (
            {
                "files": [
                    {"path": "PharmaDesk.exe", "sha256": "a" * 64, "size": 1},
                    {"path": "PharmaDesk.exe", "sha256": "a" * 64, "size": 1},
                    {"path": "PharmaDeskUpdater.exe", "sha256": "a" * 64, "size": 1},
                ]
            },
            "مكرر",
        ),
        (
            {
                "files": [
                    {"path": "PharmaDesk.exe", "sha256": "zz", "size": 1},
                    {"path": "PharmaDeskUpdater.exe", "sha256": "a" * 64, "size": 1},
                ]
            },
            "SHA-256",
        ),
        (
            {
                "files": [
                    {"path": "PharmaDesk.exe", "sha256": "a" * 64, "size": -1},
                    {"path": "PharmaDeskUpdater.exe", "sha256": "a" * 64, "size": 1},
                ]
            },
            "سالب",
        ),
        (
            {
                "files": [
                    {"path": "PharmaDesk.exe", "sha256": "a" * 64, "size": True},
                    {"path": "PharmaDeskUpdater.exe", "sha256": "a" * 64, "size": 1},
                ]
            },
            "صحيح",
        ),
        (
            {
                "files": [
                    {
                        "path": "PharmaDesk.exe",
                        "sha256": "a" * 64,
                        "size": MAX_UPDATE_FILE_BYTES + 1,
                    },
                    {"path": "PharmaDeskUpdater.exe", "sha256": "a" * 64, "size": 1},
                ]
            },
            "الحد",
        ),
        (
            {
                "files": [
                    {"path": "PharmaDesk.exe", "sha256": "a" * 64, "size": 1, "x": 1},
                    {"path": "PharmaDeskUpdater.exe", "sha256": "a" * 64, "size": 1},
                ]
            },
            "غير معروفة",
        ),
        ({"extra": 1}, "غير معروفة"),
    ],
)
def test_invalid_manifest_payloads_are_rejected(
    overrides: dict[str, object], match: str
) -> None:
    with pytest.raises(AppUpdateError, match=match):
        parse_manifest_payload(_payload(**overrides))
    with pytest.raises(AppUpdateError):
        parse_manifest_payload("not-object")  # type: ignore[arg-type]


def test_manifest_rejects_forbidden_and_traversal_paths() -> None:
    for path in ("../evil.exe", "data/x.exe", "pharmadesk.db"):
        overrides = {
            "files": [
                {"path": "PharmaDesk.exe", "sha256": "a" * 64, "size": 1},
                {"path": "PharmaDeskUpdater.exe", "sha256": "a" * 64, "size": 1},
                {"path": path, "sha256": "a" * 64, "size": 1},
            ]
        }
        with pytest.raises(AppUpdateError):
            parse_manifest_payload(_payload(**overrides))


def test_manifest_total_size_limit_is_enforced() -> None:
    from pharmadesk.domain import app_update

    huge = MAX_UPDATE_FILE_BYTES
    overrides = {
        "files": [
            {"path": "PharmaDesk.exe", "sha256": "a" * 64, "size": huge},
            {"path": "PharmaDeskUpdater.exe", "sha256": "a" * 64, "size": huge},
            {"path": "extra.bin", "sha256": "a" * 64, "size": huge},
        ]
    }
    assert 2 * huge == app_update.MAX_UPDATE_TOTAL_BYTES
    with pytest.raises(AppUpdateError, match="الإجمالي"):
        parse_manifest_payload(_payload(**overrides))


def test_manifest_to_payload_validates_non_manifest_and_unsupported_version() -> None:
    with pytest.raises(AppUpdateError):
        manifest_to_payload("nope")  # type: ignore[arg-type]
    manifest = AppUpdateManifest(
        version="0.2.0",
        release_date="2026-12-29",
        release_notes="",
        files=_entries("PharmaDesk.exe", "PharmaDeskUpdater.exe"),
        schema_version=2,
    )
    with pytest.raises(AppUpdateError, match="غير مدعوم"):
        manifest_to_payload(manifest)


# ------------------------------------------------------------- envelope + crypto
def test_envelope_roundtrip_and_duplicate_json_keys_rejected() -> None:
    raw = update_manifest_bytes()
    envelope = load_manifest_envelope(raw)
    assert envelope["format"] == UPDATE_FORMAT
    assert envelope["key_id"] == UPDATE_KEY_ID
    with pytest.raises(AppUpdateError, match="مكرر"):
        load_manifest_envelope('{"format":1,"format":2}')
    with pytest.raises(AppUpdateError, match="JSON"):
        load_manifest_envelope("{not json")
    with pytest.raises(AppUpdateError, match="UTF-8"):
        load_manifest_envelope(b"\xff\xfe")
    with pytest.raises(AppUpdateError, match="غير صالحة"):
        load_manifest_envelope('{"format":NaN}')
    with pytest.raises(AppUpdateError):
        load_manifest_envelope('[]')


def test_envelope_validation_rejects_bad_shapes_and_signatures() -> None:
    base = json.loads(update_manifest_bytes())
    bad_cases: list[dict[str, object]] = [
        {**base, "format": "other"},
        {**base, "key_id": ""},
        {**base, "key_id": 5},
        {**base, "signature": "abc"},
        {**base, "signature": "g" * 128},
        {**base, "signature": 12},
        {**base, "payload": []},
        {**base, "extra": 1},
        {key: value for key, value in base.items() if key != "payload"},
    ]
    for case in bad_cases:
        with pytest.raises(AppUpdateError):
            load_manifest_envelope(json.dumps(case))
    with pytest.raises(AppUpdateError):
        build_manifest_envelope(
            parse_manifest_payload(_payload()), key_id="", signature_hex="a" * 128
        )
    with pytest.raises(AppUpdateError):
        build_manifest_envelope(
            parse_manifest_payload(_payload()), key_id="k", signature_hex="zz"
        )
    with pytest.raises(AppUpdateError):
        load_manifest_envelope("x" * (16 * 1024 * 1024 + 1))
    with pytest.raises(AppUpdateError):
        load_manifest_envelope(123)  # type: ignore[arg-type]


def test_sign_and_verify_manifest_roundtrip_and_tamper_detection() -> None:
    keyring = update_keyring()
    raw = update_manifest_bytes()
    signed = verify_manifest_bytes(raw, keyring)
    assert signed.key_id == UPDATE_KEY_ID
    assert signed.manifest.version == "0.2.0"
    assert signed.signature == json.loads(raw)["signature"]

    # Wrong signature string.
    data = json.loads(raw)
    data["signature"] = "0" * 128
    with pytest.raises(AppUpdateVerificationError, match="غير صالح"):
        verify_manifest_bytes(json.dumps(data), keyring)

    # Payload modified after signing.
    data = json.loads(raw)
    data["payload"]["version"] = "0.9.0"
    with pytest.raises(AppUpdateVerificationError, match="غير صالح"):
        verify_manifest_bytes(json.dumps(data), keyring)

    # Unknown key id.
    with pytest.raises(AppUpdateVerificationError, match="غير معروف"):
        verify_manifest_bytes(raw, UpdateKeyring.empty())

    # Signature from a different seed.
    other = sign_manifest(
        parse_manifest_payload(_payload()),
        key_id=UPDATE_KEY_ID,
        seed=bytes(range(1, 33)),
    )
    with pytest.raises(AppUpdateVerificationError, match="غير صالح"):
        verify_manifest_bytes(other, keyring)

    # Seed length validation.
    manifest = parse_manifest_payload(_payload())
    with pytest.raises(AppUpdateVerificationError):
        sign_manifest(manifest, key_id=UPDATE_KEY_ID, seed=b"short")
    with pytest.raises(AppUpdateVerificationError):
        sign_manifest(manifest, key_id="", seed=UPDATE_SEED)


# -------------------------------------------------------------------- keyring
def test_embedded_update_key_is_separate_from_other_keys() -> None:
    assert UPDATE_PUBLIC_KEYS
    for key_id, public_hex in UPDATE_PUBLIC_KEYS.items():
        assert key_id
        assert len(public_hex) == 64
        assert public_hex not in {LICENSE_PUBLIC_KEY, *CATALOG_PUBLIC_KEYS.values()}
    embedded = UpdateKeyring.from_env({})
    assert embedded.has_key("update-2026")
    assert UPDATE_KEY_ID == "update-2026"
    assert UPDATE_PUBLIC_KEY.hex() != UPDATE_PUBLIC_KEYS["update-2026"]


def test_update_keyring_parses_json_and_list_and_merges_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hex_key = UPDATE_PUBLIC_KEY.hex()
    assert parse_update_public_keys(None) == {}
    assert parse_update_public_keys("") == {}
    json_parsed = parse_update_public_keys(json.dumps({UPDATE_KEY_ID: hex_key}))
    assert json_parsed == {UPDATE_KEY_ID: UPDATE_PUBLIC_KEY}
    list_parsed = parse_update_public_keys(f"k1={hex_key}; k2 = {hex_key}\n")
    assert list_parsed == {"k1": UPDATE_PUBLIC_KEY, "k2": UPDATE_PUBLIC_KEY}

    monkeypatch.setenv(
        ENV_UPDATE_PUBLIC_KEYS,
        json.dumps({UPDATE_KEY_ID: ed25519.public_key_from_seed(b"x" * 32).hex()}),
    )
    from_env = UpdateKeyring.from_env()
    assert from_env.has_key(UPDATE_KEY_ID)
    assert from_env.public_key(UPDATE_KEY_ID) != UPDATE_PUBLIC_KEY
    assert from_env.key_ids == (UPDATE_KEY_ID,)

    empty = UpdateKeyring.empty()
    assert not empty
    assert len(empty) == 0
    assert empty.verify(UPDATE_KEY_ID, b"m", b"s" * 64) is False
    ring = update_keyring({"second": UPDATE_PUBLIC_KEY})
    assert len(ring) == 2
    assert ring.verify(UPDATE_KEY_ID, b"msg", ed25519.sign(UPDATE_SEED, b"msg"))
    assert ring.public_key("missing") is None
    assert not ring.verify("missing", b"msg", b"s" * 64)


@pytest.mark.parametrize(
    "raw",
    [
        "{not-json",
        "[]",
        "no-equals-sign",
        f"a={UPDATE_PUBLIC_KEY.hex()},a={UPDATE_PUBLIC_KEY.hex()}",
        f'{{"a":"{UPDATE_PUBLIC_KEY.hex()}","a":"{UPDATE_PUBLIC_KEY.hex()}"}}',
        "a=abcd",
        "a=" + "z" * 64,
        "=" + UPDATE_PUBLIC_KEY.hex(),
        "bad id=" + UPDATE_PUBLIC_KEY.hex(),
        "bad,id=" + UPDATE_PUBLIC_KEY.hex(),
    ],
)
def test_update_keyring_rejects_malformed_environment(raw: str) -> None:
    with pytest.raises(UpdateKeyError):
        parse_update_public_keys(raw)
    with pytest.raises(UpdateKeyError):
        UpdateKeyring.from_raw(raw)


def test_update_keyring_rejects_licence_and_catalogue_key_reuse() -> None:
    for forbidden in (LICENSE_PUBLIC_KEY, *CATALOG_PUBLIC_KEYS.values()):
        with pytest.raises(UpdateKeyError, match="إعادة استخدام"):
            UpdateKeyring.from_mapping({"legacy": forbidden})
        with pytest.raises(UpdateKeyError, match="إعادة استخدام"):
            UpdateKeyring.from_mapping({"legacy": bytes.fromhex(forbidden)})
        with pytest.raises(UpdateKeyError, match="إعادة استخدام"):
            parse_update_public_keys(f"legacy={forbidden}")
    with pytest.raises(UpdateKeyError):
        UpdateKeyring.from_mapping({"k": bytes(31)})
    with pytest.raises(UpdateKeyError):
        UpdateKeyring.from_mapping({"": UPDATE_PUBLIC_KEY.hex()})
    with pytest.raises(UpdateKeyError):
        UpdateKeyring.from_mapping({"k": 12})  # type: ignore[dict-item]


def test_update_key_error_is_validation_error() -> None:
    from pharmadesk.application.errors import ValidationError

    assert issubclass(UpdateKeyError, ValidationError)
