"""CX Risk APIs (Phase 5).

Store routes (WordPress connector, server-to-server): risk evaluation, order events (placed / cancelled) and the effective
policy. Merchant routes (BigShip credential): verified logistics events (delivered / RTO) and analytics. The policy itself is
changed through the existing store configuration API (``PATCH /stores/{id}/config``, module ``CX_RISK``).

Advisory by default: an evaluation only returns a decision; COD is restricted only when the merchant explicitly enabled
``risk_based_cod_controls``. Prepaid is never restricted. A new customer is INSUFFICIENT_DATA (neutral). Delivery and RTO
outcomes are accepted only from verified logistics sources, never from the store plugin. History never crosses merchants.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query, Response
from pydantic import BaseModel, ConfigDict, Field

from app.core.dependencies import Container, ContainerDep, SessionDep
from app.core.exceptions import ValidationFailed
from app.core.principals import StorePrincipal
from app.core.security import hash_secret
from app.modules.authentication.dependencies import StoreDep
from app.modules.configuration.interfaces import cx_risk_settings
from app.modules.cx_risk import service
from app.modules.entitlement.dependencies import ensure_product, require_product
from app.modules.entitlement.usage import UsageMeter
from app.modules.merchant.dependencies import MerchantDep
from app.modules.order_events.service import OrderEventService, customer_key
from app.modules.store.service import StoreService

PRODUCT = "CX_RISK"
router = APIRouter(prefix="/cx-risk", tags=["cx-risk"])
Operational = Depends(require_product(PRODUCT))
Licensed = Depends(require_product(PRODUCT, operational=False))
Ref = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9._:-]+$")]
EventId = Annotated[str, Field(min_length=8, max_length=100, pattern=r"^[A-Za-z0-9._:-]+$")]
MAX_RANGE_DAYS = 366


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid", str_max_length=254)


class CustomerIn(_In):
    phone: str | None = Field(default=None, max_length=32)
    email: str | None = Field(default=None, max_length=254)


class EvaluateIn(_In):
    eval_ref: Annotated[str, Field(min_length=8, max_length=100, pattern=r"^[A-Za-z0-9._:-]+$")]  # checkout binding or order ref
    customer: CustomerIn
    payment_method: Literal["COD", "PREPAID"] | None = None
    order_ref: Ref | None = None
    address_quality: Literal["HIGH_QUALITY", "NEEDS_ATTENTION", "INCOMPLETE", "UNABLE_TO_ASSESS"] | None = None  # optional signal


class OrderEventIn(_In):
    event_id: EventId
    event_type: Literal["order_placed", "order_cancelled"]
    order_ref: Ref
    occurred_at: datetime | None = None
    customer: CustomerIn | None = None
    payment_method: Literal["COD", "PREPAID"] | None = None
    amount: Decimal | None = Field(default=None, ge=0, max_digits=14, decimal_places=2)
    assessment_id: uuid.UUID | None = None


class LogisticsEventIn(_In):
    store_id: uuid.UUID
    event_id: EventId
    event_type: Literal["delivered", "rto"]
    order_ref: Ref
    occurred_at: datetime | None = None


def _now(v: datetime | None) -> datetime:
    return (v or datetime.now(UTC)).astimezone(UTC) if (v is None or v.tzinfo) else v.replace(tzinfo=UTC)


async def _meter(session: Any, c: Container, p: StorePrincipal, eval_ref: str) -> None:
    key = hash_secret(f"{p.store_id}|{eval_ref}", pepper=c.pepper, purpose="usage-cx")[:48]
    await UsageMeter(session).record(p, product=PRODUCT, metric="risk_evaluation", idempotency_key=f"risk_evaluation:{key}")


@router.post("/evaluate", dependencies=[Operational], summary="Explainable risk level and payment decision (advisory unless COD controls are on)")
async def evaluate(body: EvaluateIn, principal: StoreDep, session: SessionDep, c: ContainerDep) -> dict[str, Any]:
    await _meter(session, c, principal, body.eval_ref)
    settings = await cx_risk_settings(session, principal.store_id)
    key = customer_key(c.pepper, principal.merchant_id, phone=body.customer.phone, email=body.customer.email)
    row, result, decision = await service.evaluate(
        session, merchant_id=principal.merchant_id, store_id=principal.store_id, eval_ref=body.eval_ref, customer=key,
        payment_method=body.payment_method, order_ref=body.order_ref, quality_hint=body.address_quality, settings=settings)
    return {"assessment_id": str(row.id), "risk_level": result.level, "score": result.score, "reasons": result.reasons,
            "rule_version": result.rule_version, "decision": decision}


@router.post("/orders/events", status_code=202, dependencies=[Licensed], summary="Idempotent order event from the store (placed / cancelled)")
async def order_event(body: OrderEventIn, principal: StoreDep, session: SessionDep, c: ContainerDep, response: Response) -> dict[str, Any]:
    key = None
    if body.event_type == "order_placed":
        key = customer_key(c.pepper, principal.merchant_id, phone=body.customer.phone if body.customer else None,
                           email=body.customer.email if body.customer else None)
        if key is None or body.payment_method is None:
            raise ValidationFailed(details=[{"field": "customer", "issue": "phone_or_email_and_payment_method_required"}])
    res = await OrderEventService(session, erp_enabled=bool(getattr(c.erp_adapter, "enabled", False))).ingest(
        merchant_id=principal.merchant_id, store_id=principal.store_id, event_id=body.event_id, event_type=body.event_type,
        order_ref=body.order_ref, occurred_at=_now(body.occurred_at), source="plugin", customer=key, payment_method=body.payment_method,
        amount=body.amount, assessment_id=body.assessment_id)
    if res.replayed:
        response.status_code = 200
    return {"replayed": res.replayed, "applied": res.applied}


@router.get("/policy", dependencies=[Licensed], summary="Effective policy for this store (advisory unless COD controls are enabled)")
async def policy(principal: StoreDep, session: SessionDep) -> dict[str, Any]:
    s = await cx_risk_settings(session, principal.store_id)
    return {**s.model_dump(), "mode": "enforced" if s.risk_based_cod_controls else "advisory"}


@router.post("/logistics/events", status_code=202, summary="Verified delivery / RTO outcome (BigShip ERP or merchant credential)")
async def logistics_event(body: LogisticsEventIn, principal: MerchantDep, session: SessionDep, c: ContainerDep, response: Response) -> dict[str, Any]:
    await ensure_product(session, c, store_id=body.store_id, merchant_id=principal.merchant_id, product=PRODUCT, operational=False)
    res = await OrderEventService(session).ingest(
        merchant_id=principal.merchant_id, store_id=body.store_id, event_id=body.event_id, event_type=body.event_type,
        order_ref=body.order_ref, occurred_at=_now(body.occurred_at), source="merchant")
    if res.replayed:
        response.status_code = 200
    return {"replayed": res.replayed, "applied": res.applied}


@router.get("/analytics/overview", summary="Risk levels, COD restrictions and verified outcomes from persisted data (merchant)")
async def analytics_overview(
    principal: MerchantDep, session: SessionDep, c: ContainerDep, store_id: uuid.UUID | None = None,
    date_from: Annotated[datetime | None, Query(alias="from")] = None, date_to: Annotated[datetime | None, Query(alias="to")] = None,
) -> dict[str, Any]:
    end = _now(date_to)
    start = _now(date_from) if date_from else end - timedelta(days=30)
    if start >= end:
        raise ValidationFailed(details=[{"field": "from", "issue": "must_be_before_to"}])
    if end - start > timedelta(days=MAX_RANGE_DAYS):
        raise ValidationFailed(details=[{"field": "from", "issue": f"range_exceeds_{MAX_RANGE_DAYS}_days"}])
    if store_id is not None:
        await StoreService(session, c.redis).get(store_id, merchant_id=principal.merchant_id)  # another merchant's store: 404
    data = await service.analytics(session, principal.merchant_id, start=start, end=end, store_id=store_id)
    usage = (await UsageMeter(session).summary(principal.merchant_id, period=end.strftime("%Y-%m"), store_id=store_id)).get(PRODUCT, {})
    return {"from": start, "to": end, "store_id": store_id, **data, "usage": usage}
