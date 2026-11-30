"""Effective store access, computed on the server.

Each product's state is reported as separate facts:

    available        product exists in the catalogue
    purchased        a subscription exists for the merchant in this environment
    licence_valid    that subscription is active (or in an explicitly configured grace period)
    assigned         the product is assigned to this store
    configured       the merchant saved settings for it on this store
    enabled          the merchant switched it on for this store
    implementation_ready   the business module exists (all "pending" in Phase 2)

``licensed`` = purchased ∧ licence_valid ∧ assigned ∧ store connected ∧ installation connected.
``operational`` = licensed ∧ enabled ∧ implementation_ready ∧ connector not below the minimum version.
Configuration can never grant a licence. Paid capabilities are gated on ``licensed`` or ``operational``.
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any

from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.configuration.models import ModuleConfiguration
from app.modules.entitlement.cache import access_key
from app.modules.entitlement.models import Entitlement
from app.modules.plugin_management.models import PluginInstallation, PluginRelease
from app.modules.plugin_management.state import is_connected
from app.modules.store.models import Store
from app.modules.subscription.models import Product, Subscription
from app.modules.subscription.service import is_valid
from app.shared import semver

logger = logging.getLogger("app.entitlement")


@dataclass
class ProductAccess:
    code: str
    name: str
    available: bool
    purchased: bool
    subscription_status: str | None
    licence_valid: bool
    valid_until: str | None
    assigned: bool
    configured: bool
    enabled: bool
    implementation_ready: bool
    licensed: bool
    operational: bool
    reason: str
    features: dict[str, bool] = field(default_factory=dict)
    quota: dict[str, int] = field(default_factory=dict)


@dataclass
class StoreAccess:
    store_id: str
    merchant_id: str
    environment: str
    config_version: int
    connection_status: str
    installation_status: str | None
    plugin_version: str | None
    min_supported_version: str | None
    upgrade_required: bool
    computed_at: str
    products: dict[str, ProductAccess]

    @property
    def etag(self) -> str:
        return f'W/"cv-{self.config_version}"'

    @classmethod
    def from_json(cls, raw: str | bytes) -> StoreAccess:
        d = json.loads(raw)
        d["products"] = {k: ProductAccess(**v) for k, v in d["products"].items()}
        return cls(**d)


async def min_supported_connector_version(session: AsyncSession) -> str | None:
    rows = (
        await session.scalars(
            select(PluginRelease.min_supported_connector_version).where(PluginRelease.status == "published")
        )
    ).all()
    valid = [v for v in rows if semver.is_valid(v)]
    return str(max(semver.Version(v) for v in valid)) if valid else None


class EntitlementService:
    def __init__(self, session: AsyncSession, redis: Redis, *, cache_ttl_s: int) -> None:
        self._session = session
        self._redis = redis
        self._ttl = cache_ttl_s

    async def ensure_assignments(self, store: Store) -> None:
        """On connect, assign every catalogue product to the store (assignment alone grants nothing)."""
        existing = set(
            (await self._session.scalars(select(Entitlement.product_code).where(Entitlement.store_id == store.id))).all()
        )
        now = datetime.now(UTC)
        for code in (await self._session.scalars(select(Product.code))).all():
            if code not in existing:
                self._session.add(
                    Entitlement(merchant_id=store.merchant_id, store_id=store.id, product_code=code, assigned=True, assigned_at=now)
                )
        await self._session.flush()

    async def access(self, store: Store) -> StoreAccess:
        key = access_key(store.id, store.config_version)
        if self._ttl:
            try:
                if raw := await self._redis.get(key):
                    return StoreAccess.from_json(raw)
            except (RedisError, ValueError, TypeError):
                pass
        access, ttl = await self._compute(store)
        if self._ttl and ttl > 0:
            try:
                await self._redis.set(key, json.dumps(asdict(access)), ex=ttl)
            except RedisError:
                logger.warning("entitlement cache write failed")
        return access

    async def _compute(self, store: Store) -> tuple[StoreAccess, int]:
        now = datetime.now(UTC)
        installation = (
            await self._session.get(PluginInstallation, store.current_installation_id) if store.current_installation_id else None
        )
        products = (await self._session.scalars(select(Product).order_by(Product.code))).all()
        subs = (
            await self._session.scalars(
                select(Subscription).where(
                    Subscription.merchant_id == store.merchant_id, Subscription.environment == store.environment
                )
            )
        ).all()
        assignments = {
            e.product_code: e
            for e in (await self._session.scalars(select(Entitlement).where(Entitlement.store_id == store.id))).all()
        }
        configs = {
            c.product_code: c
            for c in (
                await self._session.scalars(select(ModuleConfiguration).where(ModuleConfiguration.store_id == store.id))
            ).all()
        }
        min_supported = await min_supported_connector_version(self._session)
        plugin_version = installation.plugin_version if installation else None
        upgrade_required = bool(
            min_supported and plugin_version and semver.is_valid(plugin_version) and semver.lt(plugin_version, min_supported)
        )
        store_ok = store.connection_status == "connected"
        inst_ok = bool(installation and installation.store_id == store.id and is_connected(installation.status))

        ttl = self._ttl
        out: dict[str, ProductAccess] = {}
        for p in products:
            candidates = [s for s in subs if s.product_code == p.code]
            best = None
            for s in candidates:
                ok, _ = is_valid(s, now)
                if best is None or (ok and not is_valid(best, now)[0]):
                    best = s
            purchased = best is not None
            licence_valid, sub_reason = is_valid(best, now) if best else (False, "not_purchased")
            valid_until_dt = None
            if best and licence_valid:
                valid_until_dt = best.grace_until if sub_reason == "grace" else best.current_period_end
                if valid_until_dt:
                    ttl = min(ttl, max(1, int((valid_until_dt - now).total_seconds())))
            assignment = assignments.get(p.code)
            assigned = bool(assignment and assignment.assigned)
            cfg = configs.get(p.code)
            configured = cfg is not None
            enabled = bool(cfg and cfg.enabled)
            ready = p.implementation_status == "available"
            licensed = purchased and licence_valid and assigned and store_ok and inst_ok
            operational = licensed and enabled and ready and not upgrade_required
            if not purchased:
                reason = "not_purchased"
            elif not licence_valid:
                reason = sub_reason
            elif not assigned:
                reason = "not_assigned_to_store"
            elif not store_ok:
                reason = "store_not_connected"
            elif not inst_ok:
                reason = "installation_not_connected"
            elif not ready:
                reason = "implementation_pending"
            elif not enabled:
                reason = "disabled_by_merchant"
            elif upgrade_required:
                reason = "plugin_upgrade_required"
            else:
                reason = "ok"
            out[p.code] = ProductAccess(
                code=p.code,
                name=p.name,
                available=True,
                purchased=purchased,
                subscription_status=best.status if best else None,
                licence_valid=licence_valid,
                valid_until=valid_until_dt.isoformat() if valid_until_dt else None,
                assigned=assigned,
                configured=configured,
                enabled=enabled,
                implementation_ready=ready,
                licensed=licensed,
                operational=operational,
                reason=reason,
                features=dict(best.features) if best and licence_valid else {},
                quota=dict(best.quota) if best and licence_valid else {},
            )
        access = StoreAccess(
            store_id=str(store.id),
            merchant_id=str(store.merchant_id),
            environment=store.environment,
            config_version=store.config_version,
            connection_status=store.connection_status,
            installation_status=installation.status if installation else None,
            plugin_version=plugin_version,
            min_supported_version=min_supported,
            upgrade_required=upgrade_required,
            computed_at=now.isoformat(),
            products=out,
        )
        return access, ttl


def product_payload(p: ProductAccess) -> dict[str, Any]:
    return asdict(p)
