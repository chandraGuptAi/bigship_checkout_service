"""Idempotent order-event ingestion and the small job queue.

* An event is stored once per (store, event_id); a replay changes nothing.
* ``delivered`` and ``rto`` are verified logistics outcomes: they are accepted only from the ERP or a merchant credential,
  never from the store plugin. A final outcome is never overwritten; a cancellation applies only to a still-open order.
* An event for an order that is not known yet (out-of-order delivery) is kept unapplied and applied when the order arrives.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import hash_secret
from app.modules.customer_identity.phone import InvalidPhone, normalise_phone
from app.modules.order_events.models import LOGISTICS_EVENTS, CxOrder, Job, OrderEvent
from app.shared.ids import uuid7

ERP_JOB = "erp_outcome_check"
ERP_MAX_ATTEMPTS = 12  # backoff doubles from 1 h up to 24 h, about a week in total


def customer_key(pepper: bytes, merchant_id: uuid.UUID, *, phone: str | None, email: str | None) -> str | None:
    """Merchant-scoped keyed hash of the phone (preferred) or e-mail. ``None`` when neither is usable."""
    if phone:
        try:
            return hash_secret(f"{merchant_id}|phone|{normalise_phone(phone)}", pepper=pepper, purpose="cx-customer")
        except InvalidPhone:
            pass
    if email and "@" in email and len(email) <= 254:
        return hash_secret(f"{merchant_id}|email|{email.strip().lower()}", pepper=pepper, purpose="cx-customer")
    return None


@dataclass(slots=True)
class IngestResult:
    replayed: bool
    applied: bool


def _apply(order: CxOrder, event_type: str, at: datetime, source: str) -> bool:
    if event_type == "order_cancelled" and order.status == "PLACED":
        order.status = "CANCELLED"
    elif event_type in LOGISTICS_EVENTS and order.status in ("PLACED", "CANCELLED"):
        order.status = "DELIVERED" if event_type == "delivered" else "RTO"
    else:
        return False
    order.outcome_at, order.outcome_source = at, source
    return True


class OrderEventService:
    def __init__(self, session: AsyncSession, *, erp_enabled: bool = False) -> None:
        self._s = session
        self._erp = erp_enabled

    async def ingest(
        self, *, merchant_id: uuid.UUID, store_id: uuid.UUID, event_id: str, event_type: str, order_ref: str, occurred_at: datetime,
        source: str, customer: str | None = None, payment_method: str | None = None, amount: Decimal | None = None,
        assessment_id: uuid.UUID | None = None,
    ) -> IngestResult:
        inserted = await self._s.execute(
            insert(OrderEvent).values(id=uuid7(), merchant_id=merchant_id, store_id=store_id, event_id=event_id, order_ref=order_ref,
                                      event_type=event_type, source=source, occurred_at=occurred_at, applied=False)
            .on_conflict_do_nothing(index_elements=["store_id", "event_id"]).returning(OrderEvent.id)
        )
        event_pk = inserted.scalar_one_or_none()
        if event_pk is None:
            return IngestResult(replayed=True, applied=False)

        if event_type == "order_placed":
            assert customer and payment_method  # enforced by the request schema
            await self._s.execute(
                insert(CxOrder).values(id=uuid7(), merchant_id=merchant_id, store_id=store_id, order_ref=order_ref, customer_key=customer,
                                       payment_method=payment_method, amount=amount, status="PLACED", assessment_id=assessment_id,
                                       placed_at=occurred_at)
                .on_conflict_do_nothing(index_elements=["store_id", "order_ref"])
            )
            await self._s.execute(update(OrderEvent).where(OrderEvent.id == event_pk).values(applied=True))
            if self._erp:
                await enqueue(self._s, merchant_id=merchant_id, kind=ERP_JOB, dedupe_key=f"{ERP_JOB}:{store_id}:{order_ref}",
                              payload={"store_id": str(store_id), "order_ref": order_ref}, delay=timedelta(hours=1))
            applied = True
            pending = list((await self._s.scalars(select(OrderEvent).where(
                OrderEvent.store_id == store_id, OrderEvent.order_ref == order_ref, OrderEvent.applied.is_(False),
                OrderEvent.id != event_pk).order_by(OrderEvent.occurred_at))).all())
        else:
            pending = [ev] if (ev := await self._s.get(OrderEvent, event_pk)) else []
            applied = False
        order = await self._s.scalar(select(CxOrder).where(CxOrder.store_id == store_id, CxOrder.order_ref == order_ref).with_for_update())
        if order is not None:
            for ev in pending:
                _apply(order, ev.event_type, ev.occurred_at, ev.source)
                ev.applied = True
                applied = applied or ev.id == event_pk
        return IngestResult(replayed=False, applied=applied)


# ---------------------------------------------------------------------------------------------------- job queue


async def enqueue(session: AsyncSession, *, merchant_id: uuid.UUID, kind: str, dedupe_key: str, payload: dict[str, Any],
                  delay: timedelta) -> None:
    await session.execute(insert(Job).values(id=uuid7(), merchant_id=merchant_id, kind=kind, dedupe_key=dedupe_key[:160], payload=payload,
                                             run_at=datetime.now(UTC) + delay).on_conflict_do_nothing(index_elements=["dedupe_key"]))


async def claim_due(session: AsyncSession, limit: int = 20) -> list[Job]:
    """Due pending jobs, locked for this transaction (other workers skip them). Needs the maintenance bypass (cross-merchant)."""
    return list((await session.scalars(
        select(Job).where(Job.status == "pending", Job.run_at <= datetime.now(UTC)).order_by(Job.run_at).limit(limit)
        .with_for_update(skip_locked=True))).all())
