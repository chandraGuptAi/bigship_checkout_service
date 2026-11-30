"""Public interface of ``address_fill``: DTOs and the address-provider port.

The port is owned here for Phase 3 basic assistance and will be shared with ``address_intelligence`` in Phase 4.
Providers report evidence; they never invent PINs, localities or corrections.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal, Protocol

ProviderStatus = Literal["verified", "needs_attention", "unable_to_verify", "unavailable"]


@dataclass(frozen=True, slots=True)
class ProviderAddress:
    line1: str
    line2: str | None
    landmark: str | None
    city: str
    state: str  # display name, e.g. "Maharashtra"
    pincode: str
    country: str = "IN"


@dataclass(frozen=True, slots=True)
class ProviderResult:
    status: ProviderStatus
    provider: str
    suggestion: dict[str, str] | None = None  # only fields the provider has evidence for; never applied silently
    sources: list[str] = field(default_factory=list)


class AddressProvider(Protocol):
    name: str

    async def check(self, address: ProviderAddress, *, idempotency_key: str) -> ProviderResult: ...
