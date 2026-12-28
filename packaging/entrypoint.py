"""GUI entry point used only by the packaged Windows build."""

from __future__ import annotations

import sys

from pharmadesk.__main__ import main

if __name__ == "__main__":
    if getattr(sys, "frozen", False):
        import multiprocessing

        multiprocessing.freeze_support()
    raise SystemExit(main())
