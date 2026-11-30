"""Customer identities: merchant-scoped, encrypted phone numbers with keyed blind indexes."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.encryption import BlindIndexer, EnvelopeCipher
from app.modules.customer_identity.models import Customer, CustomerIdentity
from app.shared.ids import uuid7


def phone_index_purpose(merchant_id: uuid.UUID) -> str:
    """The merchant id is part of the blind-index purpose, so the same phone hashes differently per merchant.

    Two merchants' rows can therefore not be joined on the index, even by someone holding a full database dump
    (cross-merchant discovery stays disabled, D8).
    """
    return f"customer-phone|{merchant_id}"


def identity_context(identity_id: uuid.UUID) -> str:
    return f"customer_identities.value_enc|{identity_id}"


class CustomerIdentityService:
    def __init__(self, session: AsyncSession, cipher: EnvelopeCipher, indexer: BlindIndexer) -> None:
        self._s = session
        self._cipher = cipher
        self._idx = indexer

    def phone_bidx(self, merchant_id: uuid.UUID, e164: str) -> str:
        return self._idx.compute(e164, purpose=phone_index_purpose(merchant_id))

    async def find_by_phone(self, merchant_id: uuid.UUID, e164: str) -> CustomerIdentity | None:
        """Lookup across every live index-key version. A hit on an old version is upgraded in place (lazy rotation)."""
        candidates = self._idx.candidates(e164, purpose=phone_index_purpose(merchant_id))
        rows = (
            await self._s.scalars(
                select(CustomerIdentity).where(
                    CustomerIdentity.merchant_id == merchant_id,
                    CustomerIdentity.kind == "phone",
                    CustomerIdentity.value_bidx.in_(candidates),
                )
            )
        ).all()
        if not rows:
            return None
        ident = next((r for r in rows if r.value_bidx == candidates[0]), rows[0])
        if ident.value_bidx != candidates[0]:
            ident.value_bidx = candidates[0]
            ident.bidx_key_version = candidates[0].split(":")[1]
            await self._s.flush()
        return ident

    async def find_or_create(self, merchant_id: uuid.UUID, e164: str, *, verified_at: datetime) -> tuple[Customer, bool]:
        """Returns ``(customer, created)``. Concurrent first logins for one phone converge on a single customer."""
        for _ in range(2):
            ident = await self.find_by_phone(merchant_id, e164)
            if ident is not None:
                ident.verified_at = verified_at
                customer = await self._s.get(Customer, ident.customer_id)
                assert customer is not None
                return customer, False
            try:
                async with self._s.begin_nested():
                    customer = Customer(id=uuid7(), merchant_id=merchant_id, status="active")
                    self._s.add(customer)
                    await self._s.flush()
                    ident_id = uuid7()
                    bidx = self.phone_bidx(merchant_id, e164)
                    self._s.add(
                        CustomerIdentity(
                            id=ident_id, merchant_id=merchant_id, customer_id=customer.id, kind="phone",
                            value_enc=self._cipher.encrypt(e164, context=identity_context(ident_id)),
                            value_bidx=bidx, bidx_key_version=bidx.split(":")[1], verified_at=verified_at,
                        )
                    )
                    await self._s.flush()
                return customer, True
            except IntegrityError:
                continue  # another request created it first; the next loop iteration finds it
        raise RuntimeError("customer identity could not be resolved")

    async def phone_of(self, customer_id: uuid.UUID) -> str | None:
        ident = await self._s.scalar(
            select(CustomerIdentity).where(CustomerIdentity.customer_id == customer_id, CustomerIdentity.kind == "phone")
        )
        return self._cipher.decrypt(ident.value_enc, context=identity_context(ident.id)) if ident else None

    async def get_customer(self, customer_id: uuid.UUID, merchant_id: uuid.UUID) -> Customer | None:
        return await self._s.scalar(select(Customer).where(Customer.id == customer_id, Customer.merchant_id == merchant_id))
