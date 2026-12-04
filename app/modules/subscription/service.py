"""Subscription mirror. VaaS is the source of truth; this service only applies signed VaaS events."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.subscription.models import PRODUCT_CODES, Product, Subscription

ProductCode = Literal["ADDRESS_FILL", "ADDRESS_INTELLIGENCE", "CX_RISK"]
SubStatus = Literal["active", "grace", "expired", "cancelled", "suspended"]


class SubscriptionEventData(BaseModel):
    """Proposed VaaS contract (REQUIREMENTS Q1). Unknown fields are ignored; required fields are validated."""

    vaas_subscription_ref: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9._:-]+$")
    bigship_merchant_ref: str = Field(min_length=2, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    identity_provider: Literal["mock", "bigship", "local"] = "bigship"
    product_code: ProductCode
    environment: Literal["sandbox", "production"]
    status: SubStatus
    current_period_start: datetime | None = None
    current_period_end: datetime | None = None
    grace_until: datetime | None = None
    quota: dict[str, int] = Field(default_factory=dict)
    features: dict[str, bool] = Field(default_factory=dict)
    version: int = Field(ge=1)


def is_valid(sub: Subscription, now: datetime) -> tuple[bool, str]:
    """Licence validity. Grace counts only when VaaS explicitly configured a grace deadline."""
    if sub.status == "active":
        if sub.current_period_end is None or sub.current_period_end > now:
            return True, "active"
        if sub.grace_until and sub.grace_until > now:
            return True, "grace"
        return False, "subscription_expired"
    if sub.status == "grace":
        return (True, "grace") if sub.grace_until and sub.grace_until > now else (False, "subscription_expired")
    return False, f"subscription_{sub.status}"


class SubscriptionService:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def products(self) -> Sequence[Product]:
        return (await self._session.scalars(select(Product).order_by(Product.code))).all()

    async def for_merchant(self, merchant_id: uuid.UUID, environment: str) -> Sequence[Subscription]:
        stmt = select(Subscription).where(Subscription.merchant_id == merchant_id, Subscription.environment == environment)
        return (await self._session.scalars(stmt)).all()

    async def has_valid(self, merchant_id: uuid.UUID, environment: str | None = None) -> bool:
        now = datetime.now(UTC)
        stmt = select(Subscription).where(Subscription.merchant_id == merchant_id)
        if environment:
            stmt = stmt.where(Subscription.environment == environment)
        return any(is_valid(s, now)[0] for s in (await self._session.scalars(stmt)).all())

    async def apply(self, merchant_id: uuid.UUID, data: SubscriptionEventData, *, source: str) -> tuple[Subscription, bool]:
        """Upsert by VaaS reference. Out-of-order (older ``version``) events are ignored. Returns (row, changed)."""
        assert data.product_code in PRODUCT_CODES
        sub = await self._session.scalar(
            select(Subscription).where(Subscription.vaas_subscription_ref == data.vaas_subscription_ref).with_for_update()
        )
        if sub is not None and sub.merchant_id != merchant_id:
            raise ValueError("subscription reference belongs to a different merchant")
        if sub is not None and sub.vaas_version >= data.version:
            return sub, False
        values: dict[str, Any] = {
            "merchant_id": merchant_id,
            "product_code": data.product_code,
            "environment": data.environment,
            "vaas_subscription_ref": data.vaas_subscription_ref,
            "status": data.status,
            "current_period_start": data.current_period_start,
            "current_period_end": data.current_period_end,
            "grace_until": data.grace_until,
            "quota": data.quota,
            "features": data.features,
            "vaas_version": data.version,
            "source": source,
            "synced_at": datetime.now(UTC),
        }
        if sub is None:
            sub = Subscription(**values)
            self._session.add(sub)
        else:
            for k, v in values.items():
                setattr(sub, k, v)
        await self._session.flush()
        return sub, True
