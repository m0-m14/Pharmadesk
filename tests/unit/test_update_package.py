"""Tests for update ZIP verification, signature checking and safe extraction."""

from __future__ import annotations

import hashlib
import zipfile
from pathlib import Path

import pytest
from tests.support import (
    DEFAULT_UPDATE_FILES,
    UPDATE_KEY_ID,
    signed_update_package,
    update_keyring,
    update_manifest_bytes,
    write_update_zip,
)

from pharmadesk.application.update_keys import UpdateKeyring
from pharmadesk.application.update_package import (
    AppUpdateVerificationError,
    compute_package_sha256,
    extract_verified_package,
    verify_manifest_bytes,
    verify_update_package,
)
from pharmadesk.domain.app_update import UPDATE_MANIFEST_NAME, AppUpdateError


def _mark_zip_entry_encrypted(path: Path, name: str) -> None:
    """Set the ZIP encryption bit on both local and central headers.

    ``zipfile`` clears ``flag_bits`` while writing, so the bit is patched into
    the finished archive to exercise the verifier's encrypted-entry branch.
    """
    data = bytearray(path.read_bytes())
    with zipfile.ZipFile(path) as archive:
        entries = [(info.filename, info.header_offset) for info in archive.infolist()]
    for entry_name, offset in entries:
        if entry_name == name:
            data[offset + 6] |= 0x01
    eocd = data.rfind(b"PK\x05\x06")
    central_offset = int.from_bytes(data[eocd + 16 : eocd + 20], "little")
    central_size = int.from_bytes(data[eocd + 12 : eocd + 16], "little")
    position = central_offset
    end = central_offset + central_size
    while position < end:
        assert data[position : position + 4] == b"PK\x01\x02"
        name_len = int.from_bytes(data[position + 28 : position + 30], "little")
        extra_len = int.from_bytes(data[position + 30 : position + 32], "little")
        comment_len = int.from_bytes(data[position + 32 : position + 34], "little")
        entry_name = data[position + 46 : position + 46 + name_len].decode("utf-8")
        if entry_name == name:
            data[position + 8] |= 0x01
        position += 46 + name_len + extra_len + comment_len
    path.write_bytes(bytes(data))


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# ------------------------------------------------------------------ happy path
def test_valid_package_verifies_and_extracts(tmp_path: Path) -> None:
    package = signed_update_package(tmp_path / "PharmaDesk-Update-0.2.0.zip")
    verified = verify_update_package(package, update_keyring())
    assert verified.version == "0.2.0"
    assert verified.key_id == UPDATE_KEY_ID
    assert verified.manifest.release_date == "2026-12-29"
    assert verified.manifest.release_notes
    assert verified.size_bytes == package.stat().st_size
    assert verified.sha256 == _sha(package)
    assert compute_package_sha256(package) == verified.sha256
    assert verified.manifest_sha256 == hashlib.sha256(
        verified.signed_manifest.envelope_json.encode("utf-8")
    ).hexdigest()
    assert len(verified.manifest.files) == len(DEFAULT_UPDATE_FILES)

    # Expected SHA (uppercase tolerated) verifies.
    again = verify_update_package(
        package, update_keyring(), expected_sha256=verified.sha256.upper()
    )
    assert again.sha256 == verified.sha256

    destination = tmp_path / "extracted"
    extracted = extract_verified_package(package, destination, update_keyring())
    assert extracted.version == "0.2.0"
    assert not (destination / UPDATE_MANIFEST_NAME).exists()
    for relative, content in DEFAULT_UPDATE_FILES.items():
        assert (destination / relative).read_bytes() == content


def test_signed_manifest_verifies_directly() -> None:
    raw = update_manifest_bytes()
    signed = verify_manifest_bytes(raw, update_keyring())
    assert signed.manifest.version == "0.2.0"
    assert signed.payload_json.startswith("{")
    assert b"pharmadesk.app_update.manifest/1" in signed.signing_message


