from __future__ import annotations

import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

# Opaque per-checkout value derived by the connector from the WooCommerce session (never the raw cookie).
CheckoutSession = Field(pattern=r"^[A-Za-z0-9_-]{16,128}$")


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")


class OtpSendIn(_In):
    phone: str | None = Field(default=None, min_length=8, max_length=32)  # ignored for purpose=reauth
    checkout_session: str = CheckoutSession
    purpose: Literal["login", "reauth"] = "login"


class OtpSendOut(BaseModel):
    """Identical for known and unknown numbers (no enumeration)."""

    challenge_id: uuid.UUID
    expires_in_s: int
    resend_after_s: int
    delivery: Literal["sent"] = "sent"


class OtpVerifyIn(_In):
    challenge_id: uuid.UUID
    code: str = Field(pattern=r"^\d{6,8}$")
    checkout_session: str = CheckoutSession


class SessionOut(BaseModel):
    session_token: str
    expires_at: datetime
    authenticated_at: datetime
    returning_customer: bool
    trusted: bool  # False when the merchant disabled trusted sessions (the session then covers this checkout only)


class SessionStatusOut(BaseModel):
    active: bool
    expires_at: datetime
    authenticated_at: datetime
    reauthentication_required: bool  # True when vault changes would need a fresh OTP first


class SessionRefreshOut(BaseModel):
    session_token: str
    expires_at: datetime


class RevokedOut(BaseModel):
    revoked_sessions: int
