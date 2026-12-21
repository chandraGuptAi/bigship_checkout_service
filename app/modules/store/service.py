from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime

from redis.asyncio import Redis
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import system_context
from app.core.exceptions import Conflict, NotFound
from app.modules.entitlement.cache import invalidate
from app.modules.store.models import Store
from app.shared.url_safety import SiteUrl


class StoreOwnedByAnotherMerchant(Conflict):
    code = "store_owned_by_another_merchant"
    message = "This store is connected to a different BigShip account. Disconnect it there first."


class StoreService:
    def __init__(self, session: AsyncSession, redis: Redis) -> None:
        self._session = session
        self._redis = redis

    async def get(self, store_id: uuid.UUID, *, merchant_id: uuid.UUID) -> Store:
        """Tenant-checked read. RLS hides other merchants' rows; the explicit filter keeps the app layer honest too."""
        store = await self._session.scalar(select(Store).where(Store.id == store_id, Store.merchant_id == merchant_id))
        if store is None:
            raise NotFound()
        return store

    async def list(self, merchant_id: uuid.UUID, *, limit: int = 50, after: uuid.UUID | None = None) -> Sequence[Store]:
        stmt = select(Store).where(Store.merchant_id == merchant_id).order_by(Store.id).limit(min(limit, 200))
        if after:
            stmt = stmt.where(Store.id > after)
        return (await self._session.scalars(stmt)).all()

    async def find_or_create_for_approval(
        self, *, merchant_id: uuid.UUID, environment: str, site: SiteUrl, platform: str = "woocommerce"
    ) -> Store:
        """Ownership verification before issuing a code: a live store belongs to exactly one merchant."""
        async with system_context(self._session, reason="store ownership check across merchants"):
            owner = await self._session.scalar(
                select(Store.merchant_id).where(
                    Store.environment == environment,
                    Store.site_url == site.canonical,
                    Store.connection_status.in_(("connected", "suspended")),
                )
            )
        if owner is not None and owner != merchant_id:
            raise StoreOwnedByAnotherMerchant()
        store = await self._session.scalar(
            select(Store).where(
                Store.merchant_id == merchant_id, Store.environment == environment, Store.site_url == site.canonical
            )
        )
        if store is None:
            store = Store(
                merchant_id=merchant_id,
                environment=environment,
                site_url=site.canonical,
                site_host=site.host,
                platform=platform,
                connection_status="pending",
                config_version=1,
            )
            self._session.add(store)
            await self._session.flush()
        elif store.platform != platform:
            if store.connection_status in ("connected", "suspended"):
                raise Conflict(code="platform_mismatch", message="Disconnect the store before connecting it from another platform.")
            store.platform = platform  # the site moved to another shop system (e.g. WooCommerce -> Bagisto)
            await self._session.flush()
        return store

    async def mark_connected(
        self, store: Store, *, installation_id: uuid.UUID, family_id: uuid.UUID, capabilities: dict[str, bool]
    ) -> None:
        now = datetime.now(UTC)
        store.connection_status = "connected"
        store.connected_at = now
        store.disconnected_at = None
        store.current_installation_id = installation_id
        store.current_credential_family_id = family_id
        store.capabilities = capabilities
        await self.bump(store)

    async def mark_disconnected(self, store: Store) -> None:
        store.connection_status = "disconnected"
        store.disconnected_at = datetime.now(UTC)
        store.current_credential_family_id = None
        await self.bump(store)

    async def bump(self, store: Store) -> int:
        """Increment the configuration revision (ETag) and drop cached access for the store."""
        store.config_version = (store.config_version or 1) + 1
        await self._session.flush()
        await invalidate(self._redis, [store.id])
        return store.config_version

    async def bump_all_for_merchant(self, merchant_id: uuid.UUID, environment: str | None = None) -> list[uuid.UUID]:
        stmt = update(Store).where(Store.merchant_id == merchant_id)
        if environment:
            stmt = stmt.where(Store.environment == environment)
        result = await self._session.execute(
            stmt.values(config_version=Store.config_version + 1).returning(Store.id)
        )
        ids = list(result.scalars())
        await invalidate(self._redis, ids)
        return ids
