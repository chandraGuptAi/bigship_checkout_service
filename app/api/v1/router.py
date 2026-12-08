"""Version 1 API router. Modules are mounted as each phase delivers them (docs/IMPLEMENTATION_PLAN.md)."""

from fastapi import APIRouter

from app.modules.address_fill.router import consent_router
from app.modules.address_fill.router import merchant_router as address_fill_merchant_router
from app.modules.address_fill.router import router as address_fill_router
from app.modules.address_intelligence.router import router as address_intelligence_router
from app.modules.authentication.router import router as connect_router
from app.modules.configuration.router import router as configuration_router
from app.modules.customer_identity.router import merchant_router as customer_sessions_merchant_router
from app.modules.customer_identity.router import router as customer_router
from app.modules.cx_risk.router import router as cx_risk_router
from app.modules.entitlement.router import router as entitlement_router
from app.modules.entitlement.router import usage_router
from app.modules.merchant.auth_router import router as merchant_auth_router
from app.modules.merchant.router import router as merchant_router
from app.modules.onboarding.router import router as onboarding_router
from app.modules.plugin_management.router import router as plugin_router
from app.modules.store.router import router as store_router
from app.modules.webhooks.router import router as webhooks_router

api_router = APIRouter()
api_router.include_router(merchant_auth_router)
api_router.include_router(merchant_router)
api_router.include_router(onboarding_router)
api_router.include_router(store_router)
api_router.include_router(configuration_router)
api_router.include_router(entitlement_router)
api_router.include_router(plugin_router)
api_router.include_router(connect_router)
api_router.include_router(webhooks_router)
# Phase 3: Address Fill
api_router.include_router(customer_router)
api_router.include_router(customer_sessions_merchant_router)
api_router.include_router(address_fill_router)
api_router.include_router(address_fill_merchant_router)
api_router.include_router(consent_router)
api_router.include_router(usage_router)
# Phase 4: Address Intelligence
api_router.include_router(address_intelligence_router)
# Phase 5: CX Risk
api_router.include_router(cx_risk_router)
