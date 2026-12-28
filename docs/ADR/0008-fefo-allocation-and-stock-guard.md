# ADR-0008: FEFO allocation, expiry policy, and a permissioned negative-stock override

- **Status:** Accepted (revised 2026-11-02 by owner decision D-10)
- **Date:** 2026-10-23
- **Related:** D-09, D-10, INV-09 … INV-14, INV-19, INV-20

> **Revision note:** the original decision blocked negative stock unconditionally. The owner now
> requires a permissioned override with a mandatory reason and audit. This ADR is amended in place
> because the change belongs to the pre-implementation baseline; any future reversal requires a new
> superseding ADR.
>
> **Expiry revision (2026-11-02, supersedes the earlier revision):** D-10 was corrected again by the
> owner. An expired batch is **hard-blocked** from sale in the Domain/Application layers; there is no
> warning-only path, confirmation, admin override or permission. FEFO allocates only active,
> non-expired stock. The expiry date itself remains sellable and the block starts the next calendar
> day; a month/year-only expiry is normalised to the last day of that month before the check.
> Near-expiry stock remains sellable with a warning. Returns and voids never restore expired,
> damaged, recalled or quarantined stock to sellable stock.
>
> **Lifecycle revision (2026-11-03):** expiry is computed from an injected clock day, never from
> the open shift's business date and never by a midnight job or stored-status rewrite. `Active`
> stays a stored status and does **not** imply sellable. A return may re-enter sellable stock only
> with a documented inspection reference and the `inventory.restock_after_inspection` permission.

## Context

Medicines have expiry dates and are received in batches at different costs. Selling an expired or
soon-to-expire box is a patient-safety and financial problem. Overselling (negative stock) hides
receiving errors and corrupts valuation. Pharmacy staff expect the system to choose the right box
automatically rather than asking them to pick a batch.

A hard block is the safe default, but real pharmacies occasionally dispense before the supplier invoice
is entered. The owner requires a controlled, auditable path for that case instead of forcing staff to
invent a receipt or edit stock silently.

## Decision

1. **Every stocked unit belongs to a batch.** Products without expiry still use a single batch
   (`batch_no = 'DEFAULT'`, `expiry_date = NULL`). There is no batchless stock model.
2. **Allocation is FEFO over sellable stock only:** candidates must be `status = 'active'`,
   `qty_on_hand_base > 0`, and either have no expiry or an expiry date **on or after the current
   clock day** (`Clock.today()`). They are ordered by `expiry_date ASC NULLS LAST`, then
   `received_at ASC`, then `id`. Expired batches are never candidates and are never used as a
   fallback. Multi-batch splits are recorded in `sale_item_batches`. The comparison deliberately
   uses the real current day, not `shift.business_date`: an open shift left running past midnight
   must not keep expired stock sellable until the shift is closed or the application restarts.
3. **Expired batches are hard-blocked from sale** (D-10, revised 2026-11-02). `allocate_fefo` skips
   them entirely. If valid stock cannot cover a line and an expired active batch exists, the sale is
   refused in `SalesService._post_sale_in_session` before any cash, credit, barcode or alternate path
   can complete. The Arabic error names the product, batch and expiry date. A GS1 barcode that
   carries an already-expired package is rejected at scan time, even when other valid stock exists.
   There is no cashier confirmation, admin override, permission or negative-stock path that can
   bypass this block.
   Batches expiring within 90 days raise a warning badge and a report but remain sellable. The window
   is configurable. Manual quarantine and write-off remain hard blocks.
4. **Negative stock is blocked by default** (D-09): `CHECK (qty_on_hand_base >= 0 OR status = 'shortage')`
   plus a service-level pre-check that fails with an Arabic message containing the available and
   requested quantities.
   An authorised user holding `inventory.negative_override` may override **after** entering a non-empty
   reason. The override:
   - consumes all available valid units by FEFO first;
   - records `negative_stock_overrides` (sale item, product, requested, available, shortage, reason,
     user, timestamp);
   - writes an audit entry;
   - posts the shortfall into the product's single `SHORTAGE` batch, valued at the current WAC;
   - never bypasses manual quarantine, write-off or the expiry hard block.
