"""Public interface of ``configuration`` for product modules: validated per-store settings, read-only."""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.configuration.models import ModuleConfiguration
from app.modules.configuration.schemas import AddressFillSettings, AddressIntelligenceSettings, CxRiskSettings


async def address_fill_settings(session: AsyncSession, store_id: uuid.UUID) -> AddressFillSettings:
    """The store's Address Fill settings (defaults when never saved). Strictly validated, so pinned values hold."""
    raw = await session.scalar(
        select(ModuleConfiguration.settings).where(
            ModuleConfiguration.store_id == store_id, ModuleConfiguration.product_code == "ADDRESS_FILL"
        )
    )
    return AddressFillSettings.model_validate(raw or {})


async def address_intelligence_settings(session: AsyncSession, store_id: uuid.UUID) -> AddressIntelligenceSettings:
    """The store's Address Intelligence settings (defaults when never saved). Advisory-only values are pinned."""
    raw = await session.scalar(
        select(ModuleConfiguration.settings).where(
            ModuleConfiguration.store_id == store_id, ModuleConfiguration.product_code == "ADDRESS_INTELLIGENCE"
        )
    )
    return AddressIntelligenceSettings.model_validate(raw or {})


async def cx_risk_settings(session: AsyncSession, store_id: uuid.UUID) -> CxRiskSettings:
    """The store's CX Risk policy (defaults when never saved): advisory, no COD restriction until explicitly enabled."""
    raw = await session.scalar(
        select(ModuleConfiguration.settings).where(
            ModuleConfiguration.store_id == store_id, ModuleConfiguration.product_code == "CX_RISK"
        )
    )
    return CxRiskSettings.model_validate(raw or {})
