"""BigShip shared SMS API as the OTP provider (``BSC_OTP_PROVIDER=bigship_sms``).

Contract (BigShip "API To Send a Text SMS to the Mobile Number", v1.0):

* ``POST api/get-auth-token`` with ``{"email", "password"}`` returns ``data.token`` and ``data.expires_in`` (ISO time).
* ``POST api/shared/send-sms`` with header ``x-api-key: <token>`` and ``{"firstName", "mobNumber", "otp"}`` returns
  ``{"status": "Success", "status_code": 200}``. ``mobNumber`` is a 10-digit Indian mobile number.

Cost and safety rules of this adapter:

* The token is cached in memory until shortly before it expires, so a normal send is one HTTP call.
* A send is never retried after a timeout or a server error: the SMS may already have gone out, and a retry would
  bill (and deliver) a second message. The only retry is after a 401/403 on the send, which means the token was
  rejected and nothing was sent: the token is fetched again and the send is made once more.
* The code, the phone number, the token and the password are never logged and never put in an exception message.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from datetime import datetime
from typing import Any

import httpx

from app.modules.customer_identity.interfaces import OtpDelivery, OtpDeliveryError, OtpMessage

log = logging.getLogger("app.otp_provider.bigship_sms")

TOKEN_PATH = "/api/get-auth-token"
SEND_PATH = "/api/shared/send-sms"
_REFRESH_MARGIN_S = 300  # renew the token this long before it expires
_DEFAULT_TOKEN_LIFETIME_S = 1_800  # used when the expiry in the answer cannot be read


def _is_success(body: Any) -> bool:
    return isinstance(body, dict) and str(body.get("status", "")).lower() == "success" and body.get("status_code") in (200, "200")


def _expiry_epoch(raw: Any, now: float) -> float:
    if isinstance(raw, str):
        try:
            return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
        except ValueError:
            pass
    return now + _DEFAULT_TOKEN_LIFETIME_S


class BigShipSmsOtpSender:
    name = "bigship_sms"

    def __init__(
        self, base_url: str, *, email: str, password: str, first_name: str = "Customer", timeout_s: float = 5.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._base = base_url.rstrip("/")
        self._email = email
        self._password = password
        self._first_name = first_name
        self._timeout = timeout_s
        self._transport = transport  # tests inject httpx.MockTransport
        self._token: str | None = None
        self._token_valid_until = 0.0
        self._lock = asyncio.Lock()

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(timeout=self._timeout, transport=self._transport, follow_redirects=False)

    async def _fetch_token(self) -> str:
        try:
            async with self._client() as client:
                resp = await client.post(self._base + TOKEN_PATH, json={"email": self._email, "password": self._password})
            body = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else None
        except (httpx.HTTPError, ValueError) as exc:
            raise OtpDeliveryError("sms auth unreachable") from exc
        data = body.get("data") if isinstance(body, dict) else None
        token = data.get("token") if isinstance(data, dict) else None
        if resp.status_code != 200 or not _is_success(body) or not isinstance(token, str) or not token:
            log.error("sms auth rejected", extra={"ctx": {"http_status": resp.status_code}})
            raise OtpDeliveryError("sms auth rejected")
        now = time.time()
        self._token = token
        self._token_valid_until = _expiry_epoch(data.get("expires_in"), now) - _REFRESH_MARGIN_S
        return token

    async def _get_token(self, *, force: bool = False, rejected: str | None = None) -> str:
        async with self._lock:
            # Another request may have renewed the token while this one waited for the lock.
            if self._token and not force and time.time() < self._token_valid_until:
                return self._token
            if force and self._token and self._token != rejected:
                return self._token
            return await self._fetch_token()

    async def _post_sms(self, token: str, payload: dict[str, str]) -> httpx.Response:
        try:
            async with self._client() as client:
                return await client.post(self._base + SEND_PATH, json=payload, headers={"x-api-key": token})
        except httpx.HTTPError as exc:  # includes timeouts: the SMS may have gone out, so no retry
            raise OtpDeliveryError("sms send unreachable") from exc

    async def send(self, message: OtpMessage) -> OtpDelivery:
        if not message.phone_e164.startswith("+91") or len(message.phone_e164) != 13:
            raise OtpDeliveryError("sms provider accepts Indian mobile numbers only")
        payload = {"firstName": self._first_name, "mobNumber": message.phone_e164[3:], "otp": message.code}

        token = await self._get_token()
        resp = await self._post_sms(token, payload)
        if resp.status_code in (401, 403):  # token rejected, nothing sent: renew once and try again
            token = await self._get_token(force=True, rejected=token)
            resp = await self._post_sms(token, payload)

        try:
            body = resp.json()
        except ValueError:
            body = None
        if resp.status_code != 200 or not _is_success(body):
            log.warning("sms send rejected", extra={"ctx": {"http_status": resp.status_code}})
            raise OtpDeliveryError("sms send rejected")
        return OtpDelivery(provider=self.name, accepted=True, provider_ref=f"bsms-{uuid.uuid4().hex[:12]}")
