"""Merchant module public interface: the identity-provider port and its value types."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol


@dataclass(frozen=True, slots=True)
class MerchantIdentity:
    """What an identity provider asserts about the bearer of a merchant token."""

    provider: str  # "mock" | "bigship"
    bigship_merchant_ref: str
    user_ref: str
    display_name: str | None = None
    profile_ref: str | None = None
    kyc_status: str = "unknown"
    roles: frozenset[str] = field(default_factory=frozenset)


@dataclass(frozen=True, slots=True)
class MerchantProfile:
    """The person behind a merchant token, as the identity provider describes them. Personal data: never logged or cached."""

    first_name: str | None = None
    last_name: str | None = None
    email: str | None = None
    mobile: str | None = None
    business_name: str | None = None
    website: str | None = None


class InvalidMerchantCredentials(Exception):
    """The token is not valid for any merchant."""


class IdentityUnavailable(Exception):
    """The identity provider could not be reached or answered unexpectedly."""


class IdentityProvider(Protocol):
    name: str

    async def verify(self, token: str) -> MerchantIdentity: ...

    async def profile(self, token: str) -> MerchantProfile: ...
