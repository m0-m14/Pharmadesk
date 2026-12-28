"""Command-line interface for the owner catalogue builder.

Examples::

    python owner-tools/catalog_builder/cli.py keygen --key-id catalog-2026

    python owner-tools/catalog_builder/cli.py build \
        --input catalog.xlsx --kind snapshot \
        --output dist/catalog/packages/catalog-0001.pdcat

    python owner-tools/catalog_builder/cli.py build \
        --input catalog-v2.xlsx --kind delta \
        --base dist/catalog/packages/catalog-0001.pdcat \
        --output dist/catalog/packages/catalog-0002.pdcat
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

if __package__ in (None, ""):
    _OWNER_TOOLS = Path(__file__).resolve().parents[1]
    if str(_OWNER_TOOLS) not in sys.path:
        sys.path.insert(0, str(_OWNER_TOOLS))

from catalog_builder.builder import DEFAULT_URL_PREFIX, build_catalog
from catalog_builder.errors import CatalogBuilderError
from catalog_builder.keygen import (
    DEFAULT_CATALOG_SEED_FILE,
    DEFAULT_KEY_ID,
    format_public_key_lines,
    generate_catalog_key,
    load_catalog_seed,
)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="catalog_builder",
        description=(
            "PharmaDesk owner tool: generate catalogue signing keys, build signed "
            ".pdcat snapshot/delta packages and update manifest.json."
        ),
    )
    sub = parser.add_subparsers(dest="command", required=True)

    keygen = sub.add_parser(
        "keygen", help="Generate a dedicated Ed25519 catalogue keypair"
    )
    keygen.add_argument(
        "--key-id", default=DEFAULT_KEY_ID, help="Key identifier used in CATALOG_PUBLIC_KEYS"
    )
    keygen.add_argument(
        "--output",
        "--seed-file",
        dest="output",
        default=str(DEFAULT_CATALOG_SEED_FILE),
        help="Private seed file (default: owner-tools/private-keys/catalog_ed25519_private.key)",
    )
    keygen.add_argument(
        "--force",
        action="store_true",
        help="Overwrite an existing catalogue private key file",
    )
    keygen.set_defaults(func=_cmd_keygen)

    build = sub.add_parser(
        "build", help="Build and sign a snapshot or delta .pdcat package"
    )
    build.add_argument("input_path", nargs="?", help="Input .xlsx or .csv file")
    build.add_argument("--input", dest="input_option", help="Input .xlsx or .csv file")
    build.add_argument(
        "--kind",
        choices=("snapshot", "delta"),
        default="snapshot",
        help="snapshot = full catalogue; delta = changed drugs compared with --base",
    )
    build.add_argument(
        "--base", default=None, help="Previous verified snapshot .pdcat for delta mode"
    )
    build.add_argument(
        "--output",
        "--out",
        dest="output",
        required=True,
        help="Output .pdcat file path",
    )
    build.add_argument(
        "--manifest",
        default=None,
        help="manifest.json path (default: manifest.json next to --output)",
    )
    build.add_argument(
        "--key-file",
        "--seed-file",
        dest="key_file",
        default=str(DEFAULT_CATALOG_SEED_FILE),
        help="Catalogue private seed file",
    )
    build.add_argument(
        "--key-id",
        default=DEFAULT_KEY_ID,
        help="Key identifier embedded in the signed package",
    )
    build.add_argument(
        "--sequence",
        type=int,
        default=None,
        help="Explicit sequence (snapshot default 1; delta must equal base + 1)",
    )
    build.add_argument(
        "--package-id",
        default=None,
        help="Explicit package identifier (default: catalog-<sequence padded to 4>)",
    )
    build.add_argument(
        "--created-at",
        default=None,
        help="Explicit ISO-8601 UTC creation timestamp (default: now)",
    )
    build.add_argument(
        "--sheet", default=None, help="Worksheet name for .xlsx input (default: first sheet)"
    )
    build.add_argument(
        "--package-url",
        default=None,
        help="Exact package URL written into manifest.json",
    )
    build.add_argument(
        "--url-prefix",
        default=DEFAULT_URL_PREFIX,
        help="URL prefix combined with the output filename when --package-url is omitted",
    )
    build.add_argument(
        "--replace-manifest-entry",
        action="store_true",
        help="Allow replacing an existing manifest entry with the same sequence",
    )
    build.add_argument(
        "--base-public-key",
        default=None,
        help="64-hex public key for verifying a base package signed with another key",
    )
    build.set_defaults(func=_cmd_build)
    return parser


def _cmd_keygen(args: argparse.Namespace) -> int:
    generated = generate_catalog_key(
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
    input_value = args.input_option or args.input_path
    if not input_value:
        raise CatalogBuilderError("ملف الإدخال مطلوب: --input <catalog.xlsx|catalog.csv>")
    seed = load_catalog_seed(args.key_file)
    result = build_catalog(
        input_value,
        kind=args.kind,
        key_id=args.key_id,
        seed=seed,
        output_path=args.output,
        base_path=args.base,
        manifest_path=args.manifest,
        sequence=args.sequence,
        package_id=args.package_id,
        created_at=args.created_at,
        sheet=args.sheet,
        package_url=args.package_url,
        url_prefix=args.url_prefix,
        replace_manifest_entry=args.replace_manifest_entry,
        base_public_key=args.base_public_key,
    )
    if not result.written:
        print(
            f"No changes detected against {args.base}. "
            "No package or manifest update was written."
        )
        return 0

    assert result.package is not None
    assert result.package_bytes is not None
    print(f"Kind:              {result.kind}")
    print(f"Package ID:        {result.package_id}")
    print(f"Sequence:          {result.sequence}")
    print(f"Created at:        {result.created_at}")
    if result.kind == "delta":
        print(
            "Drugs in package:  "
            f"{len(result.changed_global_codes)} "
            f"(new: {len(result.added_global_codes)}, "
            f"updated: {len(result.updated_global_codes)})"
        )
        if result.added_global_codes:
            print("New:               " + ", ".join(result.added_global_codes))
        if result.updated_global_codes:
            print("Updated:           " + ", ".join(result.updated_global_codes))
    else:
        print(f"Drugs in package:  {len(result.changed_global_codes)}")
    print(f"Manufacturers:     {len(result.package.manufacturers)}")
    print(f"File:              {result.output_path}")
    print(f"SHA-256:           {result.sha256}")
    print(f"Size (bytes):      {len(result.package_bytes)}")
    print(
        f"Manifest:          {result.manifest_path} "
        f"(latest_sequence={result.manifest_latest_sequence})"
    )
    print()
    print(
        "Next: upload the .pdcat file and manifest.json to the same static HTTPS host "
        "at the paths matching the manifest URL."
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
    except CatalogBuilderError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
