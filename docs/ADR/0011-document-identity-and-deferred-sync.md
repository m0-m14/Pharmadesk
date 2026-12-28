# ADR-0011: Document identity now; synchronization metadata deferred

- **Status:** Accepted (supersedes the earlier "sync-ready metadata" decision)
- **Date:** 2026-10-23
- **Related:** D-06, INV-04, ARCHITECTURE §9, §17

## Context

The first release is single-device and fully offline. Multi-device support is a future goal, and a common
temptation is to pre-build synchronization scaffolding — outboxes, revision counters, tombstones, device
ids — "so it is ready later". That adds tables, code paths and failure modes that v1 never exercises.

The review decision is explicit: avoid synchronization metadata and abstractions unless their v1 benefit
is clearly documented.

At the same time, one piece of identity is genuinely needed in v1: a stable, client-generated identifier
per document. It prevents duplicate posting (double click, retry), links reprints and returns to the
original document, and gives audit a durable reference. That benefit exists with or without sync.

## Decision

**Keep in v1 (v1 benefit documented):**

| Item | v1 benefit |
|---|---|
| `uid` (UUIDv7/ULID) on every document | Idempotent posting, stable references for returns/reprints/audit |
| `created_at`, `updated_at` (UTC) | Ordering, audit, reporting across date boundaries |
| Append-only ledger and reversal documents | Correct, auditable correction of posted transactions |
| Deterministic FEFO policy | Correct allocation today; identical behaviour later |

**Do not create in v1:** `sync_outbox`, `applied_operations`, `sync_state`, `server_rev`,
`origin_device_id`, device-prefixed numbering, and soft-delete tombstones. Hard delete is allowed only for
never-posted drafts; posted documents are reversed, never deleted, which is a business rule rather than a
sync mechanism.

**When synchronization is approved**, add exactly what the design requires, with a migration, a backfill
plan, and tests. Expected cost: one schema migration, backfilling `uid`-based references where needed, and
adding an outbox table — accepted and documented rather than paid for years in advance.

## Consequences

**Positive**
- Smaller schema and fewer code paths to test and maintain in v1.
- No unexercised tables that could drift or confuse future maintainers.
- Identity and audit stay strong where they matter.

**Negative**
- The future sync project must migrate the schema before it can rely on cross-device ordering.
- Adding tombstones later requires a decision about existing hard-deleted drafts (they are never synced,
  so the impact is limited).

## Alternatives considered

1. **Full sync metadata now (previous draft)** — rejected by review: no v1 benefit, extra complexity.
2. **No `uid` at all** — rejected: duplicate posting and ambiguous references.
3. **Natural keys instead of `uid`** — rejected: document numbers are human-facing and may be reissued or
   device-specific later.
