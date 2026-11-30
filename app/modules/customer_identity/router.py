"""Customer authentication for Address Fill (store-facing; the shopper's browser talks only to WordPress, ADR-002).

Every route requires a store credential **and** an operational ``ADDRESS_FILL`` entitlement. Customer routes also
require a trusted session issued at the same store. The merchant route revokes every customer session of a store.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import Container, ContainerDep, SessionDep
from app.core.exceptions import FeatureDisabled
from app.modules.audit.interfaces import AuditEntry
from app.modules.audit.service import AuditService
from app.modules.authentication.dependencies import StoreDep
from app.modules.configuration.interfaces import address_fill_settings
from app.modules.customer_identity.dependencies import CustomerDep, OptionalCustomerDep, shopper_ip
from app.modules.customer_identity.otp import OtpInvalid, OtpService
from app.modules.customer_identity.schemas import (
    OtpSendIn,
    OtpSendOut,
    OtpVerifyIn,
    RevokedOut,
    SessionOut,
    SessionRefreshOut,
    SessionStatusOut,
)
from app.modules.customer_identity.service import CustomerIdentityService
from app.modules.customer_identity.sessions import SessionService
from app.modules.entitlement.dependencies import require_product
from app.modules.entitlement.usage import UsageMeter
from app.modules.merchant.dependencies import MerchantDep
from app.modules.store.service import StoreService

router = APIRouter(prefix="/customers", tags=["address-fill"], dependencies=[Depends(require_product("ADDRESS_FILL"))])
merchant_router = APIRouter(prefix="/stores", tags=["merchant"])

# Without trusted sessions the customer stays signed in for this checkout only.
_CHECKOUT_ONLY = timedelta(hours=2)


def _otp(session: AsyncSession, c: Container) -> OtpService:
    return OtpService(session, settings=c.settings, cipher=c.cipher, indexer=c.blind_indexer, limiter=c.rate_limiter,
                      sender=c.otp_sender, pepper=c.pepper)


async def _audit(session, c, principal, action: str, outcome: str = "success", **meta: object) -> None:  # type: ignore[no-untyped-def]
    await AuditService(session, pepper=c.pepper).record(AuditEntry(
        actor_type="customer", actor_id=None, merchant_id=principal.merchant_id, store_id=principal.store_id,
        action=action, resource_type="customer_session", outcome=outcome, metadata=dict(meta),  # type: ignore[arg-type]
    ))


@router.post("/otp/send", response_model=OtpSendOut, status_code=202, summary="Send a one-time code (uniform response)")
async def otp_send(body: OtpSendIn, request: Request, principal: StoreDep, customer: OptionalCustomerDep, session: SessionDep, c: ContainerDep) -> OtpSendOut:
    cfg = await address_fill_settings(session, principal.store_id)
    if not cfg.otp_login:
        raise FeatureDisabled()
    if body.purpose == "reauth" and customer is None:
        raise OtpInvalid()
    meter = UsageMeter(session)

    async def on_usage(metric: str, key: str) -> None:  # runs before delivery, so an exhausted quota sends nothing
        await meter.record(principal, product="ADDRESS_FILL", metric=metric, idempotency_key=key)

    result = await _otp(session, c).send(
        merchant_id=principal.merchant_id, store_id=principal.store_id, phone=body.phone, checkout_session=body.checkout_session,
        purpose=body.purpose, customer=customer, shopper_ip=shopper_ip(request), on_usage=on_usage,
    )
    await _audit(session, c, principal, "customer.otp_sent", purpose=body.purpose)
    return OtpSendOut(challenge_id=result.challenge_id, expires_in_s=result.expires_in_s, resend_after_s=result.resend_after_s)


@router.post("/otp/verify", response_model=SessionOut, summary="Verify the code and start a trusted session at this store")
async def otp_verify(
    body: OtpVerifyIn, request: Request, principal: StoreDep, presented: OptionalCustomerDep, session: SessionDep, c: ContainerDep
) -> SessionOut:
    cfg = await address_fill_settings(session, principal.store_id)
    if not cfg.otp_login:
        raise FeatureDisabled()
    verified = await _otp(session, c).verify(
        store_id=principal.store_id, challenge_id=body.challenge_id, code=body.code, checkout_session=body.checkout_session,
        shopper_ip=shopper_ip(request),
    )
    sessions = SessionService(session, pepper=c.pepper)
    now = datetime.now(UTC)
    if verified.purpose == "reauth":
        # Step-up: the code must have been requested by this very session family.
        if presented is None or presented.family_id != verified.session_family_id:
            raise OtpInvalid()
        token, sess = await sessions.rotate(presented, now=now, reauthenticated=True)
        await _audit(session, c, principal, "customer.reauthenticated")
        return SessionOut(session_token=token, expires_at=sess.expires_at, authenticated_at=sess.authenticated_at,
                          returning_customer=True, trusted=True)

    customer, created = await CustomerIdentityService(session, c.cipher, c.blind_indexer).find_or_create(
        principal.merchant_id, verified.phone_e164, verified_at=now
    )
    if customer.status != "active":
        raise OtpInvalid()
    if presented is not None:
        # Session fixation defence: whatever session the browser carried is replaced, never upgraded.
        await sessions.revoke_family(presented.family_id, reason="replaced_by_login", now=now)
    trusted = cfg.trusted_sessions
    lifetime = timedelta(days=min(cfg.trusted_session_days, c.settings.trusted_session_max_days)) if trusted else _CHECKOUT_ONLY
    token, sess = await sessions.issue(
        merchant_id=principal.merchant_id, store_id=principal.store_id, customer_id=customer.id, lifetime=lifetime, now=now
    )
    await UsageMeter(session).record(principal, product="ADDRESS_FILL", metric="customer_login", idempotency_key=f"customer_login:{body.challenge_id}")
    await _audit(session, c, principal, "customer.login", new_customer=created, trusted=trusted)
    return SessionOut(session_token=token, expires_at=sess.expires_at, authenticated_at=sess.authenticated_at,
                      returning_customer=not created, trusted=trusted)


@router.get("/session", response_model=SessionStatusOut, summary="Customer recognition: is this trusted session valid?")
async def session_status(customer: CustomerDep, c: ContainerDep) -> SessionStatusOut:
    return SessionStatusOut(
        active=True, expires_at=customer.expires_at, authenticated_at=customer.authenticated_at,
        reauthentication_required=not customer.recently_authenticated(datetime.now(UTC), c.settings.customer_reauth_window_s),
    )


@router.post("/session/refresh", response_model=SessionRefreshOut, summary="Rotate the session token (absolute expiry unchanged)")
async def session_refresh(customer: CustomerDep, session: SessionDep, c: ContainerDep) -> SessionRefreshOut:
    token, sess = await SessionService(session, pepper=c.pepper).rotate(customer)
    return SessionRefreshOut(session_token=token, expires_at=sess.expires_at)


@router.post("/session/revoke", status_code=204, summary="Sign the customer out at this store")
async def session_revoke(customer: CustomerDep, principal: StoreDep, session: SessionDep, c: ContainerDep) -> Response:
    await SessionService(session, pepper=c.pepper).revoke_family(customer.family_id, reason="customer_logout")
    await _audit(session, c, principal, "customer.logout")
    return Response(status_code=204)


@merchant_router.post("/{store_id}/customer-sessions/revoke", response_model=RevokedOut, summary="Revoke every customer session of a store")
async def revoke_store_sessions(store_id: uuid.UUID, principal: MerchantDep, session: SessionDep, c: ContainerDep) -> RevokedOut:
    store = await StoreService(session, c.redis).get(store_id, merchant_id=principal.merchant_id)
    n = await SessionService(session, pepper=c.pepper).revoke_all_for_store(store.id, reason="merchant_revoked")
    await AuditService(session, pepper=c.pepper).record(AuditEntry(
        actor_type="merchant_user", actor_id=principal.user_ref, merchant_id=store.merchant_id, store_id=store.id,
        action="store.customer_sessions_revoked", resource_type="store", resource_id=str(store.id), outcome="success",
        metadata={"sessions": n},
    ))
    return RevokedOut(revoked_sessions=n)
