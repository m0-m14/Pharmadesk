# ADR-0007: Immutable documents, append-only ledger, and idempotent posting

- **Status:** Accepted
- **Date:** 2026-10-23
- **Related:** INV-03, INV-04, INV-05, INV-15, ARCHITECTURE §11

## Context

Retail POS software is used by hurried staff: double clicks, retries after a timeout, and impulsive
"corrections" are normal. If posting is not idempotent or documents can be edited in place, stock and
revenue drift silently and become impossible to reconcile. Future multi-device synchronization also
requires stable identity and replay-safe operations.

## Decision

1. Every document has a client-generated `uid` (UUIDv7/ULID), unique per table.
2. Posting checks for the `uid` inside the same transaction; a repeat returns the existing document and
   performs no second write.
3. Documents move `draft → posted`; posted documents are never edited or deleted.
4. Corrections are new documents: sale return, purchase return, void (with `void_of_uid`), stock
   adjustment, or a reversing movement. Each requires a reason, a permission check and an audit entry.
5. `stock_movements`, `audit_log`, `payments`, `cash_movements`, `customer_ledger`, `supplier_ledger` and
   `negative_stock_overrides` are append-only: no UPDATE, no DELETE.
6. Document numbers come from `sequences` inside the posting transaction; gaps after rollback are
   accepted and documented (no gapless guarantee).
7. No synchronization metadata is written in v1; identity (`uid`) and the audit trail are sufficient for
   v1 needs (see ADR-0011).

## Consequences

**Positive**
- Double clicks and retries cannot double-post.
- Full reconstructable history for every quantity and amount.
- Reversals are auditable and explainable to an accountant.
- Establishes the identity model required for future sync.

**Negative**
- More tables/rows over time; requires retention and reporting discipline.
- Users need a clear "return/cancel" flow instead of editing.
- Corrections produce extra documents in reports (shown as separate lines, which is correct accounting).

## Alternatives considered

1. **Mutable documents with an edit history table** — simpler UI, but every report must reconstruct state
   from history; high risk of inconsistency.
2. **Reusing the last document on retry without identity** — can silently drop a legitimate second sale.
3. **Database triggers for reversal** — hidden logic, hard to audit and test.