# --------------------------------------------------------------- file-level errors
def test_missing_file_and_non_zip_and_bad_extension(tmp_path: Path) -> None:
    missing = tmp_path / "missing.zip"
    with pytest.raises(AppUpdateVerificationError, match="تعذر قراءة"):
        verify_update_package(missing, update_keyring())

    not_zip = tmp_path / "broken.zip"
    not_zip.write_bytes(b"not a zip at all")
    with pytest.raises(AppUpdateVerificationError, match="ZIP"):
        verify_update_package(not_zip, update_keyring())

    empty = tmp_path / "empty.zip"
    empty.write_bytes(b"")
    with pytest.raises(AppUpdateVerificationError, match="فارغ"):
        verify_update_package(empty, update_keyring())

    wrong_ext = signed_update_package(tmp_path / "update.pdcat")
    with pytest.raises(AppUpdateVerificationError, match="امتداد"):
        verify_update_package(wrong_ext, update_keyring())

    with pytest.raises(AppUpdateVerificationError):
        compute_package_sha256(tmp_path / "nope.zip")


def test_manifest_missing_or_invalid_signature_is_rejected(tmp_path: Path) -> None:
    no_manifest = tmp_path / "no-manifest.zip"
    write_update_zip(no_manifest, list(DEFAULT_UPDATE_FILES.items()))
    with pytest.raises(AppUpdateVerificationError, match="بيان"):
        verify_update_package(no_manifest, update_keyring())

    wrong_sig = tmp_path / "wrong-sig.zip"
    raw = bytearray(update_manifest_bytes())
    # Corrupt one hex character inside the signature value.
    import json

    envelope = json.loads(bytes(raw))
    envelope["signature"] = "0" * 128
    write_update_zip(
        wrong_sig,
        [
            (UPDATE_MANIFEST_NAME, json.dumps(envelope).encode("utf-8")),
            *DEFAULT_UPDATE_FILES.items(),
        ],
    )
    with pytest.raises(AppUpdateVerificationError, match="غير صالح"):
        verify_update_package(wrong_sig, update_keyring())

    unknown_key = signed_update_package(tmp_path / "unknown-key.zip", key_id="update-2099")
    with pytest.raises(AppUpdateVerificationError, match="غير معروف"):
        verify_update_package(unknown_key, update_keyring())

    wrong_keyring = UpdateKeyring.from_mapping(
        {UPDATE_KEY_ID: bytes(range(1, 33))}
    )
    # bytes(range(1,33)) is 32 arbitrary bytes; it may or may not be a valid
    # Ed25519 public key, but verification must fail for this signed package.
    valid_pkg = signed_update_package(tmp_path / "valid.zip")
    with pytest.raises(AppUpdateVerificationError):
        verify_update_package(valid_pkg, wrong_keyring)


def test_manifest_must_be_unique_and_exact_case(tmp_path: Path) -> None:
    duplicate = tmp_path / "duplicate-manifest.zip"
    manifest = update_manifest_bytes()
    write_update_zip(
        duplicate,
        [
            (UPDATE_MANIFEST_NAME, manifest),
            (UPDATE_MANIFEST_NAME, manifest),
            *DEFAULT_UPDATE_FILES.items(),
        ],
    )
    with pytest.raises(AppUpdateVerificationError, match="مكرر"):
        verify_update_package(duplicate, update_keyring())

    wrong_case = tmp_path / "wrong-case.zip"
    write_update_zip(
        wrong_case,
        [("Update-Manifest.json", manifest), *DEFAULT_UPDATE_FILES.items()],
    )
    with pytest.raises(AppUpdateVerificationError, match="بيان"):
        verify_update_package(wrong_case, update_keyring())

    absent = tmp_path / "absent.zip"
    write_update_zip(
        absent,
        [("sub/update-manifest.json", manifest), *DEFAULT_UPDATE_FILES.items()],
    )
    with pytest.raises(AppUpdateVerificationError, match="بيان"):
        verify_update_package(absent, update_keyring())


