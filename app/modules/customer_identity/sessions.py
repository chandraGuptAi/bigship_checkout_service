"""Trusted customer sessions, bound to one store.

* Tokens are 256-bit random values with the ``bscs_`` prefix. Only an HMAC is stored.
* A session family has one absolute expiry (at most 30 days, D6). Refresh rotates the token but never extends it.
* Presenting a rotated token more than ``ROTATION_GRACE_S`` after rotation is treated as theft: the family is revoked.
  Inside the grace window it is only rejected, which tolerates two browser tabs racing a refresh.
* A token from another store is indistinguishable from an unknown token (no cross-store use, D7).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import Unauthenticated
from app.core.security import generate_token, hash_secret
from app.modules.customer_identity.interfaces import CustomerSession
from app.modules.customer_identity.models import TrustedSession
from app.shared.ids import uuid7

TOKEN_PREFIX = "bscs_"  # noqa: S105  (scanner-friendly prefix, not a secret)
ROTATION_GRACE_S = 60
LAST_USED_RESOLUTION_S = 300  # avoid a write on every request


class CustomerSessionInvalid(Unauthenticated):
    code = "customer_session_invalid"
    message = "The customer session is invalid or has expired. Verify the phone number again."
    fallback = True


def _dto(row: TrustedSession) -> CustomerSession:
    return CustomerSession(
        session_id=row.id, family_id=row.family_id, customer_id=row.customer_id, store_id=row.store_id,
        merchant_id=row.merchant_id, expires_at=row.expires_at, authenticated_at=row.authenticated_at,
    )


class SessionService:
    def __init__(self, session: AsyncSession, *, pepper: bytes) -> None:
        self._s = session
        self._pepper = pepper

    def _hash(self, token: str) -> str:
        return hash_secret(token, pepper=self._pepper, purpose="customer-session")

    async def issue(
        self, *, merchant_id: uuid.UUID, store_id: uuid.UUID, customer_id: uuid.UUID, lifetime: timedelta, now: datetime | None = None
    ) -> tuple[str, CustomerSession]:
        now = now or datetime.now(UTC)
        if not timedelta(0) < lifetime <= timedelta(days=30):  # D6: never beyond the 30-day platform maximum
            raise ValueError("session lifetime must be within (0, 30 days]")
        token = generate_token(TOKEN_PREFIX)
        row = TrustedSession(
            id=uuid7(), merchant_id=merchant_id, store_id=store_id, customer_id=customer_id, family_id=uuid7(),
            token_hash=self._hash(token), status="active", created_at=now, expires_at=now + lifetime,
            authenticated_at=now, last_used_at=now,
        )
        self._s.add(row)
        await self._s.flush()
        return token, _dto(row)

    async def resolve(self, token: str | None, *, store_id: uuid.UUID, now: datetime | None = None) -> CustomerSession:
        now = now or datetime.now(UTC)
        if not token or not token.startswith(TOKEN_PREFIX) or len(token) > 128:
            raise CustomerSessionInvalid()
        row = await self._s.scalar(select(TrustedSession).where(TrustedSession.token_hash == self._hash(token)))
        if row is None or row.store_id != store_id:
            raise CustomerSessionInvalid()
        if row.status == "rotated":
            if row.rotated_at and (now - row.rotated_at).total_seconds() > ROTATION_GRACE_S:
                await self.revoke_family(row.family_id, reason="rotated_token_reused", now=now)
                await self._s.commit()  # the revocation must survive the error response (same rule as ADR-006)
            raise CustomerSessionInvalid()
        if row.status != "active" or row.expires_at <= now:
            raise CustomerSessionInvalid()
        if row.last_used_at is None or (now - row.last_used_at).total_seconds() > LAST_USED_RESOLUTION_S:
            row.last_used_at = now
            await self._s.flush()
        return _dto(row)

    async def rotate(self, current: CustomerSession, *, now: datetime | None = None, reauthenticated: bool = False) -> tuple[str, CustomerSession]:
        """Replace the active token of a family. The absolute expiry is inherited, never extended."""
        now = now or datetime.now(UTC)
        result = await self._s.execute(
            update(TrustedSession)
            .where(TrustedSession.id == current.session_id, TrustedSession.status == "active")
            .values(status="rotated", rotated_at=now)
            .returning(TrustedSession.id)
        )
        if result.scalar_one_or_none() is None:
            raise CustomerSessionInvalid()  # a concurrent refresh won the race
        token = generate_token(TOKEN_PREFIX)
        row = TrustedSession(
            id=uuid7(), merchant_id=current.merchant_id, store_id=current.store_id, customer_id=current.customer_id,
            family_id=current.family_id, parent_id=current.session_id, token_hash=self._hash(token), status="active",
            created_at=now, expires_at=current.expires_at,
            authenticated_at=now if reauthenticated else current.authenticated_at, last_used_at=now,
        )
        if row.expires_at <= now:
            raise CustomerSessionInvalid()
        self._s.add(row)
        await self._s.flush()
        return token, _dto(row)

    async def revoke_family(self, family_id: uuid.UUID, *, reason: str, now: datetime | None = None) -> int:
        result = await self._s.execute(
            update(TrustedSession)
            .where(TrustedSession.family_id == family_id, TrustedSession.status != "revoked")
            .values(status="revoked", revoked_at=now or datetime.now(UTC), revoked_reason=reason[:32])
            .returning(TrustedSession.id)
        )
        return len(result.scalars().all())

    async def revoke_all_for_store(self, store_id: uuid.UUID, *, reason: str) -> int:
        result = await self._s.execute(
            update(TrustedSession)
            .where(TrustedSession.store_id == store_id, TrustedSession.status != "revoked")
            .values(status="revoked", revoked_at=datetime.now(UTC), revoked_reason=reason[:32])
            .returning(TrustedSession.family_id)
        )
        return len(set(result.scalars().all()))

    async def revoke_all_for_customer(self, customer_id: uuid.UUID, *, reason: str) -> int:
        result = await self._s.execute(
            update(TrustedSession)
            .where(TrustedSession.customer_id == customer_id, TrustedSession.status != "revoked")
            .values(status="revoked", revoked_at=datetime.now(UTC), revoked_reason=reason[:32])
            .returning(TrustedSession.family_id)
        )
        return len(set(result.scalars().all()))
