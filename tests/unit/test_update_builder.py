"""Tests for the owner-side signed application-update builder."""

from __future__ import annotations

import hashlib
import json
import zipfile
from pathlib import Path

import pytest
from tests.support import UPDATE_PUBLIC_KEY, UPDATE_SEED, update_keyring
from update_builder.builder import build_update_package
from update_builder.cli import main as cli_main
from update_builder.errors import UpdateBuilderError
from update_builder.keygen import (
    CATALOG_SEED_FILE,
    DEFAULT_KEY_ID,
    LICENSE_SEED_FILE,
    format_public_key_lines,
    generate_update_key,
    load_update_seed,
    public_key_hex_from_seed,
    validate_key_id,
)

from pharmadesk.application.update_package import (
    AppUpdateVerificationError,
    verify_update_package,
)
from pharmadesk.domain.app_update import (
    UPDATE_FORMAT,
    UPDATE_MANIFEST_NAME,
    AppUpdateError,
)


def _source(tmp_path: Path, name: str = "source") -> Path:
    source = tmp_path / name
    (source / "_internal" / "sub").mkdir(parents=True)
    (source / "PharmaDesk.exe").write_bytes(b"MZ app")
    (source / "PharmaDeskUpdater.exe").write_bytes(b"MZ updater")
    (source / "_internal" / "lib.dll").write_bytes(b"library bytes")
    (source / "_internal" / "sub" / "data.txt").write_bytes("بيانات".encode())
    return source


def _key_file(tmp_path: Path, seed: bytes = UPDATE_SEED) -> Path:
    key = tmp_path / "update_private.key"
    key.write_text(seed.hex() + "\n", encoding="utf-8")
    return key


# ------------------------------------------------------------------ happy build
def test_build_update_package_creates_verified_zip(tmp_path: Path) -> None:
    source = _source(tmp_path)
    output = tmp_path / "out" / "PharmaDesk-Update-0.2.0.zip"
    result = build_update_package(
        source,
        version="0.2.0",
        release_date="2026-12-29",
        release_notes="  ملاحظات الإصدار  ",
        key_id="update-2026",
        seed=UPDATE_SEED,
        output_path=output,
    )
    assert result.output_path == output
    assert result.version == "0.2.0"
    assert result.release_date == "2026-12-29"
    assert result.release_notes == "ملاحظات الإصدار"
    assert result.file_count == 4
    assert result.total_bytes > 0
    assert result.package_size == output.stat().st_size
    assert result.package_sha256 == hashlib.sha256(output.read_bytes()).hexdigest()
    assert result.key_id == "update-2026"
    assert result.public_key_hex == UPDATE_PUBLIC_KEY.hex()
    assert len(result.manifest_sha256) == 64

    verified = verify_update_package(output, update_keyring())
    assert verified.version == "0.2.0"
    assert verified.manifest.release_notes == "ملاحظات الإصدار"
    assert [entry.path for entry in verified.manifest.files] == [
        "PharmaDesk.exe",
        "PharmaDeskUpdater.exe",
        "_internal/lib.dll",
        "_internal/sub/data.txt",
    ]
    assert not (tmp_path / "out" / f".{output.name}").exists()

    with zipfile.ZipFile(output) as archive:
        names = archive.namelist()
        assert UPDATE_MANIFEST_NAME in names
        assert len(names) == 5
        assert not any(
            name.lower().endswith((".db", ".log", ".ini", ".env")) for name in names
        )
        envelope = json.loads(archive.read(UPDATE_MANIFEST_NAME).decode("utf-8"))
        assert envelope["format"] == UPDATE_FORMAT
        assert envelope["payload"]["files"][0]["path"] == "PharmaDesk.exe"
        # No ProgramData / local data path may appear in the published archive.
        assert not any("programdata" in name.lower() for name in names)
        for entry in verified.manifest.files:
            data = archive.read(entry.path)
            assert hashlib.sha256(data).hexdigest() == entry.sha256
            assert len(data) == entry.size


def test_build_ignores_nothing_and_includes_nested_files(tmp_path: Path) -> None:
    source = _source(tmp_path)
    extra = source / "QML" / "Settings"
    extra.mkdir(parents=True)
    (extra / "Page.qml").write_text("<Item/>", encoding="utf-8")
    output = tmp_path / "pkg.zip"
    result = build_update_package(
        source,
        version="0.1.0",
        release_date="2026-12-29",
        release_notes="",
        key_id=DEFAULT_KEY_ID,
        seed=UPDATE_SEED,
        output_path=output,
    )
    assert result.file_count == 5
    verified = verify_update_package(output, update_keyring())
    assert verified.manifest.file_entry("QML/Settings/Page.qml") is not None


