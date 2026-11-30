"""Address verification adapters for the ``address_fill.interfaces.AddressProvider`` port.

* ``UnavailableAddressProvider`` (default): reports ``unavailable`` and never fabricates evidence. Phase 3 basic
  assistance then relies on local deterministic checks only.
* ``AddressSubscriptionApiProvider``: HTTP adapter for the existing, unmodified ``Address_Subscription_api``
  (``POST /api/v1/address/verify``). Disabled unless explicitly configured, because that service forwards
  address text to external AI and map providers (Gemini, Ola Maps, Photon) and authenticates with a seller's
  BigShip token, for which no service-to-service credential exists yet (Q9, docs/ADDRESS_VAULT_SECURITY.md).
"""

from __future__ import annotations

from typing import Any

from app.core.config import Settings
from app.modules.address_fill.interfaces import ProviderAddress, ProviderResult


class UnavailableAddressProvider:
    name = "none"

    async def check(self, address: ProviderAddress, *, idempotency_key: str) -> ProviderResult:
        return ProviderResult(status="unavailable", provider=self.name)


def build_address_provider(settings: Settings) -> Any:
    if settings.address_provider == "address_subscription_api":
        from app.integrations.address_provider.address_subscription_api import AddressSubscriptionApiProvider

        assert settings.address_provider_base_url and settings.address_provider_token  # enforced by Settings
        return AddressSubscriptionApiProvider(
            base_url=settings.address_provider_base_url,
            token=settings.address_provider_token.get_secret_value(),
            timeout_s=settings.address_provider_timeout_s,
        )
    return UnavailableAddressProvider()
