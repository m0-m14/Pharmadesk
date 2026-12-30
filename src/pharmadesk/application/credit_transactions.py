"""Helpers that keep the accounts-receivable ledger and audit trail in sync.

Every customer ledger movement gets one ``credit_transactions`` row.  New
movements are linked to the audit row written in the same transaction, while
legacy rows backfilled by schema v13 keep ``audit_log_id`` empty because the
original audit mapping cannot be reconstructed reliably.
"""

from __future__ import annotations

from sqlalchemy.orm import Session

from pharmadesk.application.ids import new_uid
from pharmadesk.domain.money import Money
from pharmadesk.infrastructure.persistence.models import (
    CreditTransaction,
    CustomerLedger,
)

LEDGER_TO_TRANSACTION_TYPE: dict[str, str] = {
    "opening": "opening",
    "sale": "credit_sale",
    "payment": "payment",
    "return": "credit_return",
    "return_reversal": "return_reversal",
    "void": "void",
    "writeoff": "writeoff",
}


def transaction_type_for_ledger(entry_type: str) -> str:
    return LEDGER_TO_TRANSACTION_TYPE.get(entry_type, entry_type)


def record_credit_transaction(
    session: Session,
    ledger: CustomerLedger,
    *,
    balance_after: Money,
    audit_log_id: int | None = None,
) -> CreditTransaction:
    """Mirror one customer-ledger row into ``credit_transactions``."""
    session.flush()
    transaction = CreditTransaction(
        uid=new_uid(),
        customer_id=ledger.customer_id,
        ledger_entry_id=ledger.id,
        audit_log_id=audit_log_id,
        ts=ledger.ts,
        business_date=ledger.business_date,
        transaction_type=transaction_type_for_ledger(ledger.entry_type),
        debit=ledger.debit,
        credit=ledger.credit,
        balance_after=balance_after,
        ref_type=ledger.ref_type,
        ref_id=ledger.ref_id,
        user_id=ledger.user_id,
        notes=ledger.notes,
    )
    session.add(transaction)
    session.flush()
    return transaction
