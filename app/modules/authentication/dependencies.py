"""Connector (store) authentication, plus helpers for routes that accept either a merchant or a store principal."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Annotated

import jwt
from fastapi import Depends, Request
from redis.exceptions import RedisError

from app.core.database import tenant_scope
from app.core.dependencies import ContainerDep, SessionDep
from app.core.exceptions import DependencyUnavailable, Forbidden, NotFound, Unauthenticated
from app.core.principals import MerchantPrincipal, StorePrincipal
from app.core.redis import key as rkey
from app.core.security import TokenError
from app.modules.merchant.dependencies import bearer_token
from app.modules.merchant.service import authenticate_merchant
from app.shared.url_safety import UnsafeUrlError, normalise_site_url

CONNECTOR_AUDIENCE = "bsc-connector"
ACCESS_TOKEN_TYPE = "at+jwt"  # noqa: S105  (JWT typ header, not a secret)
SITE_HEADER = "x-bigship-site"


def deny_key(family_id: uuid.UUID | str) -> str:
    return rkey("deny", "fam", str(family_id))


def _looks_like_jwt(token: str) -> bool:
    return token.count(".") == 2 and token.startswith("eyJ")


def _is_store_token(token: str) -> bool:
    """Routing only: does this JWT claim to be a connector access token?

    Merchant credentials can be JWTs too (this service's signup session JWT, or a BigShip login token), so the shape alone
    is not enough. The audience is read without verification just to pick the path; that path then verifies the token
    in full, so a forged claim only reaches a verifier that rejects it.
    """
    if not _looks_like_jwt(token):
        return False
    try:
        claims = jwt.decode(token, options={"verify_signature": False})
    except jwt.PyJWTError:
        return False
    aud = claims.get("aud")
    return aud == CONNECTOR_AUDIENCE or (isinstance(aud, list) and CONNECTOR_AUDIENCE in aud)


async def authenticate_store(request: Request, session, container, token: str) -> StorePrincipal:  # type: ignore[no-untyped-def]
    try:
        claims = container.tokens.verify(token, audience=CONNECTOR_AUDIENCE, token_type=ACCESS_TOKEN_TYPE)
    except TokenError as exc:
        raise Unauthenticated(code=exc.code, message="The store credential is invalid or expired.") from exc
    try:
        store_id = uuid.UUID(claims["store_id"])
        merchant_id = uuid.UUID(claims["merchant_id"])
        installation_id = uuid.UUID(claims["installation_id"])
        family_id = uuid.UUID(claims["fam"])
        site_claim = str(claims["site"])
        env = str(claims["env"])
    except (KeyError, ValueError) as exc:
        raise Unauthenticated(code="invalid_token") from exc

    # Revocation is checked on every call. If Redis is down we cannot prove the token is not revoked: fail closed
    # with a fallback signal so the connector keeps the normal checkout.
    try:
        if await container.redis.exists(deny_key(family_id)):
            raise Unauthenticated(code="token_revoked", message="The store credential has been revoked.")
    except RedisError as exc:
        raise DependencyUnavailable() from exc

    # Clone protection: a copied database (staging clone) presents the same token from a different site URL.
    presented = request.headers.get(SITE_HEADER, "")
    try:
        canonical = normalise_site_url(presented, allow_http=container.settings.allow_http_store_urls).canonical
    except UnsafeUrlError:
        canonical = None
    if canonical != site_claim:
        raise Forbidden(
            code="site_mismatch",
            message="This credential belongs to a different site. Reconnect this site to BigShip.",
            details=[{"field": "X-BigShip-Site", "issue": "reauthorization_required"}],
            fallback=True,
        )

    await tenant_scope(session, merchant_id)
    return StorePrincipal(
        store_id=store_id,
        merchant_id=merchant_id,
        installation_id=installation_id,
        family_id=family_id,
        environment=env,
        scopes=frozenset(str(claims.get("scope", "")).split()),
        jti=str(claims["jti"]),
    )


async def require_store(request: Request, session: SessionDep, container: ContainerDep) -> StorePrincipal:
    return await authenticate_store(request, session, container, bearer_token(request))


@dataclass(frozen=True, slots=True)
class Actor:
    merchant: MerchantPrincipal | None = None
    store: StorePrincipal | None = None

    @property
    def merchant_id(self) -> uuid.UUID:
        if self.merchant:
            return self.merchant.merchant_id
        assert self.store
        return self.store.merchant_id

    def check_store(self, store_id: uuid.UUID) -> None:
        """A store credential may only address its own store; other stores look non-existent."""
        if self.store and self.store.store_id != store_id:
            raise NotFound()

    @property
    def label(self) -> str:
        return self.merchant.user_ref if self.merchant else f"store:{self.store.store_id}"  # type: ignore[union-attr]


async def require_actor(request: Request, session: SessionDep, container: ContainerDep) -> Actor:
    token = bearer_token(request)
    if _is_store_token(token):
        return Actor(store=await authenticate_store(request, session, container, token))
    merchant = await authenticate_merchant(
        session,
        container.redis,
        container.identity_provider,
        token,
        pepper=container.pepper,
        cache_ttl_s=container.settings.identity_cache_ttl_s,
    )
    return Actor(merchant=merchant)


StoreDep = Annotated[StorePrincipal, Depends(require_store)]
ActorDep = Annotated[Actor, Depends(require_actor)]
