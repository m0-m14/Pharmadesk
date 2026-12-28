# ADR-0010: Verified backups, guided restore, and mandatory restore drills

- **Status:** Accepted
- **Date:** 2026-10-23
- **Related:** ARCHITECTURE §13.3, OD-01, OD-26

## Context

A pharmacy's entire commercial history lives in one SQLite file. A backup that has never been restored is
an assumption, not a safeguard. Common failure modes: copying a live database with a file copy (torn copy),
backups stored on the same failing disk, no verification, and restores that overwrite working data.

## Decision

1. Create backups with the SQLite **backup API** into a temporary file, then `PRAGMA integrity_check`.
2. Package as ZIP with `manifest.json`: app version, schema version, `install_id`, UTC timestamp,
   SHA-256 of the database, row counts for key tables, last document numbers.
3. Triggers: before every migration, before import commit, on shift close (configurable), daily at first
   login, and manual.
4. The backup root is resolved from configuration (OD-01) and is never inside the installation folder.
   On the development machine it is `D:\سيستم الصيدليه\.devdata\backups` (D-16); on a customer machine it
   is the approved installed path.
5. Retention: 30 daily + 12 monthly; optional mirror to a second **physical** disk or USB drive (OD-26).
6. Every backup is verified by reopening read-only and comparing manifest values; result is persisted in
   `backup_log`.
7. **Restore** is a guided wizard with typed confirmation; it auto-creates a pre-restore backup, restores
   into a new file, verifies it, then atomically replaces the live file and restarts. No in-place overwrite.
8. A **restore drill** is executed before each release (and weekly in development) using a synthetic
   100 MB database, comparing counts, last document numbers and sampled row hashes.
9. Backups are never gated by licensing or subscription state.

## Consequences

**Positive**
- Backups are proven usable, not merely created.
- Restore cannot silently destroy the current database.
- Recovery time is known and documented.

**Negative**
- Disk usage for 42 retained backups; mitigated by compression and retention.
- Backup on shift close adds a few seconds (configurable/disable-able).
- Manifest and drill tooling are extra code to maintain.

## Alternatives considered

1. **File copy of the live database** — can capture a torn WAL state; rejected.
2. **`VACUUM INTO`** — good, but the backup API is more portable and consistent under load.
3. **Cloud backup** — contradicts offline-first and raises data-protection questions; out of scope.
4. **Encrypted archives** — deferred; key management risk outweighs benefit in v1.
