"""Select the active environment without any cross-environment fallback."""

from __future__ import annotations

from pharmadesk.bootstrap.paths import WorkspacePaths, is_frozen


def resolve_startup_paths() -> WorkspacePaths:
    """Return the only workspace this process is allowed to use.

    A packaged build always resolves production paths from ``%PROGRAMDATA%``.
    A source checkout uses development paths.  Demo and tests pass their own
    explicit workspace into ``initialize_application`` and never reach here.
    """
    if is_frozen():
        return WorkspacePaths.production()
    return WorkspacePaths.development()


def configure_webengine_cache(paths: WorkspacePaths) -> None:
    """Keep Chromium's cache inside the selected workspace, not AppData.

    Qt WebEngine otherwise writes a profile under the installing user's
    ``%LOCALAPPDATA%``.  This is called after ``QApplication`` exists and before
    any receipt preview is opened.
    """
    try:
        from PySide6.QtWebEngineCore import QWebEngineProfile
    except ImportError:
        return
    cache = paths.cache / "webengine"
    cache.mkdir(parents=True, exist_ok=True)
    profile = QWebEngineProfile.defaultProfile()
    profile.setCachePath(str(cache / "cache"))
    profile.setPersistentStoragePath(str(cache / "storage"))


__all__ = ["configure_webengine_cache", "resolve_startup_paths"]
