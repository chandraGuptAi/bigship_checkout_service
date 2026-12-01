"""Merchant-facing store management. Store IDs are always resolved within the authenticated merchant's tenant."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Query
from pydantic import BaseModel

from app.core.dependencies import ContainerDep, SessionDep
from app.modules.authentication.service import ConnectService
from app.modules.entitlement.service import EntitlementService
from app.modules.merchant.dependencies import MerchantDep
from app.modules.plugin_management.models import PluginInstallation
from app.modules.plugin_management.service import DownloadService, installation_health
from app.modules.store.service import StoreService
from app.modules.subscription.service import SubscriptionService

router = APIRouter(prefix="/stores", tags=["merchant"])


class StoreOut(BaseModel):
    id: uuid.UUID
    merchant_id: uuid.UUID
    platform: str
    environment: str
    site_url: str
    display_name: str | None
    connection_status: str
    installation_id: uuid.UUID | None
    credential_family_id: uuid.UUID | None
    capabilities: dict[str, bool]
    config_version: int
    fallback_policy: str
    last_heartbeat_at: datetime | None
    connected_at: datetime | None
    disconnected_at: datetime | None
    created_at: datetime
    updated_at: datetime


class StoreListOut(BaseModel):
    items: list[StoreOut]
    next_cursor: str | None


class ChecklistOut(BaseModel):
    store_id: uuid.UUID
    items: dict[str, bool]
    complete: bool


def _out(s) -> StoreOut:  # type: ignore[no-untyped-def]
    return StoreOut(
        id=s.id, merchant_id=s.merchant_id, platform=s.platform, environment=s.environment, site_url=s.site_url,
        display_name=s.display_name, connection_status=s.connection_status, installation_id=s.current_installation_id,
        credential_family_id=s.current_credential_family_id, capabilities=s.capabilities, config_version=s.config_version,
        fallback_policy=s.fallback_policy, last_heartbeat_at=s.last_heartbeat_at, connected_at=s.connected_at,
        disconnected_at=s.disconnected_at, created_at=s.created_at, updated_at=s.updated_at,
    )


@router.get("", response_model=StoreListOut)
async def list_stores(
    principal: MerchantDep, session: SessionDep, c: ContainerDep,
    limit: Annotated[int, Query(ge=1, le=200)] = 50, cursor: uuid.UUID | None = None,
) -> StoreListOut:
    rows = await StoreService(session, c.redis).list(principal.merchant_id, limit=limit + 1, after=cursor)
    page = list(rows[:limit])
    return StoreListOut(items=[_out(s) for s in page], next_cursor=str(page[-1].id) if len(rows) > limit else None)


@router.get("/{store_id}", response_model=StoreOut)
async def get_store(store_id: uuid.UUID, principal: MerchantDep, session: SessionDep, c: ContainerDep) -> StoreOut:
    return _out(await StoreService(session, c.redis).get(store_id, merchant_id=principal.merchant_id))


@router.post("/{store_id}/disconnect", response_model=StoreOut, summary="Disconnect: revoke credentials, installation DISCONNECTED")
async def disconnect(store_id: uuid.UUID, principal: MerchantDep, session: SessionDep, c: ContainerDep) -> StoreOut:
    store = await StoreService(session, c.redis).get(store_id, merchant_id=principal.merchant_id)
    await ConnectService(session, c).disconnect_store(store, reason="merchant_disconnect", actor_type="merchant_user", actor_id=principal.user_ref)
    return _out(store)


@router.get("/{store_id}/activation-checklist", response_model=ChecklistOut, summary="R-M4 onboarding checklist (computed)")
async def activation_checklist(store_id: uuid.UUID, principal: MerchantDep, session: SessionDep, c: ContainerDep) -> ChecklistOut:
    store = await StoreService(session, c.redis).get(store_id, merchant_id=principal.merchant_id)
    items = await compute_checklist(session, c, principal, store)
    return ChecklistOut(store_id=store.id, items=items, complete=all(items.values()))


async def compute_checklist(session, c, principal, store) -> dict[str, bool]:  # type: ignore[no-untyped-def]
    """Activation checklist for one store (also used by the onboarding status)."""
    access =await EntitlementService(session, c.redis, cache_ttl_s=c.settings.entitlement_cache_ttl_s).access(store)
    inst = await session.get(PluginInstallation, store.current_installation_id) if store.current_installation_id else None
    health = (
        installation_health(inst, now=datetime.now(UTC), stale_after=timedelta(hours=c.settings.heartbeat_stale_after_h),
                            min_supported=access.min_supported_version)
        if inst else "not_connected"
    )
    return {
        "account_ready": True,
        "product_purchased": await SubscriptionService(session).has_valid(principal.merchant_id, store.environment),
        "connector_downloaded": await DownloadService(session, pepper=c.pepper, ttl_s=1).merchant_has_downloaded(principal.merchant_id),
        "store_authorized": store.connection_status == "connected",
        "entitlement_verified": any(p.licensed for p in access.products.values()),
        "modules_configured": any(p.configured for p in access.products.values()),
        "heartbeat_received": health in ("healthy", "degraded"),
        "connector_active": bool(inst and inst.status == "ACTIVE"),
    }
