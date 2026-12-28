# ADR-0003: Moving weighted average cost with per-batch actual cost

- **Status:** Accepted (provisional — pending accountant sign-off, OD-21)
- **Date:** 2026-10-23
- **Related:** D-02, INV-06, ARCHITECTURE §11

## Context

Pharmacies buy the same product at different prices over time, in batches with different expiry dates.
Physical dispensing follows FEFO, but customers choose which box to buy, so the physical flow rarely
matches a strict cost-flow assumption. Reports must show stock value and gross margin that an Egyptian
accountant can accept.

## Decision

- Maintain a **moving weighted average cost (WAC)** per product, stored in `products.cost_wac`.
- On purchase posting, recalculate WAC as:
  `new_wac = (old_qty * old_wac + received_qty * received_cost) / (old_qty + received_qty)` using
  `Decimal`, rounding to 4 dp, guarded against zero/negative quantities.
- Each sale line **snapshots** the WAC used in `sale_items.unit_cost_wac`; later receipts never rewrite
  history.
- Each batch stores its **actual purchase cost** (`batches.unit_cost_base`) permanently for traceability
  and per-batch margin analysis.
- Purchase returns remove the returned quantity at the batch's actual cost and recompute WAC; the result
  is clamped at zero and any residual difference is recorded, never silently absorbed.
- Sale returns restock at the WAC snapshot of the original sale line, so COGS is reversed at the same
  cost that was charged.
- Negative stock follows ADR-0008: the shortfall is valued at the current WAC, and the next receipt
  records `cost_variance` instead of rewriting history (OD-30).
- Inventory valuation and COGS use WAC.
- The method is isolated behind a `CostingPolicy` port so a different policy can be introduced later
  without rewriting use cases.

## Consequences

**Positive**
- Simple, explainable, and cheap to maintain in SQLite.
- Stable stock valuation despite mixed purchase prices.
- Per-batch cost still available for auditing and supplier analysis.

**Negative**
- WAC does not represent the exact cost of the units physically sold, so per-batch margin and
  accounting margin can differ.
- Negative or zero stock situations require explicit handling rules; negative stock follows ADR-0008
  (permissioned override, shortage settlement, recorded variance).
- Changing method later requires historical recomputation or a cut-over date.

## Alternatives considered

1. **FIFO layers** — matches a cost-flow assumption and is auditable, but requires layer consumption,
   split accounting on returns, and careful handling of expiry write-offs. Too heavy for v1.
2. **Specific identification per batch** — ideal for serialised medicine, impractical at pharmacy volumes.
3. **Last purchase price** — simple but produces unstable margins and misleading valuation.

## Review trigger

Accountant review (OD-21) and the first pilot month. If the accountant requires FIFO, add a new ADR and
a cut-over plan; do not silently change existing balances.
