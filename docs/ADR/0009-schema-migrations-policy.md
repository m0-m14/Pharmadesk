# ADR-0009: Alembic batch migrations with a forward-only policy

- **Status:** Accepted
- **Date:** 2026-10-23
- **Related:** ARCHITECTURE §13.4, OD-01

## Context

SQLite has limited `ALTER TABLE` support. Alembic's batch mode rebuilds tables, which can silently break
constraints or data when naming conventions and foreign keys are not controlled. The product will be
installed on customer machines that we cannot easily reach, so schema changes must be safe, reversible in
development, and recoverable in production.

## Decision

1. Alembic with `render_as_batch = True`.
2. Explicit naming conventions for constraints and indexes, configured on `MetaData`, so batch rebuilds
   are deterministic.
3. Every migration must be tested in both directions on a fixture database representing the previous
   released schema.
4. A **mandatory pre-migration backup** runs first and blocks the upgrade if it fails.
5. Migration runs inside a transaction; on failure the database is left unchanged and the app refuses to
   continue.
6. The application checks schema compatibility at startup and **refuses to run against a newer schema**,
   showing the required application version (no implicit downgrade).
7. `downgrade()` exists for development only. Production recovery is restore-from-backup or install the
   newer binary — not a downgrade.
8. Data migrations are separate, idempotent, and logged; they never depend on application code versions.

## Consequences

**Positive**
- Predictable upgrades on customer machines.
- No silent constraint loss during table rebuilds.
- A failed upgrade cannot leave a half-migrated database.

**Negative**
- Every schema change costs a backup and a test cycle.
- Forward-only policy means bug fixes may require another migration rather than a rollback.
- Very large tables rebuild slowly on SQLite (acceptable at pharmacy data volumes).

## Alternatives considered

1. **Manual SQL scripts** — error-prone, no version tracking.
2. **`create_all()` at startup** — no upgrades, no audit trail; rejected.
3. **Downgrade-first rollback strategy** — unreliable on real data; rejected for production.
