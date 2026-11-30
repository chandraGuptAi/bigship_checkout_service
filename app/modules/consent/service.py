"""Consent and address-grant rules (DATABASE_DESIGN §3, retrieval rule).

* ``address_save`` consent is given per (customer, store) with the notice version the shopper saw.
* A newer notice version supersedes the active consent. Existing grants move to the new consent, so a version bump
  does not silently drop addresses, but **new** saves require the current version.
* Revoking a consent revokes its grants. Addresses left without any active grant are erased by ``address_fill``
  (revocation means BigShip stops keeping the data, not just stops showing it).
* Eligibility = active grant to this store under an active consent of this customer. A phone number alone never
  selects anything.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import NotFound
from app.modules.consent.models import AddressGrant, CustomerConsent


class ConsentService:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def active(self, *, customer_id: uuid.UUID, store_id: uuid.UUID, purpose: str = "address_save") -> CustomerConsent | None:
        return await self._s.scalar(
            select(CustomerConsent).where(
                CustomerConsent.customer_id == customer_id, CustomerConsent.store_id == store_id,
                CustomerConsent.purpose == purpose, CustomerConsent.status == "active",
            )
        )

    async def give(
        self, *, merchant_id: uuid.UUID, store_id: uuid.UUID, customer_id: uuid.UUID, notice_version: str,
        evidence: dict[str, Any], purpose: str = "address_save", now: datetime | None = None,
    ) -> CustomerConsent:
        now = now or datetime.now(UTC)
        current = await self.active(customer_id=customer_id, store_id=store_id, purpose=purpose)
        if current is not None and current.notice_version == notice_version:
            return current
        if current is not None:
            current.status, current.revoked_at, current.revoked_reason = "revoked", now, "superseded"
            await self._s.flush()  # release the one-active slot before inserting the successor
        consent = CustomerConsent(
            merchant_id=merchant_id, store_id=store_id, customer_id=customer_id, purpose=purpose,
            notice_version=notice_version, status="active", granted_at=now, evidence=evidence,
        )
        self._s.add(consent)
        await self._s.flush()
        if current is not None:
            await self._s.execute(
                update(AddressGrant).where(AddressGrant.consent_id == current.id, AddressGrant.status == "active").values(consent_id=consent.id)
            )
        return consent

    async def list(self, *, customer_id: uuid.UUID, store_id: uuid.UUID) -> Sequence[CustomerConsent]:
        stmt = (
            select(CustomerConsent)
            .where(CustomerConsent.customer_id == customer_id, CustomerConsent.store_id == store_id)
            .order_by(CustomerConsent.granted_at.desc())
            .limit(50)
        )
        return (await self._s.scalars(stmt)).all()

    async def revoke(self, consent_id: uuid.UUID, *, customer_id: uuid.UUID, store_id: uuid.UUID, now: datetime | None = None) -> list[uuid.UUID]:
        """Revoke the caller's own consent at this store. Returns the address ids whose grants were revoked."""
        now = now or datetime.now(UTC)
        consent = await self._s.scalar(
            select(CustomerConsent).where(
                CustomerConsent.id == consent_id, CustomerConsent.customer_id == customer_id, CustomerConsent.store_id == store_id
            ).with_for_update()
        )
        if consent is None:
            raise NotFound()  # another customer's (or store's) consent does not exist for this caller
        if consent.status == "active":
            consent.status, consent.revoked_at, consent.revoked_reason = "revoked", now, "customer_revoked"
        result = await self._s.execute(
            update(AddressGrant)
            .where(AddressGrant.consent_id == consent.id, AddressGrant.status == "active")
            .values(status="revoked", revoked_at=now)
            .returning(AddressGrant.address_id)
        )
        return list(result.scalars().all())

    async def grant(self, consent: CustomerConsent, address_id: uuid.UUID, *, now: datetime | None = None) -> None:
        exists = await self._s.scalar(
            select(AddressGrant.id).where(
                AddressGrant.address_id == address_id, AddressGrant.store_id == consent.store_id, AddressGrant.status == "active"
            )
        )
        if exists is None:
            self._s.add(AddressGrant(
                merchant_id=consent.merchant_id, store_id=consent.store_id, customer_id=consent.customer_id,
                address_id=address_id, consent_id=consent.id, status="active", granted_at=now or datetime.now(UTC),
            ))
            await self._s.flush()

    async def revoke_grants_for_address(self, address_id: uuid.UUID, *, now: datetime | None = None) -> None:
        await self._s.execute(
            update(AddressGrant).where(AddressGrant.address_id == address_id, AddressGrant.status == "active")
            .values(status="revoked", revoked_at=now or datetime.now(UTC))
        )

    async def eligible_address_ids(self, *, customer_id: uuid.UUID, store_id: uuid.UUID) -> set[uuid.UUID]:
        rows = await self._s.scalars(
            select(AddressGrant.address_id)
            .join(CustomerConsent, CustomerConsent.id == AddressGrant.consent_id)
            .where(
                AddressGrant.customer_id == customer_id, AddressGrant.store_id == store_id, AddressGrant.status == "active",
                CustomerConsent.status == "active", CustomerConsent.customer_id == customer_id,
            )
        )
        return set(rows.all())

    async def still_granted(self, address_ids: Iterable[uuid.UUID]) -> set[uuid.UUID]:
        ids = list(address_ids)
        if not ids:
            return set()
        rows = await self._s.scalars(select(AddressGrant.address_id).where(AddressGrant.address_id.in_(ids), AddressGrant.status == "active"))
        return set(rows.all())
