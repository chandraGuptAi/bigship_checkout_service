"""Public interface of ``customer_identity``: DTOs and ports. Other modules import only this file (ADR-001 rule 2)."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Protocol

OtpPurpose = Literal["login", "reauth"]


@dataclass(frozen=True, slots=True)
class CustomerSession:
    """An authenticated customer at one store. Produced only by the session dependency, never from request input."""

    session_id: uuid.UUID
    family_id: uuid.UUID
    customer_id: uuid.UUID
    store_id: uuid.UUID
    merchant_id: uuid.UUID
    expires_at: datetime
    authenticated_at: datetime

    def recently_authenticated(self, now: datetime, window_s: int) -> bool:
        return (now - self.authenticated_at).total_seconds() <= window_s


@dataclass(frozen=True, slots=True)
class OtpMessage:
    """What an OTP provider receives. ``code`` must never be logged, persisted or echoed by an adapter."""

    phone_e164: str
    code: str
    ttl_s: int
    purpose: OtpPurpose
    merchant_id: uuid.UUID
    store_id: uuid.UUID
    challenge_id: uuid.UUID


@dataclass(frozen=True, slots=True)
class OtpDelivery:
    provider: str
    accepted: bool
    provider_ref: str | None = None  # opaque id from the provider; never contains the code or the phone


class OtpDeliveryError(Exception):
    """Provider rejected or could not be reached. The message is internal and never contains the code or phone."""


class OtpSender(Protocol):
    """Port implemented by ``app/integrations/otp_provider`` adapters (mock now; a real provider is Q4)."""

    name: str

    async def send(self, message: OtpMessage) -> OtpDelivery: ...


class SessionRevoker(Protocol):
    """Used by store lifecycle flows (disconnect) and by merchants to revoke every customer session of a store."""

    async def revoke_all_for_store(self, store_id: uuid.UUID, *, reason: str) -> int: ...
