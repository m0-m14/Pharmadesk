"""External application-update helper package.

The updater helper is intentionally independent from Qt and the application
database: it waits for the running ``PharmaDesk.exe`` to exit, verifies the
signed update ZIP, replaces application files with an automatic rollback copy
and launches the new version with a startup handshake.
"""

from __future__ import annotations
