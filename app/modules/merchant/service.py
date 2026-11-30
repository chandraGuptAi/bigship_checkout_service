from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime

from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import system_context, tenant_scope
from app.core.exceptions import DependencyUnavailable, Forbidden, Unauthenticated
from app.core.principals import MerchantPrincipal
from app.core.redis import key as rkey
from app.core.security import hash_secret
from app.modules.merchant.interfaces import (
    IdentityProvider,
    IdentityUnavailable,
    InvalidMerchantCredentials,
    MerchantIdentity,
)
from app.modules.merchant.models import Merchant


class MerchantService:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get(self, merchant_id: uuid.UUID) -> Merchant | None:
        return await self._session.get(Merchant, merchant_id)

    async def get_or_create_by_ref(self, provider: str, ref: str, **profile: str | None) -> Merchant:
        """Map an external identity to the internal merchant UUID (system context: the tenant is not known yet)."""
        async with system_context(self._session, reason="merchant identity mapping"):
            merchant = await self._session.scalar(
                select(Merchant).where(Merchant.identity_provider == provider, Merchant.bigship_merchant_ref == ref)
            )
            if merchant is None:
                merchant = Merchant(identity_provider=provider, bigship_merchant_ref=ref, kyc_status="unknown")
                self._session.add(merchant)
            for field_name in ("display_name", "profile_ref", "kyc_status"):
                if (value := profile.get(field_name)) is not None:
                    setattr(merchant, field_name, value)
            if profile:
                merchant.identity_synced_at = datetime.now(UTC)
            await self._session.flush()
        return merchant


async def authenticate_merchant(
    session: AsyncSession,
    redis: Redis,
    provider: IdentityProvider,
    token: str,
    *,
    pepper: bytes,
    cache_ttl_s: int,
) -> MerchantPrincipal:
    """Verify a VaaS/BigShip merchant token, map it to a merchant, and bind the transaction to that tenant."""
    cache_key = rkey("idn", hash_secret(token, pepper=pepper, purpose="merchant-token")[:40])
    identity: MerchantIdentity | None = None
    if cache_ttl_s:
        try:
            if raw := await redis.get(cache_key):
                d = json.loads(raw)
                identity = MerchantIdentity(**{**d, "roles": frozenset(d["roles"])})
        except RedisError:
            identity = None  # cache is an optimisation only
    if identity is None:
        try:
            identity = await provider.verify(token)
        except InvalidMerchantCredentials as exc:
            raise Unauthenticated(code="invalid_token", message="The merchant credential is invalid.") from exc
        except IdentityUnavailable as exc:
            raise DependencyUnavailable(fallback=False) from exc
        if cache_ttl_s:
            try:
                await redis.set(cache_key, json.dumps(_identity_dict(identity), default=sorted), ex=cache_ttl_s)
            except RedisError:
                pass

    merchant = await MerchantService(session).get_or_create_by_ref(
        identity.provider,
        identity.bigship_merchant_ref,
        display_name=identity.display_name,
        profile_ref=identity.profile_ref,
        kyc_status=identity.kyc_status,
    )
    if merchant.status != "active":
        raise Forbidden(code="merchant_inactive", message="This merchant account is not active.")
    await tenant_scope(session, merchant.id)
    return MerchantPrincipal(
        merchant_id=merchant.id,
        bigship_merchant_ref=merchant.bigship_merchant_ref,
        user_ref=identity.user_ref,
        identity_provider=identity.provider,
        roles=identity.roles,
    )


def _identity_dict(identity: MerchantIdentity) -> dict[str, object]:
    return {f: getattr(identity, f) for f in MerchantIdentity.__slots__}  # type: ignore[attr-defined]
