"""Store configuration contracts. Every product has a strict settings model (unknown keys are rejected).

Settings that the approved decisions forbid are pinned with ``Literal`` so no PATCH can enable them:
cross-merchant address sharing (legal approval pending) is pinned off, and the manual address-entry fallback is
pinned on (customers can always type their address).
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AddressFillSettings(_Strict):
    otp_login: bool = True
    customer_recognition: bool = True
    trusted_sessions: bool = True
    trusted_session_days: int = Field(default=30, ge=1, le=365)  # capped further by BSC_TRUSTED_SESSION_MAX_DAYS
    saved_address_retrieval: bool = True
    address_suggestions: bool = True
    basic_address_assistance: bool = True
    require_customer_confirmation: Literal[True] = True
    manual_entry_fallback: Literal[True] = True
    cross_store_address_reuse: Literal[False] = False  # disabled pending legal/security approval


class AddressIntelligenceSettings(_Strict):
    flag_low_quality_addresses: bool = True  # open a merchant review for order addresses that are not HIGH_QUALITY
    hold_incomplete_addresses: bool = False  # reserved; v0.3.0 connector never holds orders (advisory mode only)
    checkout_assistance: bool = True  # show correction suggestions at checkout (customer must confirm each one)
    order_review: bool = True  # assess the address of each new order for merchant review
    block_checkout_on_low_quality: Literal[False] = False  # strict enforcement is not available (advisory by design)


class CxRiskSettings(_Strict):
    """Advisory by default: the risk level is shown to the merchant and nothing at checkout changes. COD is restricted
    only when ``risk_based_cod_controls`` is switched on. Prepaid is never restricted. New customers are neutral."""

    risk_based_cod_controls: bool = False
    restrict_cod_on: list[Literal["MEDIUM", "HIGH"]] = Field(default_factory=lambda: ["HIGH"], max_length=2)
    prepaid_incentive_on_medium_risk: bool = False  # a message nudging towards prepaid (no price change)
    prepaid_incentive_on_high_risk: bool = False
    prepaid_incentive_text: str = Field(default="Pay online and get priority dispatch.", min_length=1, max_length=120)
    use_address_quality: bool = True  # optional signal from Address Intelligence when it exists; never required
    network_order_history: Literal[False] = False  # cross-merchant history disabled pending approval


SETTINGS_MODELS: dict[str, type[_Strict]] = {
    "ADDRESS_FILL": AddressFillSettings,
    "ADDRESS_INTELLIGENCE": AddressIntelligenceSettings,
    "CX_RISK": CxRiskSettings,
}


class ModulePatch(_Strict):
    enabled: bool | None = None
    settings: dict[str, object] | None = None


class ConfigPatch(_Strict):
    fallback_policy: Literal["allow_all_methods"] | None = None
    modules: dict[Literal["ADDRESS_FILL", "ADDRESS_INTELLIGENCE", "CX_RISK"], ModulePatch] | None = None


class ModuleConfigOut(BaseModel):
    product_code: str
    enabled: bool
    configured: bool
    settings: dict[str, object]
    licensed: bool
    operational: bool
    implementation_status: str
    reason: str


class StoreConfigOut(BaseModel):
    store_id: str
    environment: str
    revision: int
    etag: str
    connection_status: str
    fallback_policy: str
    min_plugin_version: str | None
    upgrade_required: bool
    supported_capabilities: dict[str, bool]
    checkout_hooks_active: bool  # False for all of Phase 2: no checkout behaviour is changed
    modules: dict[str, ModuleConfigOut]
    generated_at: datetime
