# ADR-0001: Layered architecture with one transaction per use case

- **Status:** Accepted
- **Date:** 2026-10-23
- **Related:** ARCHITECTURE §5, §6, §12; ADR-0006

## Context

The system will be maintained by a solo developer for years, sold to multiple pharmacies, and must keep
money and stock correct. Two failure modes are common in desktop POS codebases: business logic embedded
in UI handlers, and persistence concerns leaking into domain rules. Both make changes risky and testing
expensive.

## Decision

Adopt four layers with a strict dependency rule:

```
ui → application → domain
infrastructure implements ports defined by application/domain
```

- `domain` depends only on the Python standard library.
- `application` owns one transaction per use case and performs authorization and audit.
- `ui` forwards intent and renders results; it contains no pricing, stock or SQL logic.
- `infrastructure` is referenced only by the composition root.
- Ports are `typing.Protocol` definitions; no DI framework, no global container lookups.

## Consequences

**Positive**
- Domain logic is testable without Qt or a database.
- UI can be redesigned without touching money rules.
- Every write path is one auditable transaction.
- Onboarding and self-review are simpler.

**Negative**
- More files and explicit wiring than a script-style application.
- Some use cases need small "read model" queries, which must be kept out of the domain.
- Requires discipline: imports are checked mechanically in CI-less local scripts.

## Alternatives considered

1. **Fat models + active record** — fastest to start, but couples rules to the ORM and makes atomic
   multi-document posting hard to audit.
2. **Full DDD aggregates with repositories per aggregate** — more ceremony than a single-developer
   desktop POS needs; transaction scripts with domain value objects give most of the benefit.
3. **Qt-centred design** — rejected; it is the primary cause of untestable POS code.

## Enforcement

- Import-graph test: `domain` must not import `PySide6`, `sqlalchemy`, `alembic`, `openpyxl`.
- Import-graph test: `ui` must not import `infrastructure.persistence`.
- Code review checklist item for every new use case.
