"""Owner-only production tooling for PharmaDesk master-catalogue packages.

This package lives under ``owner-tools/`` (which is ignored by git) and is
never shipped inside the PharmaDesk application.  It reads owner spreadsheets
(``.xlsx`` / ``.csv``), builds snapshot or delta ``.pdcat`` packages signed with
a dedicated Ed25519 catalogue key, and updates the static ``manifest.json``
consumed by ``GET /v1/catalog/manifest``.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

__all__ = ["ROOT"]
