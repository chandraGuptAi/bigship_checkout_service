"""Single merchant login for every BigShip account.

Existing BigShip clients and merchants who created an account through the signup form are the same BigShip record, so one
endpoint serves both. The credentials are checked by BigShip (see ``integrations/bigship_vaas/login.py``); on success the
BigShip token is mapped to the local merchant, which is provisioned on first login, and returned as the Bearer credential for
every merchant API in this service. No password, OTP or token is logged or stored here.

Accounts created through this platform's own ``POST /auth/signup`` live in PostgreSQL (``merchant_accounts``) and get a signed
session JWT; ``/auth/login`` checks those first and falls back to BigShip, so one endpoint serves both kinds of customer.

Flow: ``POST /auth/login`` -> ``authenticated`` | ``mfa_required`` (``POST /auth/login/mfa/send`` when a channel must be
chosen, then ``POST /auth/login/mfa/verify``). ``account_unverified`` (403) means the signup OTP was never completed: finish it
in BigShip (``/api/verify-otp``) and log in again.
"""

from __future__ import annotations

import asyncio
import re
from datetime import UTC, datetime
from typing import Any, Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field, SecretStr
from sqlalchemy import select

from app.core.database import system_context
from app.core.dependencies import ContainerDep, SessionDep, client_ip_hash
from app.core.exceptions import DependencyUnavailable, Forbidden, Unauthenticated, ValidationFailed
from app.core.security import hash_secret
from app.integrations.bigship_vaas.identity import SESSION_AUDIENCE, SESSION_TYPE
from app.integrations.bigship_vaas.login import AccountNotVerified, LoginSession, MfaChallenge
from app.modules.accounts.models import MerchantAccount
from app.modules.accounts.passwords import hash_password, password_problems, verify_password
from app.modules.accounts.service import EMAIL_RE, AccountService, normalise_email, normalise_mobile
from app.modules.merchant.interfaces import IdentityUnavailable, InvalidMerchantCredentials
from app.modules.merchant.models import Merchant
from app.modules.merchant.service import authenticate_merchant

router = APIRouter(prefix="/auth", tags=["merchant-auth"])

_NO_STORE = {"Cache-Control": "no-store"}


class LoginIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    identifier: str = Field(min_length=3, max_length=254, description="Registered email address or mobile number")
    password: SecretStr = Field(min_length=1, max_length=128)


class SignupIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    business_name: str = Field(min_length=2, max_length=200)
    name: str = Field(min_length=2, max_length=120, description="Full name of the person signing up")
    email: str = Field(min_length=5, max_length=254)
    mobile: str = Field(min_length=10, max_length=20, description="Indian mobile number, 10 digits (+91 optional)")
    password: SecretStr = Field(min_length=1, max_length=128)
    website: str | None = Field(default=None, max_length=2048)


class MfaSendIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mfa_token: str = Field(min_length=8, max_length=512)
    channel: Literal["email", "sms"]


class MfaVerifyIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mfa_token: str = Field(min_length=8, max_length=512)
    otp: str = Field(min_length=4, max_length=10, pattern=r"^[0-9]+$")


def _mfa_out(m: MfaChallenge) -> dict[str, Any]:
    return {
        "mfa_token": m.mfa_token,
        "channel_selection_required": m.selection_required,
        "channels": list(m.channels),
        "channel": m.channel,
        "masked_to": m.masked_to,
        "expires_in": m.expires_in,
        "resend_in": m.resend_in,
    }


async def _complete(
    request: Request, session: SessionDep, c: ContainerDep, s: LoginSession, *, first_login: bool | None = None
) -> dict[str, Any]:
    """Bind a BigShip token to the local merchant (provisioning it on first login) and build the response."""
    # First sight of this BigShip account in the checkout platform: lets the console start the onboarding tour.
    try:
        identity = await c.identity_provider.verify(s.token)
    except InvalidMerchantCredentials as exc:
        raise Unauthenticated(code="invalid_credentials", message="Invalid credentials.", headers=_NO_STORE) from exc
    except IdentityUnavailable as exc:
        raise DependencyUnavailable(fallback=False) from exc
    async with system_context(session, reason="merchant login lookup"):
        existing = await session.scalar(
            select(Merchant.id).where(
                Merchant.identity_provider == identity.provider, Merchant.bigship_merchant_ref == identity.bigship_merchant_ref
            )
        )
    principal = await authenticate_merchant(
        session, c.redis, c.identity_provider, s.token, pepper=c.pepper, cache_ttl_s=c.settings.identity_cache_ttl_s
    )
    return {
        "status": "authenticated",
        "token_type": "Bearer",
        "access_token": s.token,
        "expires_at": s.expires_at,
        "first_login_to_checkout": existing is None if first_login is None else first_login,
        "merchant": {
            "id": principal.merchant_id,
            "bigship_merchant_ref": principal.bigship_merchant_ref,
            "identity_provider": principal.identity_provider,
            "roles": sorted(principal.roles),
        },
        "profile": {
            "first_name": s.first_name,
            "last_name": s.last_name,
            "email": s.email,
            "mobile": s.mobile,
            "kyc_status": s.kyc_status,
            "is_sub_user": s.is_sub_user,
            "business_name": s.business_name or identity.display_name,
        },
    }


