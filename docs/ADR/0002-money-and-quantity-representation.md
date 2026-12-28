# ADR-0002: Money and quantity representation

- **Status:** Accepted
- **Date:** 2026-10-23
- **Related:** D-01, D-15, INV-01, INV-02, INV-08, OD-27

## Context

SQLite has no native decimal type. SQLAlchemy's `Numeric` on SQLite commonly degrades to floating point,
which is unacceptable for money. Pharmacy pricing needs up to four decimal places per unit (for example
0.3750 EGP per tablet), while invoice totals are displayed with two. Quantities need sub-unit precision
because products are sold by strip or tablet out of a box.

## Decision

- Domain uses `decimal.Decimal` exclusively. `float` is forbidden in money and quantity paths.
- Database stores money as `INTEGER` in units of **1/10000 EGP** (`MONEY_SCALE = 4`).
- Database stores quantity as `INTEGER` in units of **1/1000 base unit** (`QTY_SCALE = 3`).
- Domain value objects convert to and from storage units exactly and reject floats. Infrastructure
  SQLAlchemy `TypeDecorator` mappings bind the corresponding value object to an `INTEGER` and reconstruct
  the same type on reads; SQLite in-memory round-trip tests cover both mappings.
- Display: totals with 2 decimals; unit prices and costs may show up to 4.
- Rounding: `ROUND_HALF_UP`, applied only at documented boundaries (line net, invoice total). The
  difference is recorded in `sales.rounding_adj`, and `sum(lines) + tax + rounding_adj == total`.
- Input: Arabic-Indic digits are accepted and normalized to ASCII before parsing (D-14).

## Consequences

**Positive**
- Exact arithmetic, exact aggregation with SQL `SUM`, correct ordering and indexing.
- No silent precision loss when saving per-tablet costs.
- Rounding behaviour is explicit, testable, and reconcilable.

**Negative**
- Raw SQL reports must remember the scale; application persistence uses the matching `TypeDecorator`.
- Raw SQL reports must divide by the scale for display.
- Values are less readable in a raw database browser.

## Alternatives considered

1. **`REAL`/`float`** — rejected: binary rounding errors in money.
2. **`TEXT` with `Decimal` everywhere** — exact, but SQL aggregation and sorting become error-prone and slow.
3. **`NUMERIC` via SQLAlchemy** — on SQLite it warns and returns floats; unsafe.
4. **Scale 2 only** — rejected: cannot represent per-tablet cost accurately.

## Verification

P1-B integration tests use an in-memory SQLite database to verify exact integer binding, reconstruction
of the matching value-object type, ordinary and signed-64-bit boundary round trips, nullable columns,
and rejection of floats, booleans, non-finite values, wrong types, and out-of-range storage values.
Property-based invoice-total tests remain planned for the later pricing and sales scope.
