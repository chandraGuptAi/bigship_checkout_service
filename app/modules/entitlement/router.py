from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Header, Query, Response
from pydantic import BaseModel

from app.core.dependencies import ContainerDep, SessionDep
from app.modules.authentication.dependencies import ActorDep
from app.modules.entitlement.service import EntitlementService, product_payload
from app.modules.entitlement.usage import UsageMeter, period_key
from app.modules.entitlement.usage_models import PERIOD_RE
from app.modules.merchant.dependencies import MerchantDep
from app.modules.store.service import StoreService
from app.modules.subscription.service import SubscriptionService

router = APIRouter(prefix="/stores", tags=["connector", "merchant"])


class EntitlementsOut(BaseModel):
    store_id: str
    environment: str
    revision: int
    etag: str
    connection_status: str
    installation_status: str | None
    upgrade_required: bool
    subscription_source_is_mock: bool
    products: dict[str, dict[str, object]]
    computed_at: str


@router.get("/{store_id}/entitlements", response_model=EntitlementsOut, responses={304: {"description": "Not modified"}},
            summary="Server-computed product access for the store (the connector is never the source of truth)")
async def entitlements(
    store_id: uuid.UUID, actor: ActorDep, session: SessionDep, c: ContainerDep, response: Response,
    if_none_match: Annotated[str | None, Header()] = None,
) -> EntitlementsOut | Response:
    actor.check_store(store_id)
    store = await StoreService(session, c.redis).get(store_id, merchant_id=actor.merchant_id)
    access = await EntitlementService(session, c.redis, cache_ttl_s=c.settings.entitlement_cache_ttl_s).access(store)
    if if_none_match and if_none_match.strip() == access.etag:
        return Response(status_code=304, headers={"ETag": access.etag})
    subs = await SubscriptionService(session).for_merchant(store.merchant_id, store.environment)
    response.headers["ETag"] = access.etag
    return EntitlementsOut(
        store_id=access.store_id, environment=access.environment, revision=access.config_version, etag=access.etag,
        connection_status=access.connection_status, installation_status=access.installation_status,
        upgrade_required=access.upgrade_required, subscription_source_is_mock=any(s.source == "mock" for s in subs),
        products={k: product_payload(v) for k, v in access.products.items()}, computed_at=access.computed_at,
    )


# ---------------------------------------------------------------------------------------------- usage (Phase 3F)

usage_router = APIRouter(tags=["merchant", "connector"])
PeriodQuery = Annotated[str | None, Query(pattern=PERIOD_RE)]


class UsageOut(BaseModel):
    period: str
    merchant_id: str
    store_id: str | None
    products: dict[str, dict[str, dict[str, dict[str, object]]]]  # product -> environment -> metric -> totals
    billing_note: str = "Usage counts only. Prices and charging are owned by VaaS (not computed here)."


@usage_router.get("/stores/{store_id}/usage", response_model=UsageOut, summary="Usage for one store (merchant or that store)")
async def store_usage(store_id: uuid.UUID, actor: ActorDep, session: SessionDep, c: ContainerDep, period: PeriodQuery = None) -> UsageOut:
    actor.check_store(store_id)
    store = await StoreService(session, c.redis).get(store_id, merchant_id=actor.merchant_id)
    p = period or period_key()
    data = await UsageMeter(session).summary(store.merchant_id, period=p, store_id=store.id)
    return UsageOut(period=p, merchant_id=str(store.merchant_id), store_id=str(store.id), products=data)


@usage_router.get("/usage", response_model=UsageOut, summary="Merchant-level usage with per-store breakdown")
async def merchant_usage(principal: MerchantDep, session: SessionDep, period: PeriodQuery = None) -> UsageOut:
    p = period or period_key()
    data = await UsageMeter(session).summary(principal.merchant_id, period=p)
    return UsageOut(period=p, merchant_id=str(principal.merchant_id), store_id=None, products=data)