# --------------------------------------------------------------- source refusals
def test_build_refuses_missing_or_empty_source(tmp_path: Path) -> None:
    with pytest.raises(UpdateBuilderError, match="غير موجود"):
        build_update_package(
            tmp_path / "missing",
            version="0.2.0",
            release_date="2026-12-29",
            release_notes="",
            key_id=DEFAULT_KEY_ID,
            seed=UPDATE_SEED,
            output_path=tmp_path / "o.zip",
        )
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(UpdateBuilderError, match="فارغ"):
        build_update_package(
            empty,
            version="0.2.0",
            release_date="2026-12-29",
            release_notes="",
            key_id=DEFAULT_KEY_ID,
            seed=UPDATE_SEED,
            output_path=tmp_path / "o.zip",
        )


def test_build_refuses_missing_required_executables(tmp_path: Path) -> None:
    source = _source(tmp_path)
    (source / "PharmaDeskUpdater.exe").unlink()
    with pytest.raises(UpdateBuilderError, match=r"PharmaDeskUpdater\.exe"):
        build_update_package(
            source,
            version="0.2.0",
            release_date="2026-12-29",
            release_notes="",
            key_id=DEFAULT_KEY_ID,
            seed=UPDATE_SEED,
            output_path=tmp_path / "o.zip",
        )

    source2 = _source(tmp_path, "source2")
    (source2 / "PharmaDesk.exe").unlink()
    with pytest.raises(UpdateBuilderError, match=r"PharmaDesk\.exe"):
        build_update_package(
            source2,
            version="0.2.0",
            release_date="2026-12-29",
            release_notes="",
            key_id=DEFAULT_KEY_ID,
            seed=UPDATE_SEED,
            output_path=tmp_path / "o2.zip",
        )


@pytest.mark.parametrize(
    "relative",
    [
        "data/pharmadesk.db",
        "pharmadesk.db",
        "pharmadesk.db-wal",
        "settings.json",
        "local-settings.json",
        "logs/pharmadesk.log",
        "app.ini",
        "secrets.env",
        "private.key",
        "backup.pdbk",
        "ProgramData/PharmaDesk/x.txt",
        "backups/x.txt",
        "cache/x.bin",
        "tmp/x.txt",
        "exports/x.txt",
        "rollback/x.txt",
        "update-manifest.json",
    ],
)
def test_build_refuses_database_settings_and_programdata_paths(
    tmp_path: Path, relative: str
) -> None:
    source = _source(tmp_path)
    target = source / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"forbidden")
    output = tmp_path / "o.zip"
    with pytest.raises(UpdateBuilderError):
        build_update_package(
            source,
            version="0.2.0",
            release_date="2026-12-29",
            release_notes="",
            key_id=DEFAULT_KEY_ID,
            seed=UPDATE_SEED,
            output_path=output,
        )
    assert not output.exists()


def test_build_refuses_output_inside_source_and_bad_extension(tmp_path: Path) -> None:
    source = _source(tmp_path)
    with pytest.raises(UpdateBuilderError, match="داخل مجلد مصدر"):
        build_update_package(
            source,
            version="0.2.0",
            release_date="2026-12-29",
            release_notes="",
            key_id=DEFAULT_KEY_ID,
            seed=UPDATE_SEED,
            output_path=source / "update.zip",
        )
    with pytest.raises(UpdateBuilderError, match="امتداد"):
        build_update_package(
            source,
            version="0.2.0",
            release_date="2026-12-29",
            release_notes="",
            key_id=DEFAULT_KEY_ID,
            seed=UPDATE_SEED,
            output_path=tmp_path / "update.pdcat",
        )


def test_build_validates_inputs_and_seed(tmp_path: Path) -> None:
    source = _source(tmp_path)
    base = {
        "version": "0.2.0",
        "release_date": "2026-12-29",
        "release_notes": "",
        "key_id": DEFAULT_KEY_ID,
        "seed": UPDATE_SEED,
        "output_path": tmp_path / "out.zip",
    }
    with pytest.raises(UpdateBuilderError, match="بذرة"):
        build_update_package(source, **{**base, "seed": b"short"})
    with pytest.raises(AppUpdateError):
        build_update_package(source, **{**base, "version": "bad"})
    with pytest.raises(AppUpdateError):
        build_update_package(source, **{**base, "release_date": "2026-13-01"})
    with pytest.raises(UpdateBuilderError):
        build_update_package(source, **{**base, "key_id": ""})
    with pytest.raises(AppUpdateError):
        build_update_package(source, **{**base, "release_notes": "x" * 20_001})


