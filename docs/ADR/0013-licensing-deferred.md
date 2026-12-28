# ADR-0013: Licensing is deferred; data access is never gated

- **Status:** Accepted (design only; no implementation)
- **Date:** 2026-10-23
- **Related:** D-11, OD-25, ARCHITECTURE §18

## Context

The commercial model is a one-time purchase with optional paid updates and support. A pharmacy's records
are legally and operationally critical: locking them would harm patients, the business, and the vendor's
reputation. At the same time, the vendor needs a mechanism to distinguish paid customers without turning a
local desktop product into a permanently connected service.

## Decision

Do **not** implement any licensing in the current phase.

Constraints for any future design (binding, not optional):

1. Verification is local and offline; a signed activation payload is sufficient. No phone-home requirement
   and no mandatory internet at any point.
2. Expiry or absence of an activation code must **never**:
   - delete, encrypt, or hide existing data;
   - block login for a local administrator;
   - block viewing, printing, exporting, backing up, or restoring data;
   - block access to historical documents.
3. Only optional, genuinely remote services may be gated (paid updates, support entitlements).
4. Machine binding, if used, must be lenient, with a documented re-activation path after hardware changes.
5. Enforcement code must be isolated from the domain and must not be able to mutate business data.
6. A "recovery code" path must exist so a customer can always regain access with vendor assistance.

## Consequences

**Positive**
- No risk of locking a pharmacy out of its own records.
- Simpler v1, faster to market, and easier to support.
- Trustworthy commercial positioning: the customer owns their data.

**Negative**
- Revenue protection relies on contracts and update delivery rather than technical enforcement.
- A future activation system still needs design, signing-key custody, and support processes.
- Competitors may offer stricter licensing; not a reason to change this decision.

## Alternatives considered

1. **Hard online activation with periodic check-ins** — rejected: contradicts offline-first and creates a
   lockout risk.
2. **Subscription with data lock on expiry** — rejected explicitly; unethical and dangerous for a pharmacy.
3. **No licensing at all, forever** — possible, but paid updates need some entitlement mechanism later.

## Future work

Phase P10, after the product is stable and piloted. Requires its own ADR covering key custody, activation
format, grace period, transfer/re-activation, and a tested "no lockout" guarantee.