# -------------------------------------------------------------- ZIP set/security
def test_extra_missing_and_tampered_entries_are_rejected(tmp_path: Path) -> None:
    extra = signed_update_package(
        tmp_path / "extra.zip",
        extra_entries=(("_internal/extra.dll", b"unlisted"),),
    )
    with pytest.raises(AppUpdateVerificationError, match="غير مذكورة"):
        verify_update_package(extra, update_keyring())

    missing = signed_update_package(
        tmp_path / "missing-entry.zip",
        omit=("_internal/app/data.txt",),
    )
    with pytest.raises(AppUpdateVerificationError, match="غير موجودة"):
        verify_update_package(missing, update_keyring())

    original = dict(DEFAULT_UPDATE_FILES)
    manifest = update_manifest_bytes(original)

    tampered_hash = dict(original)
    tampered_hash["_internal/app/data.txt"] = b"X" * len(original["_internal/app/data.txt"])
    assert len(tampered_hash["_internal/app/data.txt"]) == len(original["_internal/app/data.txt"])
    hash_zip = signed_update_package(
        tmp_path / "hash.zip",
        files=tampered_hash,
        manifest_bytes=manifest,
    )
    with pytest.raises(AppUpdateVerificationError, match="SHA-256"):
        verify_update_package(hash_zip, update_keyring())

    tampered_size = dict(original)
    tampered_size["_internal/app/data.txt"] = original["_internal/app/data.txt"] + b"more"
    size_zip = signed_update_package(
        tmp_path / "size.zip",
        files=tampered_size,
        manifest_bytes=manifest,
    )
    with pytest.raises(AppUpdateVerificationError, match="حجم"):
        verify_update_package(size_zip, update_keyring())


def test_duplicate_zip_paths_and_zip_slip_are_rejected(tmp_path: Path) -> None:
    manifest = update_manifest_bytes()
    duplicate_path = tmp_path / "dup.zip"
    write_update_zip(
        duplicate_path,
        [
            (UPDATE_MANIFEST_NAME, manifest),
            *DEFAULT_UPDATE_FILES.items(),
            ("PharmaDesk.exe", b"duplicate"),
        ],
    )
    with pytest.raises(AppUpdateVerificationError, match="مكرر"):
        verify_update_package(duplicate_path, update_keyring())

    traversal = tmp_path / "traversal.zip"
    write_update_zip(
        traversal,
        [(UPDATE_MANIFEST_NAME, manifest), *DEFAULT_UPDATE_FILES.items(), ("../evil.txt", b"x")],
    )
    with pytest.raises(AppUpdateVerificationError):
        verify_update_package(traversal, update_keyring())

    backslash = tmp_path / "backslash.zip"
    write_update_zip(
        backslash,
        [(UPDATE_MANIFEST_NAME, manifest), *DEFAULT_UPDATE_FILES.items(), ("dir\\evil.txt", b"x")],
    )
    with pytest.raises(AppUpdateVerificationError):
        verify_update_package(backslash, update_keyring())


