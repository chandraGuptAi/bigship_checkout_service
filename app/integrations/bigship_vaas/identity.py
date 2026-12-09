"""Merchant identity adapters.

* :class:`MockIdentityProvider`: **development and automated tests only**. ``Settings`` refuses it in staging and
  production, and :func:`build_identity_provider` refuses it again at runtime (defence in depth). It accepts tokens
  of the form ``mock-merchant:<REF>[:<role>,<role>]``. All mock identities are labelled ``provider="mock"``.
* :class:`BigShipSanctumIdentityProvider`: calls the existing BigShip profile API. The contract below comes from
  ``Address_Subscription_api``'s documented integration (Laravel Sanctum token → ``GET /api/get-user-profile``,
  ``data.user_profile_data.cust_id``). It is **not verified for VaaS** (REQUIREMENTS Q2/Q3) and has no live test.
"""

from __future__ import annotations

import re
from typing import Any

import httpx

from app.core.config import Settings
from app.modules.merchant.interfaces import (
    IdentityProvider,
    IdentityUnavailable,
    InvalidMerchantCredentials,
    MerchantIdentity,
    MerchantProfile,
)

_MOCK_RE = re.compile(r"^mock-merchant:([A-Za-z0-9_-]{2,64})(?::([a-z_,]{1,128}))?$")


class MockIdentityProvider:
    name = "mock"

    def __init__(self, settings: Settings) -> None:
        if settings.is_production_like:
            raise RuntimeError("the mock identity provider cannot be used outside local/test")

    async def verify(self, token: str) -> MerchantIdentity:
        m = _MOCK_RE.match(token or "")
        if not m:
            raise InvalidMerchantCredentials()
        ref = m.group(1)
        roles = frozenset(r for r in (m.group(2) or "owner").split(",") if r)
        return MerchantIdentity(
            provider="mock",
            bigship_merchant_ref=ref,
            user_ref=f"mock-user:{ref}",
            display_name=f"Mock Merchant {ref}",
            profile_ref=f"mock-profile:{ref}",
            kyc_status="verified",
            roles=roles,
        )

    async def profile(self, token: str) -> MerchantProfile:
        ref = (await self.verify(token)).bigship_merchant_ref
        return MerchantProfile(first_name="Mock", last_name=f"User {ref}", email=f"{ref.lower()}@example.test",
                               mobile="9000000000", business_name=f"Mock Merchant {ref}")


def _text(profile: dict[str, Any], *keys: str) -> str | None:
    """First non-empty value among ``keys`` (BigShip fills either the personal or the company field)."""
    for k in keys:
        v = profile.get(k)
        if v is not None and str(v).strip() and str(v).strip().lower() not in ("null", "none"):
            return str(v).strip()
    return None


def profile_from_bigship(data: dict[str, Any]) -> MerchantProfile:
    """Map BigShip ``data.user_profile_data`` (same fields Ai_Box_Service reads) to a :class:`MerchantProfile`."""
    return MerchantProfile(
        first_name=_text(data, "first_name", "firstName"),
        last_name=_text(data, "last_name", "lastName"),
        email=_text(data, "email_id", "EmailID", "email", "company_email_id"),
        mobile=_text(data, "mobile_no", "mobileNumber", "mobile", "company_mobile_no"),
        business_name=_text(data, "company_name", "business_name"),
        website=_text(data, "company_website_url", "website"),
    )


class BigShipSanctumIdentityProvider:
    name = "bigship"

    def __init__(self, base_url: str, *, timeout_s: float) -> None:
        self._base = base_url.rstrip("/")
        self._timeout = httpx.Timeout(timeout_s, connect=min(2.0, timeout_s))

    async def _user_profile(self, token: str) -> dict[str, Any]:
        if not token or len(token) > 512:
            raise InvalidMerchantCredentials()
        try:
            async with httpx.AsyncClient(timeout=self._timeout, follow_redirects=False) as client:
                r = await client.get(
                    f"{self._base}/api/get-user-profile",
                    headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
                )
        except httpx.HTTPError as exc:
            raise IdentityUnavailable() from exc
        if r.status_code in (401, 403):
            raise InvalidMerchantCredentials()
        if r.status_code != 200:
            raise IdentityUnavailable()
        try:
            data = r.json()["data"]["user_profile_data"]
            if not isinstance(data, dict):
                raise TypeError("user_profile_data")
        except (ValueError, KeyError, TypeError) as exc:
            raise IdentityUnavailable() from exc
        return data

    async def verify(self, token: str) -> MerchantIdentity:
        data = await self._user_profile(token)
        try:
            cust_id = str(data["cust_id"])
        except KeyError as exc:
            raise IdentityUnavailable() from exc
        return MerchantIdentity(
            provider="bigship",
            bigship_merchant_ref=cust_id,
            user_ref=f"bigship-user:{cust_id}",  # sub-user mapping is unresolved (Q3): owner-only until then
            display_name=None,
            roles=frozenset({"owner"}),
        )

    async def profile(self, token: str) -> MerchantProfile:
        return profile_from_bigship(await self._user_profile(token))


SESSION_AUDIENCE = "merchant-session"
SESSION_TYPE = "merchant_session"


class LocalAwareIdentityProvider:
    """Accepts sessions this service issued to its own accounts (signed JWTs), and hands every other token to the real
    provider (mock / BigShip Sanctum). A JWT that fails verification is rejected, never passed on."""

    def __init__(self, inner: IdentityProvider, tokens: Any) -> None:
        self._inner = inner
        self._tokens = tokens
        self.name = inner.name

    async def verify(self, token: str) -> MerchantIdentity:
        if token.startswith("eyJ") and token.count(".") == 2:
            from app.core.security import TokenError

            try:
                claims = self._tokens.verify(token, audience=SESSION_AUDIENCE, token_type=SESSION_TYPE)
            except TokenError as exc:
                raise InvalidMerchantCredentials() from exc
            ref = str(claims["sub"])
            return MerchantIdentity(
                provider="local",
                bigship_merchant_ref=ref,
                user_ref=f"local-user:{ref}",
                display_name=claims.get("biz"),
                kyc_status="not_started",
                roles=frozenset({"owner"}),
            )
        return await self._inner.verify(token)

    async def profile(self, token: str) -> MerchantProfile:
        """Profiles of this service's own accounts are read from ``merchant_accounts`` by the caller, not here."""
        return await self._inner.profile(token)


def build_identity_provider(settings: Settings) -> IdentityProvider:
    if settings.identity_provider == "mock":
        return MockIdentityProvider(settings)
    assert settings.bigship_identity_base_url
    return BigShipSanctumIdentityProvider(settings.bigship_identity_base_url, timeout_s=settings.outbound_timeout_s)
