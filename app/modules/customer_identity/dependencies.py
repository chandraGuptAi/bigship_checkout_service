"""``store+customer`` authentication: a store credential plus a trusted session bound to that same store."""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends, Request

from app.core.dependencies import ContainerDep, SessionDep
from app.core.principals import StorePrincipal
from app.modules.authentication.dependencies import StoreDep
from app.modules.customer_identity.interfaces import CustomerSession
from app.modules.customer_identity.sessions import CustomerSessionInvalid, SessionService

CUSTOMER_SESSION_HEADER = "x-bigship-customer-session"
SHOPPER_IP_HEADER = "x-bigship-shopper-ip"


async def require_customer(request: Request, principal: StoreDep, session: SessionDep, c: ContainerDep) -> CustomerSession:
    token = request.headers.get(CUSTOMER_SESSION_HEADER)
    return await SessionService(session, pepper=c.pepper).resolve(token, store_id=principal.store_id)


async def optional_customer(request: Request, principal: StoreDep, session: SessionDep, c: ContainerDep) -> CustomerSession | None:
    if not request.headers.get(CUSTOMER_SESSION_HEADER):
        return None
    try:
        return await require_customer(request, principal, session, c)
    except CustomerSessionInvalid:
        return None


def shopper_ip(request: Request) -> str | None:
    """Store-asserted shopper IP. Unverifiable, so it only feeds a secondary rate limit (SECURITY_MODEL §8.2)."""
    return request.headers.get(SHOPPER_IP_HEADER)


CustomerDep = Annotated[CustomerSession, Depends(require_customer)]
OptionalCustomerDep = Annotated[CustomerSession | None, Depends(optional_customer)]

__all__ = ["CustomerDep", "OptionalCustomerDep", "StorePrincipal", "require_customer", "shopper_ip"]
