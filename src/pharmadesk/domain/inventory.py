"""Batch allocation policy: FEFO with a hard expiry-safety block.

Expired stock is **never** allocated for sale.  A batch is sellable through the
end of its expiry date; the hard block starts on the following calendar day.  A
month/year-only expiry is normalised to the last day of that month by the
barcode/import layer before this policy runs.

FEFO orders active, positive, non-expired batches by expiry ascending
(NULLS LAST), then ``received_at``, then ``batch_id``.  Quarantined, depleted,
expired and negative batches are excluded.  The shortfall is returned, never
silently allocated to an expired batch.

The policy is pure and deterministic.  Persistence supplies candidates and
applies the returned allocations inside the posting transaction.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from pharmadesk.domain.errors import DomainError
from pharmadesk.domain.quantity import Quantity


class StockError(DomainError):
    """Stock cannot satisfy a request under the approved rules."""


@dataclass(frozen=True, slots=True)
class BatchCandidate:
    """The minimum batch data required by the allocation policy."""

    batch_id: int
    expiry_date: date | None
    received_at: str
    quantity: Quantity
    status: str = "active"
    batch_no: str = ""


@dataclass(frozen=True, slots=True)
class Allocation:
    batch_id: int
    quantity: Quantity
    expiry_date: date | None = None


@dataclass(frozen=True, slots=True)
class AllocationResult:
    allocations: tuple[Allocation, ...]
    allocated: Quantity
    shortfall: Quantity

    @property
    def is_complete(self) -> bool:
        return self.shortfall.is_zero()


def _sort_key(candidate: BatchCandidate) -> tuple[int, date, str, int]:
    """FEFO: expiry ascending with NULLS LAST, then receipt time and id."""
    return (
        0 if candidate.expiry_date is not None else 1,
        candidate.expiry_date or date.max,
        candidate.received_at,
        candidate.batch_id,
    )


def is_expired(expiry_date: date | None, business_date: date) -> bool:
    """Return whether a batch is past its expiry date.

    The expiry date itself is still sellable.  The hard sale block begins on
    the next calendar day (``expiry_date < business_date``).  A month/year-only
    expiry is stored as the last day of that month, so the same rule applies.
    """
    return expiry_date is not None and expiry_date < business_date


def is_near_expiry(expiry_date: date | None, business_date: date, *, days: int = 90) -> bool:
    if expiry_date is None or is_expired(expiry_date, business_date):
        return False
    return expiry_date <= business_date + timedelta(days=days)


def allocate_fefo(
    candidates: list[BatchCandidate], required: Quantity, business_date: date
) -> AllocationResult:
    """Allocate ``required`` units using FEFO from sellable batches only.

    Expired batches are skipped unconditionally.  If valid stock cannot cover
    the request, the result carries a shortfall so the caller can refuse the
    sale or apply the permissioned negative-stock path.  The caller must never
    let that path override this expiry policy.
    """
    if required < Quantity.zero():
        raise ValueError("required quantity must not be negative")
    remaining = required.amount
    allocations: list[Allocation] = []
    for candidate in sorted(candidates, key=_sort_key):
        if remaining <= 0:
            break
        if candidate.status != "active":
            continue
        if is_expired(candidate.expiry_date, business_date):
            continue
        available = candidate.quantity.amount
        if available <= 0:
            continue
        take = min(available, remaining)
        allocated = Quantity.rounded(take, places=3)
        if allocated.is_zero():
            continue
        allocations.append(
            Allocation(
                batch_id=candidate.batch_id,
                quantity=allocated,
                expiry_date=candidate.expiry_date,
            )
        )
        remaining -= allocated.amount
    allocated_total = Quantity.rounded(required.amount - remaining, places=3)
    shortfall = Quantity.rounded(remaining, places=3)
    return AllocationResult(
        allocations=tuple(allocations),
        allocated=allocated_total,
        shortfall=shortfall,
    )
