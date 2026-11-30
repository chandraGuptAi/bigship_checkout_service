"""Adapter for the existing ``Address_Subscription_api`` (read-only reuse; that service is not modified, D4).

Contract inspected on 2026-11-30 (``Address_Subscription_api/app/main.py``, ``schemas.py``):

    POST {base}/api/v1/address/verify        Authorization: Bearer <token>
    body  {address (1-500), landmark?, pincode, city?, state?, country: "IN", idempotency_key? (8-100)}
    200   {verification_id, status: VERIFIED|LIKELY_VALID|NEEDS_REVIEW|INVALID, score, grade, message,
           suggested_address?: {address, landmark, locality, city, state, pincode}, is_corrected, sources_used}
    err   {"error": {"code", "message", "action"?}}  401/403/409/422/503/500

Mapping: VERIFIED and LIKELY_VALID -> verified; NEEDS_REVIEW and INVALID -> needs_attention; any transport error,
timeout, non-2xx or malformed body -> unavailable. A suggestion is passed through only when the service marked
the result as corrected. The adapter never raises into the checkout path and never logs address text.
"""

from __future__ import annotations

import logging
from typing import Any

import httpx

from app.modules.address_fill.interfaces import ProviderAddress, ProviderResult

logger = logging.getLogger("app.integrations.address_provider")

_STATUS_MAP = {"VERIFIED": "verified", "LIKELY_VALID": "verified", "NEEDS_REVIEW": "needs_attention", "INVALID": "needs_attention"}
_SUGGESTION_KEYS = ("city", "state", "pincode", "locality", "landmark")


class AddressSubscriptionApiProvider:
    name = "address_subscription_api"

    def __init__(self, *, base_url: str, token: str, timeout_s: float, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._url = base_url.rstrip("/") + "/api/v1/address/verify"
        self._token = token
        self._timeout = timeout_s
        self._transport = transport

    def _body(self, a: ProviderAddress, idempotency_key: str) -> dict[str, Any]:
        line = ", ".join(p for p in (a.line1, a.line2) if p)[:500]
        return {"address": line, "landmark": (a.landmark or None), "pincode": a.pincode, "city": a.city or None,
                "state": a.state or None, "country": "IN", "idempotency_key": idempotency_key[:100]}

    async def check(self, address: ProviderAddress, *, idempotency_key: str) -> ProviderResult:
        try:
            async with httpx.AsyncClient(timeout=self._timeout, transport=self._transport, follow_redirects=False) as client:
                r = await client.post(self._url, json=self._body(address, idempotency_key), headers={"Authorization": f"Bearer {self._token}"})
            if r.status_code != 200:
                logger.warning("address provider error", extra={"ctx": {"status": r.status_code}})
                return ProviderResult(status="unavailable", provider=self.name)
            data = r.json()
            status = _STATUS_MAP.get(str(data.get("status")))
            if status is None:
                return ProviderResult(status="unavailable", provider=self.name)
            suggestion = None
            sug = data.get("suggested_address")
            if data.get("is_corrected") and isinstance(sug, dict):
                suggestion = {k: str(sug[k]) for k in _SUGGESTION_KEYS if isinstance(sug.get(k), str | int) and str(sug[k]).strip()}
            sources = [str(s) for s in data.get("sources_used", []) if isinstance(s, str)][:10]
            return ProviderResult(status=status, provider=self.name, suggestion=suggestion or None, sources=sources)  # type: ignore[arg-type]
        except (httpx.HTTPError, ValueError, TypeError):
            logger.warning("address provider unavailable")
            return ProviderResult(status="unavailable", provider=self.name)
