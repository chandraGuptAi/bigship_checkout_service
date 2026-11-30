"""Server-side enforcement for paid capabilities. Product routers (Phases 3-5) depend on these."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Literal

from app.core.dependencies import ContainerDep, SessionDep
from app.core.exceptions import EntitlementRequired
from app.core.principals import StorePrincipal
from app.modules.authentication.dependencies import StoreDep
from app.modules.entitlement.service import EntitlementService, StoreAccess
from app.modules.store.service import StoreService

Product = Literal["ADDRESS_FILL", "ADDRESS_INTELLIGENCE", "CX_RISK"]


def require_product(product: Product, *, operational: bool = True) -> Callable[..., Awaitable[StorePrincipal]]:
    """Deny unless the store holds a valid licence (and, by default, the module is operational).

    The connector's local state is irrelevant: the decision is recomputed from the database (or the
    version-keyed cache) on every call.
    """

    async def dependency(principal: StoreDep, session: SessionDep, c: ContainerDep) -> StorePrincipal:
        store = await StoreService(session, c.redis).get(principal.store_id, merchant_id=principal.merchant_id)
        access: StoreAccess = await EntitlementService(session, c.redis, cache_ttl_s=c.settings.entitlement_cache_ttl_s).access(store)
        pa = access.products[product]
        allowed = pa.operational if operational else pa.licensed
        if not allowed:
            raise EntitlementRequired(details=[{"field": "product", "issue": pa.reason}])
        return principal

    return dependency
