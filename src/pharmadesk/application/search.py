"""SQL helpers for the Arabic-aware catalogue search.

The stored display text is never rewritten.  Each product also carries a derived
``search_*`` key, folded once by ``fold_search_text`` on write (and backfilled by
the schema migration), so a query only applies ``LIKE`` to a pre-computed column
instead of folding nine characters per row on every keystroke.  This is a search
convenience only; it makes no clinical or therapeutic claim.
"""

from __future__ import annotations

from sqlalchemy import ColumnElement
from sqlalchemy.orm import InstrumentedAttribute


def contains(column: InstrumentedAttribute[str], token: str) -> ColumnElement[bool]:
    """Match one already-folded token anywhere in a derived search key."""
    return column.like(f"%{token}%")


__all__ = ["contains"]
