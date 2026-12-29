"""Command-line interface for the owner application-update builder.

Examples::

    python owner-tools/update_builder/cli.py keygen --key-id update-2026

    python owner-tools/update_builder/cli.py build \\
        --source .build/pyinstaller/PharmaDesk \\
        --version 0.1.0 \\
        --release-date 2026-12-29 \\
        --release-notes "إصلاحات وتحسينات" \\
        --output dist/updates/PharmaDesk-Update-0.1.0.zip
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from datetime import date
from pathlib import Path

if __package__ in (None, ""):
    _OWNER_TOOLS = Path(__file__).resolve().parents[1]
    if str(_OWNER_TOOLS) not in sys.path:
        sys.path.insert(0, str(_OWNER_TOOLS))

from update_builder.builder import build_update_package
from update_builder.errors import UpdateBuilderError
from update_builder.keygen import (
    DEFAULT_KEY_ID,
    DEFAULT_UPDATE_SEED_FILE,
    ROOT,
    format_public_key_lines,
    generate_update_key,
    load_update_seed,
)

DEFAULT_SOURCE = ROOT / ".build" / "pyinstaller" / "PharmaDesk"


def _default_version() -> str:
    from importlib.metadata import PackageNotFoundError
    from importlib.metadata import version as installed_version

    try:
        return installed_version("pharmadesk")
    except PackageNotFoundError:
        return "0.1.0"


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="update_builder",
        description=(
            "PharmaDesk owner tool: generate application-update signing keys and "
            "build signed ZIP update packages from the PyInstaller application folder."
        ),
    )
    sub = parser.add_subparsers(dest="command", required=True)

    keygen = sub.add_parser("keygen", help="Generate a dedicated Ed25519 update keypair")
    keygen.add_argument(
        "--key-id",
        default=DEFAULT_KEY_ID,
        help="Key identifier used in PHARMADESK_UPDATE_PUBLIC_KEYS",
    )
    keygen.add_argument(
        "--output",
        "--seed-file",
        dest="output",
        default=str(DEFAULT_UPDATE_SEED_FILE),
        help=(
            "Private seed file (default: owner-tools/private-keys/update_ed25519_private.key)"
        ),
    )
    keygen.add_argument(
        "--force",
        action="store_true",
        help="Overwrite an existing update private key file",
    )
    keygen.set_defaults(func=_cmd_keygen)

    build = sub.add_parser("build", help="Build and sign a PharmaDesk update ZIP package")
    build.add_argument(
        "--source",
        default=str(DEFAULT_SOURCE),
        help="Built application folder (default: .build/pyinstaller/PharmaDesk)",
    )
    build.add_argument(
        "--version",
        default=_default_version(),
        help="Application version written into the signed manifest (e.g. 0.1.0)",
    )
    build.add_argument(
        "--release-date",
        default=date.today().isoformat(),
        help="Release date in YYYY-MM-DD format (default: today)",
    )
    build.add_argument(
        "--release-notes",
        default="",
        help="Release notes shown to the user before confirmation",
    )
    build.add_argument(
        "--output",
        "--out",
        dest="output",
        default=None,
        help="Output ZIP path (default: dist/updates/PharmaDesk-Update-<version>.zip)",
    )
    build.add_argument(
        "--key-file",
        "--seed-file",
        dest="key_file",
        default=str(DEFAULT_UPDATE_SEED_FILE),
        help="Update private seed file",
    )
    build.add_argument(
        "--key-id",
        default=DEFAULT_KEY_ID,
        help="Key identifier embedded in the signed manifest",
    )
    build.set_defaults(func=_cmd_build)
    return parser


def _cmd_keygen(args: argparse.Namespace) -> int:
    generated = generate_update_key(
        key_id=args.key_id,
        output_path=args.output,
        force=args.force,
    )
    print(f"Private seed saved: {generated.seed_path}")
    print(f"Key ID:            {generated.key_id}")
    print(f"Public key hex:    {generated.public_key_hex}")
    print()
    print(format_public_key_lines(generated.key_id, generated.public_key_hex), end="")
    print()
    print(
        "IMPORTANT: keep the private seed offline and backed up; never ship or commit it."
    )
    return 0


def _cmd_build(args: argparse.Namespace) -> int:
    seed = load_update_seed(args.key_file)
    output = args.output
    if output is None:
        output = str(ROOT / "dist" / "updates" / f"PharmaDesk-Update-{args.version}.zip")
    result = build_update_package(
        args.source,
        version=args.version,
        release_date=args.release_date,
        release_notes=args.release_notes,
        key_id=args.key_id,
        seed=seed,
        output_path=output,
    )
    print(f"Version:           {result.version}")
    print(f"Release date:      {result.release_date}")
    print(f"Files:             {result.file_count}")
    print(f"Uncompressed size: {result.total_bytes}")
    print(f"Package:           {result.output_path}")
    print(f"Package size:      {result.package_size}")
    print(f"Package SHA-256:   {result.package_sha256}")
    print(f"Manifest SHA-256:  {result.manifest_sha256}")
    print(f"Key ID:            {result.key_id}")
    print()
    print(
        "Next: send only this ZIP file to the pharmacy (for example via WhatsApp). "
        "It contains no ProgramData, database or local settings files."
    )
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except UpdateBuilderError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
