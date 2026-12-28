"""Development startup sequence and application wiring."""

from __future__ import annotations

from dataclasses import dataclass

from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.bootstrap.interpreter_guard import validate_runtime
from pharmadesk.bootstrap.logging_setup import configure_logging
from pharmadesk.bootstrap.paths import WorkspacePaths, configure_environment
from pharmadesk.bootstrap.runtime import resolve_startup_paths
from pharmadesk.bootstrap.windows_acl import AclError
from pharmadesk.infrastructure.persistence.session import SchemaCompatibilityError


@dataclass(frozen=True, slots=True)
class DevelopmentContext:
    """Resolved runtime context for a development session."""

    paths: WorkspacePaths


def start_development() -> DevelopmentContext:
    """Validate the interpreter, prepare workspace roots and configure logging."""
    validate_runtime()
    paths = WorkspacePaths.development()
    paths.ensure_directories()
    configure_environment(paths)
    logger = configure_logging(paths.logs)
    logger.info("PharmaDesk skeleton started; root=%s", paths.root)
    return DevelopmentContext(paths=paths)


def _verify_production_runtime(workspace: WorkspacePaths, container: AppContainer) -> None:
    """Confirm the first-run home is usable without repairing any ACL."""
    log_file = workspace.logs / "pharmadesk.log"
    try:
        with log_file.open("a", encoding="utf-8"):
            pass
    except OSError as exc:
        raise AclError(f"تعذر فتح ملف السجل في مسار الإنتاج: {log_file}") from exc
    ok, detail = container.db.integrity_check()
    if not ok:
        raise SchemaCompatibilityError(f"فحص سلامة قاعدة الإنتاج فشل: {detail}")


def initialize_application(paths: WorkspacePaths | None = None) -> AppContainer:
    """Prepare the workspace and open (or create) the live database."""
    validate_runtime()
    workspace = paths or resolve_startup_paths()
    workspace.ensure_directories()
    configure_environment(workspace)
    logger = configure_logging(workspace.logs)
    container = AppContainer.create(workspace)
    if workspace.environment == "production":
        _verify_production_runtime(workspace, container)
    logger.info(
        "PharmaDesk database ready at %s (environment=%s)",
        container.db.path,
        workspace.environment,
    )
    return container
