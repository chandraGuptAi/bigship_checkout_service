"""Store connection endpoints.

Auth boundaries:
* initiate, token, refresh: called **server-side by the WordPress plugin**, never by browser JavaScript.
  initiate is pre-authentication (installation UID + PKCE) and rate-limited; token and refresh authenticate with
  the grant itself.
* GET/POST /connect/authorize: **merchant**-authenticated (VaaS consent screen; mocked locally).
* revoke: **store**-authenticated.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

from app.core.dependencies import ContainerDep, SessionDep, client_ip_hash
from app.modules.authentication.dependencies import StoreDep
from app.modules.authentication.service import ConnectService, IssuedTokens
from app.modules.merchant.dependencies import MerchantDep
from app.modules.subscription.service import SubscriptionService

router = APIRouter(prefix="/connect", tags=["connector"])


class InitiateIn(BaseModel):
    installation_uid: uuid.UUID
    site_url: str = Field(max_length=2048)
    redirect_uri: str = Field(max_length=2048)
    code_challenge: str = Field(min_length=43, max_length=43)
    code_challenge_method: Literal["S256"]
    state: str = Field(min_length=16, max_length=128)
    environment: Literal["sandbox", "production"] = "sandbox"


class InitiateOut(BaseModel):
    connect_request_id: uuid.UUID
    authorize_url: str
    expires_at: datetime


class ConnectRequestOut(BaseModel):
    connect_request_id: uuid.UUID
    site_url: str
    environment: str
    requested_scopes: list[str]
    installation: dict[str, object]
    merchant_products: list[dict[str, object]]
    expires_at: datetime
    identity_is_mock: bool


class DecisionIn(BaseModel):
    connect_request_id: uuid.UUID
    decision: Literal["approve", "deny"]
    store_name: str | None = Field(default=None, max_length=200)


class DecisionOut(BaseModel):
    redirect_to: str


class TokenIn(BaseModel):
    grant_type: Literal["authorization_code"]
    code: str = Field(min_length=20, max_length=128)
    code_verifier: str = Field(min_length=43, max_length=128)
    installation_uid: uuid.UUID
    redirect_uri: str = Field(max_length=2048)


class RefreshIn(BaseModel):
    grant_type: Literal["refresh_token"]
    refresh_token: str = Field(min_length=20, max_length=128)
    installation_uid: uuid.UUID
    site_url: str = Field(max_length=2048)


class TokenOut(BaseModel):
    access_token: str
    token_type: Literal["Bearer"] = "Bearer"  # noqa: S105
    expires_in: int
    refresh_token: str
    refresh_expires_at: datetime
    store_id: uuid.UUID
    environment: str
    scope: str
    webhook_secret: str | None = None


def _out(t: IssuedTokens) -> TokenOut:
    return TokenOut(
        access_token=t.access_token, expires_in=t.expires_in, refresh_token=t.refresh_token,
        refresh_expires_at=t.refresh_expires_at, store_id=t.store_id, environment=t.environment, scope=t.scope,
        webhook_secret=t.webhook_secret,
    )


@router.post("/initiate", response_model=InitiateOut, status_code=201, summary="Plugin starts a connection (PKCE S256)")
async def initiate(body: InitiateIn, request: Request, session: SessionDep, c: ContainerDep) -> InitiateOut:
    await c.rate_limiter.enforce("connect_initiate", client_ip_hash(request), limit=20, window_s=60)
    await c.rate_limiter.enforce("connect_initiate_inst", str(body.installation_uid), limit=10, window_s=600)
    req = await ConnectService(session, c).initiate(**body.model_dump())
    sep = "&" if "?" in c.settings.vaas_connect_url else "?"
    return InitiateOut(
        connect_request_id=req.id, authorize_url=f"{c.settings.vaas_connect_url}{sep}connect_request_id={req.id}", expires_at=req.expires_at
    )


@router.get("/authorize", response_model=ConnectRequestOut, tags=["merchant"], summary="Consent-screen data for a connect request")
async def authorize_view(connect_request_id: uuid.UUID, principal: MerchantDep, session: SessionDep, c: ContainerDep) -> ConnectRequestOut:
    req, inst = await ConnectService(session, c).describe(connect_request_id)
    subs = await SubscriptionService(session).for_merchant(principal.merchant_id, req.environment)
    return ConnectRequestOut(
        connect_request_id=req.id,
        site_url=req.site_url,
        environment=req.environment,
        requested_scopes=["connector"],
        installation={
            "platform": inst.platform, "platform_version": inst.platform_version,
            "plugin_version": inst.plugin_version, "wp_version": inst.wp_version, "wc_version": inst.wc_version,
            "php_version": inst.php_version, "classic_checkout": inst.supports_classic,
            "checkout_blocks": inst.supports_blocks, "hpos": inst.hpos_enabled,
        },
        merchant_products=[{"product_code": s.product_code, "status": s.status, "source": s.source} for s in subs],
        expires_at=req.expires_at,
        identity_is_mock=principal.identity_provider == "mock",
    )


@router.post("/authorize", response_model=DecisionOut, tags=["merchant"], summary="Merchant approves or denies the store")
async def authorize_decide(body: DecisionIn, principal: MerchantDep, session: SessionDep, c: ContainerDep) -> DecisionOut:
    redirect_to = await ConnectService(session, c).decide(
        request_id=body.connect_request_id, approve=body.decision == "approve", principal=principal, store_name=body.store_name
    )
    return DecisionOut(redirect_to=redirect_to)


@router.post("/token", response_model=TokenOut, summary="Exchange a single-use code (server-side only)")
async def token(body: TokenIn, request: Request, session: SessionDep, c: ContainerDep) -> TokenOut:
    await c.rate_limiter.enforce("connect_token", str(body.installation_uid), limit=10, window_s=60)
    return _out(await ConnectService(session, c).exchange(
        code=body.code, code_verifier=body.code_verifier, installation_uid=body.installation_uid, redirect_uri=body.redirect_uri
    ))


@router.post("/refresh", response_model=TokenOut, summary="Rotate the refresh token (reuse revokes the family)")
async def refresh(body: RefreshIn, session: SessionDep, c: ContainerDep) -> TokenOut:
    await c.rate_limiter.enforce("connect_refresh", str(body.installation_uid), limit=30, window_s=60)
    return _out(await ConnectService(session, c).refresh(
        refresh_token=body.refresh_token, installation_uid=body.installation_uid, site_url=body.site_url
    ))


@router.post("/revoke", status_code=204, summary="Connector disconnects itself and revokes its credentials")
async def revoke(principal: StoreDep, session: SessionDep, c: ContainerDep) -> None:
    await ConnectService(session, c).revoke_for_principal(principal)
