"""Onboarding APIs (merchant credential): plans, purchase and the next step of signup -> plan -> store -> verify.

Purchase: the real payment is owned by VaaS (contract pending). Until then only the local MOCK provider can activate a plan,
through the same subscription-event path a signed VaaS webhook uses; elsewhere the endpoint answers ``payment_not_configured``.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Any, Literal

from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict

from app.core.dependencies import ContainerDep, SessionDep
from app.core.exceptions import DependencyUnavailable, NotFound
from app.integrations.bigship_vaas.mock_subscriptions import subscription_event
from app.modules.merchant.dependencies import MerchantDep
from app.modules.merchant.service import MerchantService
from app.modules.onboarding.plans import PLAN_BY_ID, PLANS
from app.modules.store.router import compute_checklist
from app.modules.store.service import StoreService
from app.modules.subscription.service import SubscriptionService, is_valid
from app.modules.webhooks.service import VaasEnvelope, WebhookService

router = APIRouter(tags=["merchant"])


class PurchaseIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    environment: Literal["sandbox", "production"] | None = None  # mock: blank activates both


async def _products(session: Any, merchant_id: Any) -> list[dict[str, Any]]:
    """Best subscription per product (any environment) with the days left."""
    now = datetime.now(UTC)
    best: dict[str, dict[str, Any]] = {}
    for env in ("sandbox", "production"):
        for s in await SubscriptionService(session).for_merchant(merchant_id, env):
            ok, reason = is_valid(s, now)
            end = s.current_period_end
            row = {"code": s.product_code, "active": ok, "reason": reason, "valid_until": end,
                   "days_left": max(0, (end - now).days) if end and ok else 0}
            cur = best.get(s.product_code)
            if cur is None or (ok and not cur["active"]) or (ok and row["days_left"] > cur["days_left"]):
                best[s.product_code] = row
    return sorted(best.values(), key=lambda r: r["code"])


def _mock_payment(c: ContainerDep) -> bool:
    """Local/test only: on with the mock identity, or explicitly with BSC_MOCK_PAYMENTS while logins are real."""
    return not c.settings.is_production_like and (c.settings.identity_provider == "mock" or c.settings.mock_payments)


@router.get("/plans", summary="Plan catalogue with the merchant's current plan state")
async def plans(principal: MerchantDep, session: SessionDep, c: ContainerDep) -> dict[str, Any]:
    return {"plans": list(PLANS), "current": await _products(session, principal.merchant_id),
            "can_purchase_here": _mock_payment(c), "price_is_indicative": True}


@router.post("/plans/{plan_id}/purchase", summary="Buy a plan (local MOCK payment only; real checkout is VaaS)")
async def purchase(plan_id: str, body: PurchaseIn, principal: MerchantDep, session: SessionDep, c: ContainerDep) -> dict[str, Any]:
    plan = PLAN_BY_ID.get(plan_id)
    if plan is None:
        raise NotFound()
    if not _mock_payment(c):
        raise DependencyUnavailable(code="payment_not_configured", message="Plan purchase is completed in VaaS checkout (not connected yet).", fallback=False)
    for env in [body.environment] if body.environment else ["sandbox", "production"]:
        for code in plan["products"]:
            # The event names the buyer's own identity provider, so the plan lands on this merchant (local, bigship or mock).
            event = subscription_event(merchant_ref=principal.bigship_merchant_ref, product_code=code, status="active",
                                       environment=env, period_days=plan["duration_days"], identity_provider=principal.identity_provider)
            raw = json.dumps(event).encode()
            await WebhookService(session, c).process(
                VaasEnvelope.model_validate(event), body_sha256=hashlib.sha256(raw).hexdigest(),
                signed_at=int(event["data"]["version"] // 1_000_000), source_label="mock")
    return {"plan": plan["id"], "duration_days": plan["duration_days"], "products": await _products(session, principal.merchant_id)}


@router.get("/onboarding/status", summary="Where the merchant is: account -> plan -> store -> verified, and the next step")
async def status(principal: MerchantDep, session: SessionDep, c: ContainerDep) -> dict[str, Any]:
    merchant = await MerchantService(session).get(principal.merchant_id)
    products = await _products(session, principal.merchant_id)
    stores = []
    for s in await StoreService(session, c.redis).list(principal.merchant_id, limit=20, after=None):
        ck = await compute_checklist(session, c, principal, s) if s.connection_status == "connected" else {}
        stores.append({"id": s.id, "site_url": s.site_url, "platform": s.platform, "environment": s.environment,
                       "display_name": s.display_name, "connection_status": s.connection_status,
                       "verified": bool(ck.get("store_authorized") and ck.get("connector_active")), "checklist": ck})
    plan_ok = any(p["active"] for p in products)
    connected = any(s["connection_status"] == "connected" for s in stores)
    verified = any(s["verified"] for s in stores)
    nxt = "plan" if not plan_ok else "store" if not connected else "verify" if not verified else "dashboard"
    return {"merchant": {"ref": principal.bigship_merchant_ref, "name": merchant.display_name if merchant else None},
            "steps": {"account": True, "plan": plan_ok, "store": connected, "verified": verified},
            "next": nxt, "products": products, "stores": stores}
