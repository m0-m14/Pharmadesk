# ADR-0016: Physical stocktake, inventory reconciliation and schema v2

- **Status:** Accepted
- **Date:** 2026-11-12
- **Related:** ARCHITECTURE §10.9, §11.4, §12, §16, §24; ADR-0003 (WAC), ADR-0007
  (immutable ledger), ADR-0009 (migration policy), ADR-0010 (backup and restore),
  `docs/COMPETITIVE_GAP_ANALYSIS.md` §7

## Context

Pharmacies need a periodic physical count to reconcile the system balance with the shelf.
The count must not distort cost accounting: a shortage found today is not proof that earlier
sales were costed wrongly, and rewriting historical WAC, COGS or invoices would destroy the
audit trail the rest of the product depends on.

Counting also races with normal trade. Stock keeps selling while the counter walks the
shelves, so a count can be stale before the session is posted. The owner fixed the policy:
trading continues, but if any **counted** batch moved after the snapshot the entire session is
refused and must be cancelled and restarted. There is no partial posting, no automatic
re-snapshot and no silent adjustment.

The feature needs new storage, so this ADR also records the first real schema upgrade
(v1 → v2) and how it departs from the Alembic wording of ADR-0009.

## Decision

### 1. Schema v2 adds three append-oriented tables

`CURRENT_SCHEMA_VERSION` becomes `2`. The upgrade only **creates** tables; it never alters or
rewrites an existing table, row or document.

| Table | Purpose | Key columns |
|---|---|---|
| `stocktake_sessions` | One physical count, from snapshot to posting or cancellation | `uid`, `doc_no UNIQUE`, `status`, `scope_type`, `scope_value`, `is_blind`, `business_date`, `snapshot_at`, `snapshot_movement_id`, `started_by`, `reviewed_at/by`, `posted_at/by`, `cancelled_at/by`, `cancel_reason`, `notes` |
| `stocktake_lines` | One batch per session with the frozen expected quantity | `session_id`, `product_id`, `batch_id`, `expected_qty_base`, `counted_qty_base`, `variance_qty_base`, `unit_cost_base`, `variance_value`, `reason_code`, `counted_at/by`; `UNIQUE(session_id, batch_id)` |
| `stocktake_counts` | Append-only log of every count and re-count | `session_id`, `line_id`, `batch_id`, `attempt_no`, `counted_qty_base`, `previous_qty_base`, `counted_by`, `counted_at`; `UNIQUE(line_id, attempt_no)` |

Every count attempt is a new row. A re-count updates `stocktake_lines.counted_qty_base` but
never deletes the earlier attempt, so the history of "first count 95, re-count 92" survives.

`is_blind` defaults to `true` and `snapshot_movement_id` records
`MAX(stock_movements.id)` at snapshot time. The column is a watermark, not a timestamp: a sale
followed by a return can leave the balance unchanged yet still invalidate the count.

### 2. Workflow and states

`counting → review → posted`, with `cancelled` as the only exit before posting.

1. **Create** freezes `expected_qty_base` and `unit_cost_base` for every batch with positive
   on-hand stock in scope (`all`, `category`, `manufacturer`). No location scope: `Batch.location`
   is free text and not reliable enough to partition a count.
2. **Count** records the physical quantity in base units, by manual entry or barcode scan.
   A product barcode that resolves to exactly one batch in the session selects that line; a
   product with several batches in the session opens an explicit batch choice. A scan only
   selects the line and focuses the quantity box — it never adds a quantity. Counted quantity
   cannot be negative.
3. **Review** closes counting and reveals expected quantities to an authorised reviewer only.
4. **Post** applies every non-zero variance in one transaction. Equal counts produce no movement.
5. **Cancel** requires a reason, writes no stock movement and keeps the session for history.

Uncounted lines are never treated as zero and never change stock.

### 2.1 Desktop workflow (Phase 5B)

`ui/pages/stocktake.py` is a view over `StocktakeService`, wired into the existing sidebar and
the global scanner router:

- **Sessions list** — document number, creation time, creator, scope, status, line/counted/
  variance counts and last activity, with search by number and status/date/user filters.