5. **Shortage settlement:** the next receipt covers the negative quantity first. The difference between
   the WAC used at sale and the actual receipt cost is recorded as `cost_variance`; historical sale costs
   are never rewritten (OD-30). If the product has no cost history, the override is refused until a
   purchase is recorded.
6. **Returns and voids never make unsafe stock sellable.** A customer return defaults to
   `quarantine`, so it does not re-enter sellable stock automatically. An explicit `restock`
   disposition is allowed only for a safe batch **and** requires both a non-empty documented
   inspection reference and the `inventory.restock_after_inspection` permission. If the originating
   batch is expired, damaged, recalled, written off or already quarantined, the disposition is
   forced to `quarantine` and the batch status becomes `quarantined` even when `restock` was
   requested; no inspection can override that safety rule. `destroy` records the return without
   adding stock. A void restores stock to the originating batch but keeps an unsafe batch
   `quarantined`; it never reactivates expired stock.
7. **Expiry write-off** posts `adjustment`/`expiry_writeoff` movements with a reason and an approver.
8. **State separation:** `active` is a stored administrative status; `expired` is derived from the
   clock and expiry date; `quarantined`, `recalled` and `destroyed` are explicit stored lifecycle
   states. Passing time never rewrites a stored status, and no scheduled job is required for the
   sale block. Reports must show physical stock separately from sellable stock and must expose
   expired/quarantined quantities in an independent expiry worklist.
9. **Receiving and adjustment guard:** a purchase receipt or a positive adjustment may not add
   quantity to a batch that is stored as quarantined/recalled/writeoff or is computed as expired.
   The operator must use a new batch or complete the documented release workflow.
10. **Destruction is analysis-only** until a pharmacist/authority approves the procedure; see
    ADR-0009. The current write-off path records quantity, reason, approver and an audit event but
    does not claim to be an official destruction record.

## Consequences

**Positive**
- Correct patient-safety behaviour by default.
- Stock errors surface immediately instead of hiding in negative balances.
- Exact traceability from a sold line back to a batch and its cost.
- A controlled path exists for genuine receiving gaps, with an accountable owner and reportable evidence.

**Negative**
- Requires disciplined receiving (batch and expiry are mandatory on purchase items).
- Returns of expired products need a disposition step, which is extra work but correct.
- A safe restock now needs a documented inspection and an extra permission, which adds a step at
  the counter but prevents silent re-entry of returned medicine.
- Physical stock can exceed sellable stock; reports and reorder alerts must communicate the
  difference clearly, otherwise staff may misread available stock.
- FEFO may not match the customer's preference; cashier can override batch selection only with a
  permission and an audit entry (future enhancement, not v1).
- The override can hide theft or receiving errors if abused; it needs a shortage report, a weekly
  review and a monthly physical count.
- Negative stock distorts margins until settlement; the cost variance must be reviewed by an accountant.

## Alternatives considered

1. **FIFO by receipt date** — ignores expiry; rejected for medicines.
2. **Manual batch selection by cashier** — slower and error-prone at the counter.
3. **Allowing negative stock silently or with a warning only** — rejected: no accountability, masks
   receiving errors, and breaks valuation. A permissioned, audited override is accepted instead.
4. **Forcing a fake purchase receipt to cover the gap** — rejected: corrupts purchase history and
   supplier balances.

## Revision history

| Date | Change |
|---|---|
| 2026-10-23 | Initial decision: hard negative-stock block |
| 2026-10-23 | Revised by owner: permissioned override with reason, audit and shortage settlement (D-09) |
| 2026-11-02 | Revised by owner: expired batches warn and require confirmation, but are not blocked from sale; FEFO prefers valid stock and falls back to expired stock only when needed (D-10) |
| 2026-11-02 | **Superseded by owner decision:** expired batches are hard-blocked in Domain/Application on every sale path, with no override/permission; FEFO allocates only non-expired stock; returns/voids keep unsafe batches quarantined (D-10 final) |
| 2026-11-03 | Expiry uses an injected clock day instead of the open-shift business date; stored status is never rewritten by time; sellable stock/reports are separated from physical stock; restock requires a documented inspection and the `inventory.restock_after_inspection` permission; receipts/adjustments cannot reactivate unsafe batches; destruction analysis added as ADR-0009 |
