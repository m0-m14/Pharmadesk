r"""Owner-only offline license key generator for PharmaDesk (OD-25).

Usage examples::

    # 1. Generate a new Ed25519 keypair (saves private seed outside src/)
    .\scripts\dev.ps1 scripts/keygen.py init

    # 2. Show this machine's fingerprint
    .\scripts\dev.ps1 scripts/keygen.py machine-id

    # 3. Issue a machine-bound license key (perpetual or expiring)
    .\scripts\dev.ps1 scripts/keygen.py issue --machine-id PD-XXXX --customer "صيدلية النور"
    .\scripts\dev.ps1 scripts/keygen.py issue --machine-id PD-XXXX --customer "نور" --days 365

    # 4. Verify a license key
    .\scripts\dev.ps1 scripts/keygen.py verify --key PD1...

KEEP ``owner-tools/private-keys/ed25519_private.key`` STRICTLY PRIVATE AND BACKED UP.
NEVER ship it to customers or commit it to git.
"""

from __future__ import annotations

import argparse
import sys
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from pharmadesk.application.license_key import PUBLIC_KEY_HEX  # noqa: E402
from pharmadesk.application.licensing import (  # noqa: E402
    LicensePayload,
    decode_and_verify_license,
    encode_license,
    machine_fingerprint,
)
from pharmadesk.domain.ed25519 import generate_seed, public_key_from_seed  # noqa: E402

DEFAULT_KEY_DIR = ROOT / "owner-tools" / "private-keys"
DEFAULT_SEED_FILE = DEFAULT_KEY_DIR / "ed25519_private.key"
LICENSE_KEY_PY = SRC / "pharmadesk" / "application" / "license_key.py"


def load_private_seed(seed_path: str | Path = DEFAULT_SEED_FILE) -> bytes:
    """Load and validate the owner's 32-byte Ed25519 license seed."""
    path = Path(seed_path)
    if not path.is_file():
        raise FileNotFoundError(f"Private seed not found at {path}. Run 'init' first.")
    raw = path.read_text(encoding="utf-8").strip()
    try:
        seed = bytes.fromhex(raw)
    except ValueError as exc:
        raise ValueError("Private seed must be 64 hex characters.") from exc
    if len(seed) != 32:
        raise ValueError("Private seed must be 32 bytes (64 hex characters).")
    return seed


def issue_license_key(
    seed: bytes,
    *,
    customer: str,
    machine_id: str,
    issued: date | None = None,
    days: int | None = None,
    expires: str | None = None,
    tier: str = "standard",
) -> tuple[str, str | None]:
    """Sign and return ``(key, expires_at)`` using the existing encoder logic."""
    issued_date = issued or date.today()
    expires_at: str | None = None
    if expires:
        expires_at = date.fromisoformat(expires).isoformat()
    elif days is not None:
        if days <= 0:
            raise ValueError("--days must be positive.")
        expires_at = (issued_date + timedelta(days=days)).isoformat()
    key = encode_license(
        seed,
        customer=customer,
        machine_id=machine_id,
        issued_at=issued_date.isoformat(),
        expires_at=expires_at,
        tier=tier,
    )
    return key, expires_at


def verify_license_key(key_text: str, public_key_hex: str = "") -> LicensePayload | None:
    """Verify a license key with the supplied or embedded public key."""
    raw_hex = public_key_hex.strip() or PUBLIC_KEY_HEX.strip()
    if not raw_hex:
        return None
    try:
        public_key = bytes.fromhex(raw_hex)
    except ValueError:
        return None
    if len(public_key) != 32:
        return None
    return decode_and_verify_license(key_text, public_key=public_key)


def _write_public_key_module(public_key_hex: str) -> None:
    content = (
        '"""Embedded Ed25519 public key for offline license verification (OD-25).\n\n'
        "ONLY the public key belongs here.  The matching private seed lives exclusively\n"
        "in the owner's offline ``owner-tools/private-keys/`` folder and must never be\n"
        "bundled into the application or committed to source control.\n"
        '"""\n\n'
        "from __future__ import annotations\n\n"
        f'PUBLIC_KEY_HEX = "{public_key_hex}"\n'
    )
    LICENSE_KEY_PY.write_text(content, encoding="utf-8")


def _cmd_init(args: argparse.Namespace) -> int:
    seed_path = Path(args.seed_file)
    if seed_path.exists() and not args.force:
        print(f"ERROR: Private key already exists at {seed_path}. Pass --force to overwrite.")
        return 1
    seed_path.parent.mkdir(parents=True, exist_ok=True)
    seed = generate_seed()
    pub = public_key_from_seed(seed)
    seed_path.write_text(seed.hex() + "\n", encoding="utf-8")
    pub_hex = pub.hex()
    if args.update_app:
        _write_public_key_module(pub_hex)
    print(f"Private seed saved: {seed_path}")
    print(f"Public key hex:     {pub_hex}")
    if args.update_app:
        print(f"Updated embedded public key in: {LICENSE_KEY_PY}")
    print("IMPORTANT: Back up the private seed offline and NEVER share or ship it.")
    return 0


def _cmd_issue(args: argparse.Namespace) -> int:
    try:
        seed = load_private_seed(args.seed_file)
        key, _expires_at = issue_license_key(
            seed,
            customer=args.customer,
            machine_id=args.machine_id,
            days=args.days,
            expires=args.expires,
            tier=args.tier,
        )
    except (FileNotFoundError, ValueError) as exc:
        print(f"ERROR: {exc}")
        return 1
    print(key)
    return 0


def _cmd_verify(args: argparse.Namespace) -> int:
    if not args.public_key.strip() and not PUBLIC_KEY_HEX.strip():
        print("ERROR: No public key provided or embedded.")
        return 1
    payload = verify_license_key(args.key, args.public_key)
    if payload is None:
        print("INVALID")
        return 1
    expires = payload.expires_at or "perpetual"
    print(
        f"VALID | customer={payload.customer} | machine={payload.machine_id} "
        f"| tier={payload.tier} | issued={payload.issued_at} | expires={expires}"
    )
    return 0


def _cmd_machine_id(_args: argparse.Namespace) -> int:
    print(machine_fingerprint())
    return 0


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="PharmaDesk offline license keygen (OD-25)")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Generate a new Ed25519 keypair")
    p_init.add_argument("--seed-file", default=str(DEFAULT_SEED_FILE))
    p_init.add_argument("--force", action="store_true")
    p_init.add_argument("--update-app", action="store_true")
    p_init.set_defaults(func=_cmd_init)

    p_issue = sub.add_parser("issue", help="Issue a signed machine-bound license key")
    p_issue.add_argument("--seed-file", default=str(DEFAULT_SEED_FILE))
    p_issue.add_argument("--machine-id", required=True)
    p_issue.add_argument("--customer", required=True)
    p_issue.add_argument("--tier", default="standard")
    p_issue.add_argument("--days", type=int, default=None)
    p_issue.add_argument("--expires", default=None, help="ISO date YYYY-MM-DD")
    p_issue.set_defaults(func=_cmd_issue)

    p_verify = sub.add_parser("verify", help="Verify a license key")
    p_verify.add_argument("--key", required=True)
    p_verify.add_argument("--public-key", default="")
    p_verify.set_defaults(func=_cmd_verify)

    p_mid = sub.add_parser("machine-id", help="Show this machine's PharmaDesk fingerprint")
    p_mid.set_defaults(func=_cmd_machine_id)

    args = parser.parse_args()
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
