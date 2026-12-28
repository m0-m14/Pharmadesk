# ADR-0006: SQLite offline-first durability and single-writer concurrency

- **Status:** Accepted
- **Date:** 2026-10-23
- **Related:** ARCHITECTURE §8, §13; ADR-0010

## Context

The initial release runs fully offline on one Windows PC and stores all data locally. Losing a posted sale
or corrupting stock is unacceptable. SQLite is well suited for a single-user desktop application but has
one writer at a time; a careless concurrency model produces `database is locked` errors and, worse,
silent data loss.

## Decision

**Durability PRAGMAs (set on every connection, verified at startup):**

```
journal_mode = WAL
synchronous  = FULL
foreign_keys = ON
busy_timeout = 5000
wal_autocheckpoint = 1000
temp_store = MEMORY
trusted_schema = OFF
```

**Concurrency model:**
- One dedicated **writer** connection owned by a DB worker; all writes serialized through a process-wide
  lock inside the Unit of Work.
- Separate **read** connections for reports and search (WAL allows concurrent readers).
- No connection sharing across threads; no `check_same_thread=False` workarounds.
- Bounded retries on `SQLITE_BUSY`, then a retryable, user-facing Arabic error.

**Write discipline:**
- `BEGIN IMMEDIATE` for posting transactions to fail fast instead of deadlocking later.
- One transaction per use case; no nested transactions.
- No long-running transaction may remain open while the UI waits for input.

**Startup sequence:** confirm file exists → `PRAGMA quick_check` → verify schema version compatibility →
apply PRAGMAs → detect stale open shift.

**Data file location:** in development it is `D:\سيستم الصيدليه\.devdata\data` (D-16). In an installed
build it is outside the project and install folder, resolved from configuration (OD-01); never on a
network share or a cloud-synced folder (OD-09).

## Consequences

**Positive**
- Predictable, durable local writes; readers are never blocked by writers.
- Crash mid-transaction leaves no partial document.
- Simple mental model for a solo developer.

**Negative**
- `synchronous = FULL` costs some write throughput (acceptable at POS volumes).
- A single writer limits parallelism; irrelevant for one cashier.
- Power-loss resilience still depends on hardware; UPS recommended.

## Alternatives considered

1. **PostgreSQL locally** — adds a service, backup and installation burden for no v1 benefit.
2. **Multiple writers with retry** — complexity and lock contention with no user-visible gain.
3. **ORMs with implicit autocommit** — rejected: breaks atomic multi-document posting.
