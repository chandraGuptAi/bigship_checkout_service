"""Idempotent usage metering with atomic quota enforcement.

``record`` runs inside the caller's transaction:

1. ``INSERT … ON CONFLICT (merchant_id, idempotency_key) DO NOTHING``. A duplicate event changes nothing.
2. For a new event, a single upsert increments the merchant-level counter. When the subscription defines a quota for
   the metric, the upsert's ``WHERE used + q <= limit`` makes the check-and-increment atomic: two concurrent requests
   can never both take the last unit. If the upsert matches nothing, :class:`QuotaExceeded` is raised and the whole
   request (event row included) rolls back.

Quotas come only from the VaaS subscription (``subscriptions.quota``, e.g. ``{"otp_send": 1000}``). A metric without
a quota is recorded but not limited. No prices or overage rules exist here (Q12).
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import Forbidden
from app.core.principals import StorePrincipal
from app.modules.entitlement.usage_models import UsageCounter, UsageRecord
from app.modules.subscription.models import Subscription
from app.modules.subscription.service import is_valid
from app.shared.ids import uuid7

ADDRESS_FILL_METRICS = ("otp_send", "customer_login", "address_retrieval", "address_confirmation")
# Address Intelligence (Phase 4G): one checkout counts once however often the customer edits; one order counts once;
# a plain API call counts once per Idempotency-Key (or per call without one). Merchant review actions are not metered.
ADDRESS_INTELLIGENCE_METRICS = ("checkout_assessment", "order_assessment", "api_assessment")
# CX Risk (Phase 5): one evaluation counts once per checkout or order reference, however often it is re-evaluated.
CX_RISK_METRICS = ("risk_evaluation",)


class QuotaExceeded(Forbidden):
    code = "quota_exceeded"
    message = "The usage quota for this feature has been reached for the current period."
    fallback = True


@dataclass(frozen=True, slots=True)
class UsageOutcome:
    recorded: bool  # False = duplicate (idempotent replay)
    used: int | None
    limit: int | None


def period_key(now: datetime | None = None) -> str:
    return (now or datetime.now(UTC)).strftime("%Y-%m")


class UsageMeter:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def quota_limit(self, merchant_id: uuid.UUID, environment: str, product: str, metric: str) -> int | None:
        now = datetime.now(UTC)
        subs = (await self._s.scalars(
            select(Subscription).where(Subscription.merchant_id == merchant_id, Subscription.product_code == product,
                                       Subscription.environment == environment)
        )).all()
        limits = [int(s.quota[metric]) for s in subs if is_valid(s, now)[0] and isinstance(s.quota.get(metric), int)]
        return max(limits) if limits else None

    async def record(
        self, principal: StorePrincipal, *, product: str, metric: str, idempotency_key: str, quantity: int = 1, now: datetime | None = None,
    ) -> UsageOutcome:
        if quantity < 1:
            raise ValueError("quantity must be positive")
        now = now or datetime.now(UTC)
        period = period_key(now)
        inserted = await self._s.execute(
            insert(UsageRecord)
            .values(id=uuid7(), merchant_id=principal.merchant_id, store_id=principal.store_id, product_code=product,
                    environment=principal.environment, metric=metric, quantity=quantity, period_key=period,
                    idempotency_key=idempotency_key[:160], occurred_at=now)
            .on_conflict_do_nothing(index_elements=["merchant_id", "idempotency_key"])
            .returning(UsageRecord.id)
        )
        if inserted.scalar_one_or_none() is None:
            return UsageOutcome(recorded=False, used=None, limit=None)

        limit = await self.quota_limit(principal.merchant_id, principal.environment, product, metric)
        if limit is not None and quantity > limit:
            raise QuotaExceeded(details=[{"field": "metric", "issue": metric}])
        stmt = insert(UsageCounter).values(
            merchant_id=principal.merchant_id, product_code=product, environment=principal.environment, metric=metric,
            period_key=period, used=quantity, updated_at=now,
        )
        upsert = stmt.on_conflict_do_update(
            index_elements=["merchant_id", "product_code", "environment", "metric", "period_key"],
            set_={"used": UsageCounter.used + quantity, "updated_at": now},
            where=(UsageCounter.used + quantity <= limit) if limit is not None else None,
        ).returning(UsageCounter.used)
        used = (await self._s.execute(upsert)).scalar_one_or_none()
        if used is None:
            raise QuotaExceeded(details=[{"field": "metric", "issue": metric}])
        return UsageOutcome(recorded=True, used=int(used), limit=limit)

    # ------------------------------------------------------------------------------------------- aggregation
    async def summary(self, merchant_id: uuid.UUID, *, period: str, store_id: uuid.UUID | None = None) -> dict[str, Any]:
        """Per product and metric: merchant total (counter), quota, and per-store totals from durable records."""
        counters = (await self._s.scalars(
            select(UsageCounter).where(UsageCounter.merchant_id == merchant_id, UsageCounter.period_key == period)
        )).all()
        stmt = (
            select(UsageRecord.store_id, UsageRecord.product_code, UsageRecord.environment, UsageRecord.metric, func.sum(UsageRecord.quantity))
            .where(UsageRecord.merchant_id == merchant_id, UsageRecord.period_key == period)
            .group_by(UsageRecord.store_id, UsageRecord.product_code, UsageRecord.environment, UsageRecord.metric)
        )
        if store_id is not None:
            stmt = stmt.where(UsageRecord.store_id == store_id)
        per_store: dict[tuple[str, str, str], dict[str, int]] = defaultdict(dict)
        for sid, product, env, metric, total in (await self._s.execute(stmt)).all():
            per_store[(product, env, metric)][str(sid)] = int(total)
        out: dict[str, Any] = {}
        keys = {(c.product_code, c.environment, c.metric) for c in counters} | set(per_store)
        for product, env, metric in sorted(keys):
            counter = next((c for c in counters if (c.product_code, c.environment, c.metric) == (product, env, metric)), None)
            limit = await self.quota_limit(merchant_id, env, product, metric)
            used = int(counter.used) if counter else 0
            entry = {"merchant_used": used, "quota": limit, "remaining": (max(0, limit - used) if limit is not None else None),
                     "stores": per_store.get((product, env, metric), {})}
            out.setdefault(product, {}).setdefault(env, {})[metric] = entry
        return out


async def count_counter_drift(session: AsyncSession, merchant_id: uuid.UUID, period: str) -> int:
    """Compare counters with the durable records (audit check). Returns the number of counters that differ."""
    diff = await session.execute(text(
        "SELECT count(*) FROM usage_counters c JOIN (SELECT product_code, environment, metric, sum(quantity) s FROM usage_records "
        "WHERE merchant_id = :m AND period_key = :p GROUP BY 1, 2, 3) r USING (product_code, environment, metric) "
        "WHERE c.merchant_id = :m AND c.period_key = :p AND c.used <> r.s"), {"m": merchant_id, "p": period})
    return int(diff.scalar() or 0)
