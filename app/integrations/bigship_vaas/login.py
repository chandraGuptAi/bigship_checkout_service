"""Merchant login adapters: one credential check for every BigShip account, however it was created.

A merchant who signed up on the BigShip user panel (``POST /api/register`` + OTP) and a long-standing BigShip client are
the **same kind of record** in BigShip, so both authenticate through the same BigShip ``POST /api/login``. This module only
forwards the credentials and normalises the answer; passwords are never stored or logged here.

* :class:`BigShipLoginProvider`: contract taken from the BigShip user panel (``authservice.service.ts`` / ``login.component.ts``):
  ``/api/login``, ``/api/send-mfa-otp``, ``/api/verify-login-mfa``. Success is ``{"status": "Success", "data": {"token",
  "tokenExpiringAt", "userid", ...}}``. Accounts with 2FA answer with ``data.mfa_token`` instead of a token.
  ``/api/login`` takes the body only as an encrypted envelope (:func:`encrypt_login_envelope`, same as the panel's
  ``payload-crypto.service.ts``); a plain body is answered ``400 Invalid request``. :func:`parse_login_response` stays
  tolerant and fails closed.
* :class:`MockLoginProvider`: development and tests only; refused in staging/production like the mock identity provider.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import secrets
import time
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.core.config import Settings
from app.modules.merchant.interfaces import IdentityUnavailable, InvalidMerchantCredentials

MfaChannel = Literal["email", "sms"]

log = logging.getLogger(__name__)


class AccountNotVerified(Exception):
    """BigShip knows the account but its mobile number has not been verified (signup OTP step not completed)."""


@dataclass(frozen=True, slots=True)
class MfaChallenge:
    mfa_token: str
    selection_required: bool  # True: nothing sent yet, the user must choose one of ``channels``
    channels: tuple[MfaChannel, ...] = ()
    channel: MfaChannel | None = None
    masked_to: str | None = None
    expires_in: int | None = None
    resend_in: int | None = None


@dataclass(frozen=True, slots=True)
class LoginSession:
    """A completed BigShip login. ``token`` is the Sanctum token the rest of this service accepts as a merchant credential."""

    token: str
    expires_at: str | None
    user_id: str | None = None
    first_name: str | None = None
    last_name: str | None = None
    email: str | None = None
    mobile: str | None = None
    customer_id: str | None = None
    kyc_status: str | None = None
    is_sub_user: bool = False
    business_name: str | None = None


@dataclass(frozen=True, slots=True)
class LoginResult:
    session: LoginSession | None = None
    mfa: MfaChallenge | None = None
    extra: dict[str, Any] = field(default_factory=dict)


class LoginProvider(Protocol):
    name: str

    async def login(self, identifier: str, password: str, *, ip_address: str | None) -> LoginResult: ...
    async def send_mfa_otp(self, mfa_token: str, channel: MfaChannel) -> MfaChallenge: ...
    async def verify_mfa(self, mfa_token: str, otp: str) -> LoginSession: ...


def _s(v: Any) -> str | None:
    return None if v is None or v == "" else str(v)


def _channels(raw: Any) -> tuple[MfaChannel, ...]:
    out: list[MfaChannel] = []
    for ch in raw if isinstance(raw, list) else []:
        c = str(ch).lower()
        if c in ("email", "sms") and c not in out:
            out.append(c)  # type: ignore[arg-type]
    return tuple(out)


def _session_from(data: dict[str, Any]) -> LoginSession:
    token = data.get("token")
    if not isinstance(token, str) or not token or len(token) > 512:
        raise IdentityUnavailable()
    parent = data.get("parent_user_id")
    return LoginSession(
        token=token,
        expires_at=_s(data.get("tokenExpiringAt")),
        user_id=_s(data.get("userid")),
        first_name=_s(data.get("firstName")),
        last_name=_s(data.get("lastName")),
        email=_s(data.get("EmailID")),
        mobile=_s(data.get("mobileNumber")),
        customer_id=_s(data.get("customerId")),
        kyc_status=_s(data.get("kycStatus")),
        is_sub_user=str(data.get("is_sub_user")) == "1" or (isinstance(parent, int) and parent > 0),
    )


def _challenge_from(c: dict[str, Any]) -> MfaChallenge:
    channels = _channels(c.get("channels"))
    one = str(c.get("channel", "")).lower()
    return MfaChallenge(
        mfa_token=str(c["mfa_token"]),
        selection_required=c.get("status") == "MFA_CHANNEL_SELECTION_REQUIRED",
        channels=channels,
        channel="sms" if one == "sms" else "email" if one == "email" else None,
        masked_to=_s(c.get("masked_to")),
        expires_in=c.get("expires_in") if isinstance(c.get("expires_in"), int) else None,
        resend_in=c.get("resend_in") if isinstance(c.get("resend_in"), int) else None,
    )


def parse_login_response(http_status: int, body: Any) -> LoginResult:
    """Normalise BigShip's login answer. Raises on rejection; anything unrecognised is treated as *unavailable*, never as success."""
    if not isinstance(body, dict):
        raise IdentityUnavailable()
    data = body.get("data") if isinstance(body.get("data"), dict) else {}
    # The MFA challenge may sit in ``data`` or at the top level, and arrive with a success or an error status.
    challenge = data if data.get("mfa_token") else body if body.get("mfa_token") else None
    if challenge is not None:
        return LoginResult(mfa=_challenge_from(challenge))
    if http_status == 200 and body.get("status") == "Success":
        return LoginResult(session=_session_from(data))
    if http_status >= 500:
        raise IdentityUnavailable()
    if str(data.get("isMobNumVerified")) == "0":
        raise AccountNotVerified()
    raise InvalidMerchantCredentials()


