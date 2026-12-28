# ADR-0014: Argon2id credentials, service-layer RBAC, and hash-chained audit

- **Status:** Accepted
- **Date:** 2026-10-23
- **Related:** ARCHITECTURE §16, INV-05

## Context

A pharmacy PC is shared by several staff members with different responsibilities. Cashiers must not void
invoices or change prices; pharmacists must; the owner needs full control. Sensitive actions must be
attributable after the fact. Passwords must survive offline use without a server, and the system must not
depend on Windows accounts for authorization.

## Decision

1. **Passwords:** Argon2id via `argon2-cffi` with `m = 64 MiB`, `t = 3`, `p = 4`; parameters embedded in
   the hash string; transparent rehash on successful login. No reversible storage, no password hints.
2. **Lockout:** 5 failed attempts → 15-minute lock (configurable). Admin reset is audited; no email-based
   recovery exists offline.
3. **Authorization:** roles (`ADMIN`, `PHARMACIST`, `CASHIER`, `STOREKEEPER`, `ACCOUNTANT`) mapped to
   namespaced permissions. Checks are performed in the **application service layer** for every use case;
   hiding UI controls is cosmetic only. Deny by default.
4. **Audit:** every mutation writes an append-only, hash-chained row
   (`chain_hash = H(prev_hash ‖ canonical_row)`), including actor, action, entity, before/after and reason.
   Sensitive operations (void, adjustment, write-off, negative-stock override, credit write-off, price
   change, discount override, import commit, restore, user/permission change) require a typed reason.
5. **Logging:** rotating files, correlation ids, redaction filter; no passwords, hashes, or sensitive
   commercial data in logs. Support bundles require user consent and exclude the database by default.
6. **Secrets:** machine-level secrets via Windows DPAPI; never in `settings`, logs, or source control.
7. **Separation:** security code lives in `infrastructure/security`; domain and UI never verify passwords.

## Consequences

**Positive**
- Clear separation of duties and defensible audit trail.
- Offline operation without a directory service.
- Tamper evidence for the most sensitive records.

**Negative**
- Argon2id costs memory/time on login (acceptable).
- Users will forget passwords; admin resets become a support task.
- Hash chaining adds write overhead and requires a verification tool.
- Role model is coarse; per-user exceptions are not supported in v1.

## Alternatives considered

1. **Windows authentication** — no audit mapping to pharmacy roles, breaks on shared accounts.
2. **bcrypt/PBKDF2** — acceptable, but Argon2id is the current best practice.
3. **UI-only permission checks** — trivially bypassed; rejected.
4. **Plain audit table without chaining** — insufficient tamper evidence.
