"""BigShip ERP shipment-outcome adapter (delivered / RTO). Verified logistics events only.

The real ERP contract is not agreed yet (Q7), so the default adapter is ``disabled`` (returns nothing, no job is queued).
``mock`` is for local/test only. No existing BigShip service is modified; a real adapter only has to implement ``fetch_outcome``.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol


@dataclass(frozen=True, slots=True)
class LogisticsOutcome:
    event_id: str  # stable per shipment outcome, so repeated polls are idempotent
    kind: str  # "delivered" | "rto"
    occurred_at: datetime


class ErpAdapter(Protocol):
    enabled: bool

    async def fetch_outcome(self, *, merchant_id: uuid.UUID, store_id: uuid.UUID, order_ref: str) -> LogisticsOutcome | None: ...


class DisabledErpAdapter:
    enabled = False

    async def fetch_outcome(self, *, merchant_id: uuid.UUID, store_id: uuid.UUID, order_ref: str) -> LogisticsOutcome | None:
        return None


class MockErpAdapter:
    """In-memory outcomes keyed by (store_id, order_ref); tests and local runs seed ``outcomes``."""

    enabled = True

    def __init__(self) -> None:
        self.outcomes: dict[tuple[uuid.UUID, str], LogisticsOutcome] = {}

    async def fetch_outcome(self, *, merchant_id: uuid.UUID, store_id: uuid.UUID, order_ref: str) -> LogisticsOutcome | None:
        return self.outcomes.get((store_id, order_ref))


def build_erp_adapter(settings) -> ErpAdapter:  # type: ignore[no-untyped-def]
    return MockErpAdapter() if settings.erp_adapter == "mock" else DisabledErpAdapter()