def load_login_public_key(pem: str) -> rsa.RSAPublicKey:
    """BigShip's login RSA key, from a PEM that may use literal ``\\n`` escapes (one-line .env value)."""
    key = serialization.load_pem_public_key(pem.strip().replace("\\n", "\n").encode())
    if not isinstance(key, rsa.RSAPublicKey):
        raise ValueError("BSC_BIGSHIP_LOGIN_PUBLIC_KEY must be an RSA public key")
    return key


def encrypt_login_envelope(body: dict[str, Any], public_key: rsa.RSAPublicKey) -> dict[str, str]:
    """The hybrid envelope BigShip ``/api/login`` expects: ``body`` plus ``ts`` (epoch ms) and a single-use ``nonce`` is
    encrypted with a fresh AES-256-GCM key (``data`` = ciphertext + tag); that key is wrapped with RSA-OAEP (SHA-256)."""
    aes_key, iv = AESGCM.generate_key(bit_length=256), os.urandom(12)
    plain = json.dumps({**body, "ts": int(time.time() * 1000), "nonce": secrets.token_hex(16)}).encode()
    wrapped = public_key.encrypt(aes_key, padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None))
    b64 = lambda b: base64.b64encode(b).decode()  # noqa: E731
    return {"encryptedKey": b64(wrapped), "iv": b64(iv), "data": b64(AESGCM(aes_key).encrypt(iv, plain, None))}


