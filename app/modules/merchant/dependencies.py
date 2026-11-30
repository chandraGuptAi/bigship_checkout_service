from __future__ import annotations

from typing import Annotated

from fastapi import Depends, Request

from app.core.dependencies import ContainerDep, SessionDep
from app.core.exceptions import Unauthenticated
from app.core.principals import MerchantPrincipal
from app.modules.merchant.service import authenticate_merchant


def bearer_token(request: Request) -> str:
    auth = request.headers.get("authorization", "")
    scheme, _, token = auth.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise Unauthenticated(headers={"WWW-Authenticate": "Bearer"})
    return token.strip()


async def require_merchant(request: Request, session: SessionDep, container: ContainerDep) -> MerchantPrincipal:
    return await authenticate_merchant(
        session,
        container.redis,
        container.identity_provider,
        bearer_token(request),
        pepper=container.pepper,
        cache_ttl_s=container.settings.identity_cache_ttl_s,
    )


MerchantDep = Annotated[MerchantPrincipal, Depends(require_merchant)]