- **Create** — all stock, one category or one manufacturer, with a lightweight `preview_scope`
  count shown in the confirmation. Blind counting is fixed on. The result screen repeats the
  number, snapshot time and line count and warns that sales continue and that any later balance
  change blocks posting until review.
- **Count** — product, barcode, batch, expiry and base unit; barcode box, quantity box and
  separate "record" action. The expected/variance columns do not exist on this screen for a
  blind session, and the service returns `None` for them anyway.
- **Review** — only for `inventory.stocktake.post`: expected, counted, variance, reason, notes,
  attempt history, summary counters and a re-count action that keeps every attempt. The review
  and posting actions live here, not on the counting screen.
- **Conflicts** — the conflict list returned by the service, with snapshot/current/counted
  balances and the last movement. Posting is refused as a whole, the session stays in `review`,
  and nothing is bypassed in the UI.
- **CSV** — the review sheet, with no cost or variance-value column at all unless the actor
  holds `reports.cost`; a blind count cannot be exported by a counter before review.

A global scan is routed to this page only while a counting session is open; otherwise the
existing POS routing is unchanged.

### 3. Blind counting

While a blind session is in `counting`, `expected_qty` and `variance_qty` are `None` for every
actor, including the owner. After `start_review`, the expected quantity is visible only to an
actor holding `inventory.stocktake.post`. A storekeeper who counted still sees `None`. The
rule is implemented in the service, so a UI cannot bypass it by building its own view.

### 4. Variance reasons

Reasons are assigned during review, never during blind counting, through
`set_line_reason`:

| Code | Arabic label | Note |
|---|---|---|
| `count_error` | خطأ عد | optional |
| `damage` | تلف | optional |
| `expiry` | انتهاء صلاحية | optional |
| `loss_theft` | فقد/سرقة مشتبه بها | optional |
| `receipt_error` | خطأ استلام | optional |
| `prior_entry_error` | خطأ تسجيل سابق | optional |
| `other` | أخرى | **required** |

A zero variance needs no reason. Every non-zero variance needs a reason before posting.

### 5. Valuation without re-costing

`variance_value = variance_qty × batch.unit_cost_base`, stored at four decimal places. The
value is a **reporting figure for the reconciliation**, not a revaluation:

- `Batch.unit_cost_base` is not changed;
- `Product.cost_wac` is not changed;
- historical `sale_items.unit_cost_wac`, COGS and profits are not changed;
- no posted invoice or movement is edited.

Posting writes `stocktake_gain` / `stocktake_loss` movements that reference
`ref_type = 'stocktake'` and `ref_id = session.id`, with the reason in the movement text.

### 6. Atomic posting and conflict detection

Posting is all-or-nothing. Before any movement is written the service checks every **counted**
line:

- if `batch.qty_on_hand_base != line.expected_qty_base`, the batch moved;
- if any `stock_movements.id > session.snapshot_movement_id` exists for the batch, the batch
  moved even when the net balance returned to its original value.

One conflict raises `StocktakeConflictError`, listing product, batch, expected, current, counted,
variance and the last movement. No variance is posted, the session stays in `review`, and the
operator must cancel and start a new count. Re-posting an already-posted session raises
`ConflictError(code='already_posted')` without writing anything.

Additional posting guards:

- a gain on an `expired`, `quarantined`, `recalled` or `writeoff` batch is refused;
- a loss that would drive the batch below zero is refused;
- positive net variances run the same clock-integrity check as a manual stock increase;
- no negative-stock override and no shortage batch is created by a stocktake.

### 7. Permissions

| Operation | `ADMIN` | `PHARMACIST` | `STOREKEEPER` | `CASHIER` | `ACCOUNTANT` |
|---|---|---|---|---|---|
| Create session / count / re-count (`inventory.stocktake`) | yes | yes | yes | no | no |
| Start review, set reasons, post (`inventory.stocktake.post`) | yes | yes | **no** | no | no |
| Cancel before posting (`inventory.stocktake.cancel`) | yes | yes | no | no | no |
| Read session (`inventory.read` or `reports.view`) | yes | yes | yes | yes (`inventory.read`) | yes (`reports.view`) |
| Variance value (`reports.cost`) | yes | yes | no | no | yes |