class BigShipLoginProvider:
    name = "bigship"

    def __init__(self, base_url: str, *, timeout_s: float, login_public_key: str) -> None:
        self._base = base_url.rstrip("/")
        self._timeout = httpx.Timeout(timeout_s, connect=min(2.0, timeout_s))
        self._public_key = load_login_public_key(login_public_key)

    async def _post(self, path: str, payload: dict[str, Any]) -> tuple[int, Any]:
        try:
            async with httpx.AsyncClient(timeout=self._timeout, follow_redirects=False) as client:
                r = await client.post(f"{self._base}{path}", json=payload, headers={"Accept": "application/json"})
        except httpx.HTTPError as exc:
            raise IdentityUnavailable() from exc
        try:
            return r.status_code, r.json()
        except ValueError:
            return r.status_code, None

    async def login(self, identifier: str, password: str, *, ip_address: str | None) -> LoginResult:
        body: dict[str, Any] = {"email": identifier, "password": password}
        if ip_address:
            body["ip_address"] = ip_address
        status, answer = await self._post("/api/login", encrypt_login_envelope(body, self._public_key))
        if status != 200:  # BigShip's own reason ("Credentials do not match.", "Invalid request", ...), never the credentials
            message = answer.get("message") if isinstance(answer, dict) else None
            log.info("bigship login rejected", extra={"ctx": {"status": status, "bigship_message": str(message)[:200]}})
        return parse_login_response(status, answer)

    async def send_mfa_otp(self, mfa_token: str, channel: MfaChannel) -> MfaChallenge:
        status, body = await self._post("/api/send-mfa-otp", {"mfa_token": mfa_token, "channel": channel})
        if status in (401, 403, 422) or not isinstance(body, dict):
            raise InvalidMerchantCredentials()
        if status != 200 or body.get("status") not in (True, "Success"):
            raise IdentityUnavailable()
        data = body.get("data") if isinstance(body.get("data"), dict) else {}
        return _challenge_from({**data, "mfa_token": data.get("mfa_token") or mfa_token, "channel": data.get("channel") or channel})

    async def verify_mfa(self, mfa_token: str, otp: str) -> LoginSession:
        status, body = await self._post("/api/verify-login-mfa", {"mfa_token": mfa_token, "otp": otp})
        result = parse_login_response(status, body)
        if result.session is None:
            raise InvalidMerchantCredentials()
        return result.session


_MOCK_PASSWORD = "Mock@1234"  # noqa: S105 (development-only mock)  # noqa: S105 (development-only mock)
_MOCK_OTP = "123456"


def _mock_ref(identifier: str) -> str:
    ref = re.sub(r"[^A-Za-z0-9]", "", identifier.split("@")[0]).upper()[:32] or "MOCK"
    return ref if len(ref) >= 2 else ref + "0"  # mock tokens need 2+ characters


class MockLoginProvider:
    """Development only. Password ``Mock@1234`` works for any identifier; identifiers starting ``mfa`` require OTP ``123456``;
    ``unverified@...`` answers as an account whose signup OTP was never completed. Tokens are ``mock-merchant:<REF>``."""

    name = "mock"

    def __init__(self, settings: Settings) -> None:
        if settings.is_production_like:
            raise RuntimeError("the mock login provider cannot be used outside local/test")

    @staticmethod
    def _session(ref: str) -> LoginSession:
        return LoginSession(token=f"mock-merchant:{ref}", expires_at=None, user_id=ref, customer_id=ref, kyc_status="verified")

    async def login(self, identifier: str, password: str, *, ip_address: str | None) -> LoginResult:
        if password != _MOCK_PASSWORD:
            raise InvalidMerchantCredentials()
        if identifier.lower().startswith("unverified"):
            raise AccountNotVerified()
        ref = _mock_ref(identifier)
        if identifier.lower().startswith("mfa"):
            return LoginResult(mfa=MfaChallenge(mfa_token=f"mock-mfa:{ref}", selection_required=True, channels=("email", "sms")))
        return LoginResult(session=self._session(ref))

    async def send_mfa_otp(self, mfa_token: str, channel: MfaChannel) -> MfaChallenge:
        if not mfa_token.startswith("mock-mfa:"):
            raise InvalidMerchantCredentials()
        return MfaChallenge(mfa_token=mfa_token, selection_required=False, channels=("email", "sms"), channel=channel,
                            masked_to="m***@example.com" if channel == "email" else "******1234", expires_in=300, resend_in=30)

    async def verify_mfa(self, mfa_token: str, otp: str) -> LoginSession:
        if not mfa_token.startswith("mock-mfa:") or otp != _MOCK_OTP:
            raise InvalidMerchantCredentials()
        return self._session(mfa_token.removeprefix("mock-mfa:"))


def build_login_provider(settings: Settings) -> LoginProvider:
    if settings.identity_provider == "mock":
        return MockLoginProvider(settings)
    assert settings.bigship_identity_base_url
    assert settings.bigship_login_public_key
    return BigShipLoginProvider(
        settings.bigship_identity_base_url, timeout_s=settings.outbound_timeout_s, login_public_key=settings.bigship_login_public_key
    )