def test_encrypted_symlink_directory_and_unsupported_compression_rejected(
    tmp_path: Path,
) -> None:
    manifest = update_manifest_bytes()
    base: list[tuple[str, bytes]] = [
        (UPDATE_MANIFEST_NAME, manifest),
        *DEFAULT_UPDATE_FILES.items(),
    ]

    # Directory entry.
    directory = tmp_path / "directory.zip"
    with zipfile.ZipFile(directory, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in base:
            archive.writestr(name, data)
        archive.writestr("empty_dir/", b"")
    with pytest.raises(AppUpdateVerificationError, match="مجلد"):
        verify_update_package(directory, update_keyring())

    # Encrypted flag on a manifest-listed entry is rejected before hashing.
    encrypted = tmp_path / "encrypted.zip"
    with zipfile.ZipFile(encrypted, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in base:
            archive.writestr(name, data)
    _mark_zip_entry_encrypted(encrypted, "PharmaDesk.exe")
    with pytest.raises(AppUpdateVerificationError, match="مشفّر"):
        verify_update_package(encrypted, update_keyring())

    # Symlink entry (Unix mode stored in external_attr).
    symlink = tmp_path / "symlink.zip"
    with zipfile.ZipFile(symlink, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in base:
            archive.writestr(name, data)
        info = zipfile.ZipInfo("link.txt")
        info.external_attr = (0o120777 << 16)
        archive.writestr(info, b"target")
    with pytest.raises(AppUpdateVerificationError, match="رابط"):
        verify_update_package(symlink, update_keyring())

    # BZIP2 compression is not in the allowed set.
    bzip2_zip = tmp_path / "bzip2.zip"
    with zipfile.ZipFile(bzip2_zip, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in base:
            archive.writestr(name, data)
        info = zipfile.ZipInfo("compressed.txt")
        info.compress_type = zipfile.ZIP_BZIP2
        archive.writestr(info, b"compressed")
    with pytest.raises(AppUpdateVerificationError, match="ضغط"):
        verify_update_package(bzip2_zip, update_keyring())


def test_manifest_forbidden_entry_rejected_even_if_archive_contains_same_name(
    tmp_path: Path,
) -> None:
    files = {
        **DEFAULT_UPDATE_FILES,
        "data/pharmadesk.db": b"SQLite format 3",
    }
    # Signing itself rejects the forbidden path before an archive exists.
    with pytest.raises(AppUpdateError):
        update_manifest_bytes(files)


# ---------------------------------------------------------------- expected hash
def test_expected_package_sha256_mismatch_and_invalid_value(tmp_path: Path) -> None:
    package = signed_update_package(tmp_path / "valid.zip")
    with pytest.raises(AppUpdateVerificationError, match="لا تطابق"):
        verify_update_package(package, update_keyring(), expected_sha256="0" * 64)
    for bad in ("", "abc", "g" * 64, "a" * 63):
        with pytest.raises(AppUpdateVerificationError, match="غير صالحة"):
            verify_update_package(package, update_keyring(), expected_sha256=bad)


# ------------------------------------------------------------------- extraction
def test_extraction_with_preverified_package_and_mismatches(tmp_path: Path) -> None:
    package = signed_update_package(tmp_path / "valid.zip")
    keyring = update_keyring()
    verified = verify_update_package(package, keyring)

    other = tmp_path / "other.zip"
    other.write_bytes(package.read_bytes())
    with pytest.raises(AppUpdateVerificationError, match="لا يطابق"):
        extract_verified_package(other, tmp_path / "out1", keyring, verified=verified)
    with pytest.raises(AppUpdateVerificationError, match="المتوقعة"):
        extract_verified_package(
            package, tmp_path / "out2", keyring, verified=verified, expected_sha256="0" * 64
        )

    out = tmp_path / "out3"
    extract_verified_package(
        package, out, keyring, expected_sha256=verified.sha256, verified=verified
    )
    assert (out / "PharmaDesk.exe").read_bytes() == DEFAULT_UPDATE_FILES["PharmaDesk.exe"]

    # Existing destination file blocks safe extraction (never overwritten silently).
    with pytest.raises(AppUpdateVerificationError, match="استخراج"):
        extract_verified_package(package, out, keyring)


def test_extraction_rejects_unexpected_archive_entry(tmp_path: Path) -> None:
    package = signed_update_package(tmp_path / "valid.zip")
    keyring = update_keyring()
    verified = verify_update_package(package, keyring)
    # Append an extra entry after verification and pass the pre-verified object.
    with zipfile.ZipFile(package, "a", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("sneaky.txt", b"extra")
    destination = tmp_path / "dest"
    with pytest.raises(AppUpdateVerificationError, match="غير متوقع"):
        extract_verified_package(package, destination, keyring, verified=verified)
    assert not (destination / "sneaky.txt").exists()


def test_corrupted_compressed_stream_fails_verification(tmp_path: Path) -> None:
    package = signed_update_package(tmp_path / "valid.zip")
    data = bytearray(package.read_bytes())
    # Flip a byte in the middle of the compressed payload region.
    data[len(data) // 2] ^= 0xFF
    package.write_bytes(bytes(data))
    with pytest.raises(AppUpdateVerificationError):
        verify_update_package(package, update_keyring())