Enforcement is in `StocktakeService`, not in the UI. The storekeeper may count but cannot
approve or post by default; a future storekeeper-with-posting role would be a permission
change, not a code change.

### 8. Audit

Each step writes a hash-chained audit row with actor, timestamp, before/after values and reason:

`stocktake.create`, `stocktake.count`, `stocktake.recount`, `stocktake.review`,
`stocktake.reason`, `stocktake.post`, `stocktake.cancel`.

### 9. Retention

Sessions are never hard-deleted. Posted sessions are immutable; cancellation is a state, not a
deletion. A later logical-archive feature may hide old sessions but must not remove them.

### 10. Migration mechanics (deviation from ADR-0009)

The v1 → v2 upgrade follows ADR-0009's *policy* but not its *tooling*:

1. `PRAGMA integrity_check` must pass before anything runs.
2. A verified backup (`kind = 'pre_migration'`) is created and inspected before DDL.
3. A database whose version is newer than the binary is refused; no backup is written.
4. The DDL, the version bump, the backup-log row and the `schema.migrate` audit entry commit
   in **one** transaction.
5. A failure rolls back to v1 with data and movements unchanged.
6. The final `PRAGMA integrity_check` runs **inside** that transaction, before `COMMIT`; a test
   injects a failing result through `integrity_probe` and proves the file stays on v1, stays
   usable and can be upgraded by a later honest attempt.
7. Restoring a v1 archive upgrades it to v2 automatically after restore.

The implementation uses explicit SQL DDL in `infrastructure/persistence/migrations.py` rather
than Alembic revisions. Alembic remains a declared dependency but has no `alembic.ini` or
`versions/` tree, so there is no baseline to build on. Because the `pysqlite` driver implicitly
commits before a DDL statement, the migration opens its own connection with
`isolation_level = None` and issues `BEGIN IMMEDIATE` / `COMMIT` / `ROLLBACK` explicitly; without
that, a crash after `CREATE TABLE` would leave a half-migrated file. Adopting Alembic later
requires an ADR that supersedes this section, not an in-place switch.

## Consequences

**Positive**

- Physical counts reconcile stock without touching WAC, COGS or historical invoices.
- A stale count cannot silently corrupt stock: the whole session is refused.
- Every attempt is preserved, so shrinkage can be reviewed rather than overwritten.
- Blind counting is a service rule, not a UI convention.
- The first schema upgrade is proven with backup, rollback and restore tests.

**Negative**

- A busy pharmacy may have to cancel and restart a count when stock moves during counting.
- Posting 5,000 lines in one transaction is a long write; SQLite's single writer blocks sales
  for its duration. At the documented targets (500 variances < 3 s) this is acceptable, but a
  full-store post on very slow hardware should be scheduled outside peak hours.
- The manual DDL path diverges from ADR-0009's Alembic wording and must be reconciled before
  the first customer upgrade that needs an `ALTER`.
- Conflict detection reads every counted batch; a session with a very large scope costs more at
  post time than at snapshot time.

## Alternatives considered

1. **Revalue stock to the counted quantity and adjust WAC.** Rejected: it would rewrite cost
   history and make earlier profit reports irreproducible.
2. **Post only the lines whose batches did not move.** Rejected by the owner: it produces a
   session that is neither a clean count nor a clean refusal.
3. **Automatically re-snapshot moved batches and continue.** Rejected: it hides the race and
   makes the posted variance impossible to explain.
4. **Treat uncounted lines as zero.** Rejected: it would write off the whole store whenever a
   counter skips a shelf.
5. **Compare timestamps only.** Rejected: identical timestamps and net-unchanged movement pairs
   would slip through. The movement-id watermark plus the balance check is exact.
6. **Add unregistered stock or new batches from inside the count.** Rejected by the owner:
   physical counts reconcile existing batches; new stock enters through purchasing.
7. **Count by location.** Rejected for now: `Batch.location` is not a controlled dimension.
8. **Alembic batch migrations for v2.** Not possible without a baseline; deferred to a later
   ADR rather than mixing discovery with the first production upgrade.