# ---------------------------------------------------------------------- keygen
def test_generate_load_and_format_update_key(tmp_path: Path) -> None:
    key_path = tmp_path / "keys" / "update_ed25519_private.key"
    generated = generate_update_key(key_id="update-2026", output_path=key_path)
    assert generated.key_id == "update-2026"
    assert len(generated.seed) == 32
    assert generated.public_key_hex == public_key_hex_from_seed(generated.seed)
    assert generated.seed_path == key_path
    assert key_path.read_text(encoding="utf-8").strip() == generated.seed.hex()
    assert load_update_seed(key_path) == generated.seed

    snippet = format_public_key_lines(generated.key_id, generated.public_key_hex)
    assert f"PHARMADESK_UPDATE_PUBLIC_KEYS=update-2026={generated.public_key_hex}" in snippet
    assert f'{{"update-2026":"{generated.public_key_hex}"}}' in snippet
    assert f'UPDATE_PUBLIC_KEYS = {{"update-2026": "{generated.public_key_hex}"}}' in snippet

    with pytest.raises(UpdateBuilderError, match="موجود"):
        generate_update_key(key_id="update-2026", output_path=key_path)
    forced = generate_update_key(key_id="update-2026", output_path=key_path, force=True)
    assert forced.seed != generated.seed
    assert load_update_seed(key_path) == forced.seed


def test_generate_key_refuses_protected_key_paths_and_bad_key_ids(tmp_path: Path) -> None:
    with pytest.raises(UpdateBuilderError, match="الترخيص"):
        generate_update_key(key_id="update-2026", output_path=LICENSE_SEED_FILE)
    with pytest.raises(UpdateBuilderError, match="دليل الأدوية"):
        generate_update_key(key_id="update-2026", output_path=CATALOG_SEED_FILE)
    for bad in ("", "   ", "a b", "a=b", "a,b", "a;b", "x" * 81):
        with pytest.raises(UpdateBuilderError):
            validate_key_id(bad)
    assert validate_key_id(" update-2026 ") == "update-2026"
    with pytest.raises(UpdateBuilderError):
        public_key_hex_from_seed(b"bad")


def test_load_update_seed_rejects_bad_files(tmp_path: Path) -> None:
    with pytest.raises(UpdateBuilderError, match="تعذر قراءة"):
        load_update_seed(tmp_path / "missing.key")
    short = tmp_path / "short.key"
    short.write_text("abcd", encoding="utf-8")
    with pytest.raises(UpdateBuilderError, match="64"):
        load_update_seed(short)
    non_hex = tmp_path / "nonhex.key"
    non_hex.write_text("z" * 64, encoding="utf-8")
    with pytest.raises(UpdateBuilderError, match="hex"):
        load_update_seed(non_hex)


# ------------------------------------------------------------------------- CLI
def test_cli_keygen_and_build(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    key_path = tmp_path / "update.key"
    code = cli_main(["keygen", "--key-id", "update-2026", "--output", str(key_path)])
    assert code == 0
    output = capsys.readouterr().out
    assert "Private seed saved:" in output
    assert "update-2026" in output
    assert "never ship or commit it" in output
    assert key_path.is_file()

    source = _source(tmp_path)
    package = tmp_path / "pkg" / "PharmaDesk-Update-0.2.0.zip"
    code = cli_main(
        [
            "build",
            "--source",
            str(source),
            "--version",
            "0.2.0",
            "--release-date",
            "2026-12-29",
            "--release-notes",
            "ملاحظات",
            "--output",
            str(package),
            "--key-file",
            str(key_path),
            "--key-id",
            "update-2026",
        ]
    )
    assert code == 0
    output = capsys.readouterr().out
    assert "Version:           0.2.0" in output
    assert "Package SHA-256:" in output
    assert "contains no ProgramData, database or local settings files" in output
    seed = load_update_seed(key_path)
    from pharmadesk.application.update_keys import UpdateKeyring

    verified = verify_update_package(
        package,
        UpdateKeyring.from_mapping({"update-2026": public_key_hex_from_seed(seed)}),
    )
    assert verified.version == "0.2.0"


def test_cli_errors_return_nonzero(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = cli_main(["build", "--source", str(tmp_path / "missing")])
    assert code == 1
    assert "ERROR:" in capsys.readouterr().err

    code = cli_main(
        [
            "keygen",
            "--output",
            str(tmp_path / "a.key"),
        ]
    )
    assert code == 0
    capsys.readouterr()
    code = cli_main(["keygen", "--output", str(tmp_path / "a.key")])
    assert code == 1
    assert "ERROR:" in capsys.readouterr().err


def test_builder_output_is_still_rejected_when_extra_data_is_injected_manually(
    tmp_path: Path,
) -> None:
    source = _source(tmp_path)
    output = tmp_path / "pkg.zip"
    build_update_package(
        source,
        version="0.2.0",
        release_date="2026-12-29",
        release_notes="",
        key_id=DEFAULT_KEY_ID,
        seed=UPDATE_SEED,
        output_path=output,
    )
    # Appending a database file invalidates the archive against the signed manifest.
    with zipfile.ZipFile(output, "a", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("data/pharmadesk.db", b"SQLite format 3")
    with pytest.raises(AppUpdateVerificationError, match="غير مذكورة"):
        verify_update_package(output, update_keyring())
