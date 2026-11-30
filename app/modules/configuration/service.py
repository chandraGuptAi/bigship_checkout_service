from __future__ import annotations

from datetime import UTC, datetime

from pydantic import ValidationError
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.exceptions import PreconditionFailed, PreconditionRequired, ValidationFailed
from app.modules.configuration.models import ModuleConfiguration
from app.modules.configuration.schemas import SETTINGS_MODELS, ConfigPatch, ModuleConfigOut, StoreConfigOut
from app.modules.entitlement.service import EntitlementService
from app.modules.store.models import Store
from app.modules.store.service import StoreService


class ConfigurationService:
    def __init__(self, session: AsyncSession, redis: Redis, settings: Settings) -> None:
        self._s = session
        self._redis = redis
        self._settings = settings

    async def document(self, store: Store) -> StoreConfigOut:
        access = await EntitlementService(self._s, self._redis, cache_ttl_s=self._settings.entitlement_cache_ttl_s).access(store)
        rows = {
            r.product_code: r
            for r in (await self._s.scalars(select(ModuleConfiguration).where(ModuleConfiguration.store_id == store.id))).all()
        }
        modules = {}
        for code, model in SETTINGS_MODELS.items():
            row = rows.get(code)
            settings = model.model_validate(row.settings if row else {}).model_dump()
            pa = access.products[code]
            modules[code] = ModuleConfigOut(
                product_code=code, enabled=bool(row and row.enabled), configured=row is not None, settings=settings,
                licensed=pa.licensed, operational=pa.operational,
                implementation_status="available" if pa.implementation_ready else "pending", reason=pa.reason,
            )
        return StoreConfigOut(
            store_id=str(store.id), environment=store.environment, revision=store.config_version, etag=access.etag,
            connection_status=store.connection_status, fallback_policy=store.fallback_policy,
            min_plugin_version=access.min_supported_version, upgrade_required=access.upgrade_required,
            supported_capabilities=dict(store.capabilities), checkout_hooks_active=any(m.operational for m in modules.values()),
            modules=modules, generated_at=datetime.now(UTC),
        )

    async def patch(self, store: Store, patch: ConfigPatch, *, if_match: str | None, actor: str) -> StoreConfigOut:
        if not if_match:
            raise PreconditionRequired()
        if if_match.strip() not in (f'W/"cv-{store.config_version}"', f'"cv-{store.config_version}"'):
            raise PreconditionFailed()
        if patch.fallback_policy:
            store.fallback_policy = patch.fallback_policy
        for code, mp in (patch.modules or {}).items():
            row = await self._s.scalar(
                select(ModuleConfiguration).where(ModuleConfiguration.store_id == store.id, ModuleConfiguration.product_code == code)
            )
            current = dict(row.settings) if row else {}
            merged = {**current, **(mp.settings or {})}
            try:
                validated = SETTINGS_MODELS[code].model_validate(merged).model_dump()
            except ValidationError as exc:
                raise ValidationFailed(
                    details=[{"field": f"modules.{code}.settings." + ".".join(str(p) for p in e["loc"]), "issue": e["type"]} for e in exc.errors()]
                ) from exc
            if code == "ADDRESS_FILL" and validated["trusted_session_days"] > self._settings.trusted_session_max_days:
                raise ValidationFailed(details=[{"field": f"modules.{code}.settings.trusted_session_days", "issue": "exceeds_platform_maximum"}])
            if row is None:
                row = ModuleConfiguration(merchant_id=store.merchant_id, store_id=store.id, product_code=code, enabled=False, settings={}, revision=0)
                self._s.add(row)
            if mp.enabled is not None:
                row.enabled = mp.enabled  # enabling never grants a licence; see EntitlementService
            row.settings = validated
            row.revision = (row.revision or 0) + 1
            row.updated_by = actor[:128]
        await StoreService(self._s, self._redis).bump(store)
        return await self.document(store)
