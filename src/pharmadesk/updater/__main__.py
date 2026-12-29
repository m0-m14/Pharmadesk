"""Allow ``python -m pharmadesk.updater`` to run the external update helper."""

from __future__ import annotations

from pharmadesk.updater.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
