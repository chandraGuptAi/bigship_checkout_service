"""Customer-data maintenance jobs: key-rotation re-wrap and retention purge.

Both run across merchants, so they take an explicit, named ``system_context`` (ADR-005). They are idempotent and
can be run repeatedly (``python -m scripts.customer_data_maintenance``). Retention periods are provisional until
legal answers Q13.

Re-wrap (SECURITY_MODEL §4): every envelope token whose KEK is not the active one gets its data key re-wrapped
under the active KEK. Ciphertexts and nonces are unchanged, so no plaintext is handled beyond the data key.
A retired KEK may be removed only after ``count_tokens_needing_rewrap`` reports zero.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import system_context
from app.core.encryption import EncryptionError, EnvelopeCipher
from app.modules.address_fill.models import ENCRYPTED_FIELDS, AddressConfirmation, CustomerAddress
from app.modules.address_intelligence.models import AddressAssessment, AddressReviewAction
from app.modules.customer_identity.models import CustomerIdentity, OtpChallenge, TrustedSession

logger = logging.getLogger("app.workers.customer_data")

# (model, encrypted columns) for every table holding customer envelope tokens.
ENCRYPTED_COLUMNS: tuple[tuple[type, tuple[str, ...]], ...] = (
    (CustomerIdentity, ("value_enc",)),
    (OtpChallenge, ("phone_enc",)),
    (CustomerAddress, tuple(f"{f}_enc" for f in ENCRYPTED_FIELDS)),
    (AddressAssessment, ("address_snapshot_enc",)),
    (AddressReviewAction, ("note_enc",)),
)


@dataclass
class RewrapResult:
    rewrapped: int
    failed: int  # tokens whose data key could not be unwrapped (unknown/retired KEK or tampering); left untouched


async def _pages(session: AsyncSession, model: type, merchant_id: uuid.UUID | None) -> AsyncIterator[Sequence[Any]]:
    """Keyset pagination: bounded memory, no server-side cursor."""
    last = None
    while True:
        stmt = select(model).order_by(model.id).limit(500)  # type: ignore[attr-defined]
        if merchant_id is not None:
            stmt = stmt.where(model.merchant_id == merchant_id)  # type: ignore[attr-defined]
        if last is not None:
            stmt = stmt.where(model.id > last)  # type: ignore[attr-defined]
        rows = (await session.scalars(stmt)).all()
        if not rows:
            return
        yield rows
        last = rows[-1].id


async def rewrap_customer_data(session: AsyncSession, cipher: EnvelopeCipher, *, merchant_id: uuid.UUID | None = None) -> RewrapResult:
    """Re-wrap tokens that are not under the active KEK (optionally one merchant at a time, for staged rotation).

    A token that cannot be unwrapped is counted and skipped rather than aborting the run. It is reported, never
    logged with content, and blocks retiring its KEK until investigated.
    """
    done = failed = 0
    async with system_context(session, reason="key rotation: re-wrap customer data keys"):
        for model, columns in ENCRYPTED_COLUMNS:
            async for rows in _pages(session, model, merchant_id):
                for row in rows:
                    for col in columns:
                        token = getattr(row, col)
                        if token and cipher.needs_rewrap(token):
                            try:
                                setattr(row, col, cipher.rewrap(token))
                                done += 1
                            except EncryptionError:
                                failed += 1
                await session.flush()
    if failed:
        logger.warning("re-wrap skipped undecryptable tokens", extra={"ctx": {"failed": failed}})
    return RewrapResult(done, failed)


async def count_tokens_needing_rewrap(session: AsyncSession, cipher: EnvelopeCipher, *, merchant_id: uuid.UUID | None = None) -> int:
    n = 0
    async with system_context(session, reason="key rotation: count tokens under old KEKs"):
        for model, columns in ENCRYPTED_COLUMNS:
            async for rows in _pages(session, model, merchant_id):
                n += sum(1 for row in rows for c in columns if getattr(row, c) and cipher.needs_rewrap(getattr(row, c)))
    return n


@dataclass
class PurgeResult:
    otp_challenges_deleted: int
    sessions_deleted: int
    addresses_erased: int
    tombstones_deleted: int
    confirmations_deleted: int


async def purge_expired_customer_data(
    session: AsyncSession, *, address_retention_days: int, now: datetime | None = None,
    otp_keep: timedelta = timedelta(days=1), session_keep: timedelta = timedelta(days=30),
    tombstone_keep: timedelta = timedelta(days=30), confirmation_keep: timedelta = timedelta(days=180),
) -> PurgeResult:
    """Retention (provisional, Q13):

    * OTP challenges: deleted 1 day after expiry (they only matter for the attempt counter).
    * Trusted sessions: deleted 30 days after expiry or revocation.
    * Saved addresses unused for ``address_retention_days``: erased (same wipe as a customer delete) and grants revoked.
    * Address tombstones: deleted 30 days after erasure.
    * Checkout confirmations: the encrypted address snapshot is cleared at ``snapshot_expires_at``; rows deleted after 180 days.
    """
    now = now or datetime.now(UTC)
    from app.modules.consent.models import AddressGrant

    async with system_context(session, reason="retention purge of expired customer data"):
        otp = await session.execute(delete(OtpChallenge).where(OtpChallenge.expires_at < now - otp_keep).returning(OtpChallenge.id))
        sess = await session.execute(
            delete(TrustedSession).where(
                or_(TrustedSession.expires_at < now - session_keep,
                    (TrustedSession.status == "revoked") & (TrustedSession.revoked_at < now - session_keep))
            ).returning(TrustedSession.id)
        )
        cutoff = now - timedelta(days=address_retention_days)
        stale = (await session.scalars(
            select(CustomerAddress).where(
                CustomerAddress.status == "active",
                or_(CustomerAddress.last_used_at < cutoff, (CustomerAddress.last_used_at.is_(None)) & (CustomerAddress.created_at < cutoff)),
            ).with_for_update()
        )).all()
        for row in stale:
            for f in ENCRYPTED_FIELDS:
                setattr(row, f"{f}_enc", None)
            row.city = row.state_code = row.pincode = row.normalized_hash = row.label = None
            row.is_default = False
            row.status, row.deleted_at, row.deleted_reason = "deleted", now, "retention_expired"
        await session.flush()
        if stale:
            await session.execute(
                update(AddressGrant).where(AddressGrant.address_id.in_([r.id for r in stale]), AddressGrant.status == "active")
                .values(status="revoked", revoked_at=now)
            )
        tomb = await session.execute(
            delete(CustomerAddress).where(CustomerAddress.status == "deleted", CustomerAddress.deleted_at < now - tombstone_keep)
            .returning(CustomerAddress.id)
        )
        conf = await session.execute(
            delete(AddressConfirmation).where(AddressConfirmation.created_at < now - confirmation_keep).returning(AddressConfirmation.id)
        )
        # The seller-visible address snapshot goes first: cleared at its expiry, the outcome row stays until 180 days.
        await session.execute(
            update(AddressConfirmation).where(AddressConfirmation.address_snapshot_enc.is_not(None), AddressConfirmation.snapshot_expires_at <= now)
            .values(address_snapshot_enc=None)
        )
    return PurgeResult(len(otp.all()), len(sess.all()), len(stale), len(tomb.all()), len(conf.all()))