@router.post("/login", summary="Log in with a BigShip account (existing client or signup-form account)")
async def login(body: LoginIn, request: Request, session: SessionDep, c: ContainerDep) -> Any:
    ident_hash = hash_secret(body.identifier.strip().lower(), pepper=c.pepper, purpose="login-identifier")[:32]
    await c.rate_limiter.enforce("merchant_login_ip", client_ip_hash(request), limit=30, window_s=60)
    await c.rate_limiter.enforce("merchant_login_id", ident_hash, limit=10, window_s=600)  # slows credential stuffing per account
    account = await AccountService(session).find(body.identifier)
    if account is not None:  # created through this platform's signup: checked here, not by BigShip
        ok = await asyncio.to_thread(verify_password, body.password.get_secret_value(), account.password_hash)
        if not ok:
            raise Unauthenticated(code="invalid_credentials", message="Invalid credentials.", headers=_NO_STORE)
        if account.status != "active":
            raise Forbidden(code="account_disabled", message="This account is disabled.")
        await AccountService(session).mark_login(account)
        return _json(await _complete(request, session, c, _local_session(c, account)))
    try:
        result = await c.login_provider.login(
            body.identifier.strip(), body.password.get_secret_value(), ip_address=request.client.host if request.client else None
        )
    except InvalidMerchantCredentials as exc:
        raise Unauthenticated(code="invalid_credentials", message="Invalid credentials.", headers=_NO_STORE) from exc
    except AccountNotVerified as exc:
        raise Forbidden(code="account_unverified", message="Verify your mobile number to finish signing up, then log in.") from exc
    except IdentityUnavailable as exc:
        raise DependencyUnavailable(fallback=False) from exc
    if result.mfa is not None:
        return _json({"status": "mfa_required", "mfa": _mfa_out(result.mfa)})
    assert result.session is not None
    return _json(await _complete(request, session, c, result.session))


def _local_session(c: ContainerDep, account: MerchantAccount) -> LoginSession:
    token, _jti, exp = c.tokens.issue(
        subject=str(account.id), audience=SESSION_AUDIENCE, ttl_s=c.settings.merchant_session_ttl_s, token_type=SESSION_TYPE,
        claims={"biz": account.business_name},
    )
    return LoginSession(
        token=token, expires_at=datetime.fromtimestamp(exp, UTC).isoformat(), user_id=str(account.id), first_name=account.full_name,
        email=account.email, mobile=account.mobile, customer_id=str(account.id), kyc_status="not_started", business_name=account.business_name,
    )


_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z .'\-]{1,119}$")
_SITE_RE = re.compile(r"^(https?://)?([A-Za-z0-9-]+\.)+[A-Za-z]{2,}(/\S*)?$")


@router.post("/signup", status_code=201, summary="Create a merchant account (stored in PostgreSQL) and sign in")
async def signup(body: SignupIn, request: Request, session: SessionDep, c: ContainerDep) -> Any:
    await c.rate_limiter.enforce("merchant_signup_ip", client_ip_hash(request), limit=10, window_s=3600)
    problems: list[dict[str, Any]] = []
    email = normalise_email(body.email)
    mobile = normalise_mobile(body.mobile)
    password = body.password.get_secret_value()
    if not EMAIL_RE.match(email):
        problems.append({"field": "email", "message": "Enter a valid email address."})
    if mobile is None:
        problems.append({"field": "mobile", "message": "Enter a valid 10-digit Indian mobile number."})
    if not _NAME_RE.match(body.name.strip()):
        problems.append({"field": "name", "message": "Use letters, spaces and . ' - only."})
    website = (body.website or "").strip()
    if website and not _SITE_RE.match(website):
        problems.append({"field": "website", "message": "Enter a valid website address."})
    if issues := password_problems(password):
        problems.append({"field": "password", "message": "Password " + ", ".join(issues) + "."})
    if problems:
        raise ValidationFailed(details=problems)
    assert mobile is not None
    password_hash = await asyncio.to_thread(hash_password, password)
    if website and not website.startswith("http"):
        website = "https://" + website
    account = await AccountService(session).create(
        email=email, mobile=mobile, password_hash=password_hash, full_name=body.name.strip(),
        business_name=body.business_name.strip(), website=website or None,
    )
    return _json(await _complete(request, session, c, _local_session(c, account), first_login=True), status_code=201)


@router.post("/login/mfa/send", summary="Send the second-step OTP to the chosen channel")
async def mfa_send(body: MfaSendIn, request: Request, c: ContainerDep) -> Any:
    await c.rate_limiter.enforce("merchant_mfa_send", client_ip_hash(request), limit=10, window_s=300)
    try:
        challenge = await c.login_provider.send_mfa_otp(body.mfa_token, body.channel)
    except InvalidMerchantCredentials as exc:
        raise Unauthenticated(code="invalid_mfa_token", message="This sign-in has expired. Please log in again.") from exc
    except IdentityUnavailable as exc:
        raise DependencyUnavailable(fallback=False) from exc
    return _json({"status": "mfa_required", "mfa": _mfa_out(challenge)})


@router.post("/login/mfa/verify", summary="Verify the second-step OTP and complete the login")
async def mfa_verify(body: MfaVerifyIn, request: Request, session: SessionDep, c: ContainerDep) -> Any:
    await c.rate_limiter.enforce("merchant_mfa_verify", client_ip_hash(request), limit=10, window_s=300)
    await c.rate_limiter.enforce(
        "merchant_mfa_verify_tok", hash_secret(body.mfa_token, pepper=c.pepper, purpose="mfa-token")[:32], limit=5, window_s=300
    )
    try:
        s = await c.login_provider.verify_mfa(body.mfa_token, body.otp)
    except InvalidMerchantCredentials as exc:
        raise Unauthenticated(code="invalid_otp", message="The code is incorrect or has expired.") from exc
    except IdentityUnavailable as exc:
        raise DependencyUnavailable(fallback=False) from exc
    return _json(await _complete(request, session, c, s))


def _json(content: dict[str, Any], status_code: int = 200) -> Any:
    from fastapi.encoders import jsonable_encoder
    from fastapi.responses import JSONResponse

    return JSONResponse(jsonable_encoder(content), status_code=status_code, headers=_NO_STORE)
