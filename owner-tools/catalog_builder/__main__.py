"""Allow ``python -m catalog_builder`` when ``owner-tools`` is on sys.path."""

from __future__ import annotations

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
