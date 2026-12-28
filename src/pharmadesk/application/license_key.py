"""Embedded Ed25519 public key for offline license verification (OD-25).

ONLY the public key belongs here.  The matching private seed lives exclusively
in the owner's offline ``owner-tools/private-keys/`` folder and must never be
bundled into the application or committed to source control.
"""

from __future__ import annotations

PUBLIC_KEY_HEX = "eef96ff0e25a90ca8e166398660e3abb0f2151ba8d8d14059d6c913eb2bb0aa9"
