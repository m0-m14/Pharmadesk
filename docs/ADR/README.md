# Architecture Decision Records

Decision log for PharmaDesk. Each ADR records one decision, its context, consequences, and the
alternatives rejected. ADRs are immutable once accepted; a change is a new ADR that supersedes the old one.

| ADR | Title | Status |
|---|---|---|
| [0001](0001-layered-architecture-and-use-cases.md) | Layered architecture with one transaction per use case | Accepted |
| [0002](0002-money-and-quantity-representation.md) | Money and quantity representation | Accepted |
| [0003](0003-cost-accounting-wac.md) | Moving weighted average cost with per-batch actual cost | Accepted (provisional) |
| [0004](0004-ui-pyside6-widgets-rtl.md) | PySide6 with Qt Widgets and enforced Arabic RTL | Accepted |
| [0005](0005-python-312-runtime.md) | Python 3.12 64-bit as the designated runtime | Accepted |
| [0006](0006-sqlite-offline-durability.md) | SQLite offline-first durability and single-writer concurrency | Accepted |
| [0007](0007-immutable-ledger-and-idempotency.md) | Immutable documents, append-only ledger, idempotent posting | Accepted |
| [0008](0008-fefo-allocation-and-stock-guard.md) | FEFO allocation, hard expiry block, permissioned negative-stock override | Accepted (final expiry revision 2026-11-02) |
| [0009](0009-schema-migrations-policy.md) | Alembic batch migrations, forward-only policy | Accepted |
| [0010](0010-backup-and-restore.md) | Verified backups, guided restore, restore drills | Accepted |
| [0011](0011-document-identity-and-deferred-sync.md) | Document identity now; synchronization metadata deferred | Accepted |
| [0012](0012-excel-import-staging.md) | Staged Excel/CSV import with preview and row-level errors | Accepted |
| [0013](0013-licensing-deferred.md) | Licensing deferred; data access never gated | Accepted (design only) |
| [0014](0014-security-rbac-audit.md) | Argon2id credentials, service-layer RBAC, audit chain | Accepted |
| [0015](0015-development-workspace-confinement.md) | Development workspace confined to the project folder | Accepted |
| [0016](0016-stocktake-and-schema-v2.md) | Physical stocktake, inventory reconciliation and schema v2 | Accepted |

## Conventions

- Numbering is sequential and never reused.
- Status values: `Proposed`, `Accepted`, `Accepted (provisional)`, `Superseded by ADR-nnnn`, `Deferred`.
- Non-technical/business unknowns are tracked in `docs/OPEN_DECISIONS.md`, not in ADRs.
- If an ADR conflicts with `docs/ARCHITECTURE.md`, the ADR wins and the architecture document is updated.
- Exception on record: ADR-0008 was amended in place on 2026-10-23 by owner instruction (D-09), because
  the change belongs to the pre-implementation baseline. A future reversal still requires a new ADR.
