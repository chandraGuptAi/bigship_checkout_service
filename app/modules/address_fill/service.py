"""Address vault: customer-owned, encrypted, consent-gated.

Every read is scoped three ways: the merchant (RLS), the customer of the trusted session, and an active grant to
the calling store under an active consent. An address id that fails any of these is reported as ``404``, exactly like
one that does not exist (no IDOR oracle). Nothing is imported from order history (Q5): the vault holds only
addresses a customer explicitly saved with consent.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.encryption import EnvelopeCipher
from app.core.exceptions import Conflict, Forbidden, NotFound, ValidationFailed
from app.core.security import hash_secret
from app.modules.address_fill.assist import IN_STATES, Assessment, assess, dedupe_material, mask_text
from app.modules.address_fill.models import ENCRYPTED_FIELDS, CustomerAddress
from app.modules.address_fill.schemas import AddressFull, AddressIn, AddressPreview, ConsentIn
from app.modules.consent.interfaces import ConsentService
from app.modules.consent.models import CustomerConsent
from app.modules.customer_identity.interfaces import CustomerSession
from app.modules.customer_identity.phone import InvalidPhone, normalise_phone
from app.shared.ids import uuid7


class ConsentRequired(Forbidden):
    code = "consent_required"
    message = "The customer must agree to save this address."


class AddressLimitReached(Conflict):
    code = "address_limit_reached"
    message = "The maximum number of saved addresses has been reached. Remove one first."


def field_context(address_id: uuid.UUID, name: str) -> str:
    return f"customer_addresses.{name}_enc|{address_id}"


def validation_error(a: Assessment) -> ValidationFailed:
    return ValidationFailed(details=[{"field": f"address.{i['field']}", "issue": i["code"]} for i in a.issues])


class AddressVault:
    def __init__(self, session: AsyncSession, *, cipher: EnvelopeCipher, pepper: bytes, settings: Settings) -> None:
        self._s = session
        self._cipher = cipher
        self._pepper = pepper
        self._settings = settings
        self._consents = ConsentService(session)

    # ------------------------------------------------------------------------------------------- mapping
    def _dedupe_hash(self, customer_id: uuid.UUID, normalized: dict[str, str | None]) -> str:
        return hash_secret(dedupe_material(normalized), pepper=self._pepper, purpose=f"address-dedupe|{customer_id}")

    def decrypt(self, row: CustomerAddress) -> dict[str, str | None]:
        out: dict[str, str | None] = {}
        for f in ENCRYPTED_FIELDS:
            token = getattr(row, f"{f}_enc")
            out[f] = self._cipher.decrypt(token, context=field_context(row.id, f)) if token else None
        return out

    def preview(self, row: CustomerAddress) -> AddressPreview:
        d = self.decrypt(row)
        name = " ".join(p for p in (mask_text(d["first_name"], 1), mask_text(d["last_name"], 1)) if p) or None
        return AddressPreview(
            id=row.id, label=row.label, is_default=row.is_default, name_preview=name, line1_preview=mask_text(d["line1"], 4),
            city=row.city or "", state_code=row.state_code, pincode=row.pincode or "", country=row.country, last_used_at=row.last_used_at,
        )

    def listing(self, row: CustomerAddress) -> AddressPreview:
        """Preview plus the full address, for the verified customer's own list at checkout."""
        d = self.decrypt(row)
        return self.preview(row).model_copy(update={
            "name": " ".join(p for p in (d["first_name"], d["last_name"]) if p) or None, "line1": d["line1"],
            "line2": d["line2"], "landmark": d["landmark"], "state_name": IN_STATES.get(row.state_code or ""),
        })

    def full(self, row: CustomerAddress) -> AddressFull:
        d = self.decrypt(row)
        return AddressFull(
            id=row.id, label=row.label, is_default=row.is_default, first_name=d["first_name"] or "", last_name=d["last_name"],
            phone=d["phone"], company=d["company"], line1=d["line1"] or "", line2=d["line2"], landmark=d["landmark"],
            city=row.city or "", state_code=row.state_code, state_name=IN_STATES.get(row.state_code or ""),
            pincode=row.pincode or "", country=row.country,
        )

    def _validated(self, address: AddressIn) -> tuple[Assessment, str | None]:
        a = assess(address.model_dump(exclude={"label", "country", "phone"}))
        if a.status == "incomplete":
            raise validation_error(a)
        phone = None
        if address.phone:
            try:
                phone = normalise_phone(address.phone, allowed_country_codes=self._settings.otp_country_codes())
            except InvalidPhone as exc:
                raise ValidationFailed(details=[{"field": "address.phone", "issue": exc.issue}]) from exc
        return a, phone

    def _write_fields(self, row: CustomerAddress, a: Assessment, phone: str | None, label: str | None) -> None:
        values: dict[str, str | None] = {**a.normalized, "phone": phone}
        for f in ENCRYPTED_FIELDS:
            v = values.get(f)
            setattr(row, f"{f}_enc", self._cipher.encrypt(v, context=field_context(row.id, f)) if v else None)
        row.city = values["city"]
        row.state_code = values["state"]
        row.pincode = values["pincode"]
        row.country = "IN"
        row.label = label

    # --------------------------------------------------------------------------------------------- reads
    async def eligible(self, customer: CustomerSession) -> Sequence[CustomerAddress]:
        ids = await self._consents.eligible_address_ids(customer_id=customer.customer_id, store_id=customer.store_id)
        if not ids:
            return []
        stmt = (
            select(CustomerAddress)
            .where(CustomerAddress.id.in_(ids), CustomerAddress.customer_id == customer.customer_id, CustomerAddress.status == "active")
            .order_by(CustomerAddress.is_default.desc(), CustomerAddress.last_used_at.desc().nulls_last(), CustomerAddress.created_at.desc())
        )
        return (await self._s.scalars(stmt)).all()

    async def get_eligible(self, address_id: uuid.UUID, customer: CustomerSession, *, for_update: bool = False) -> CustomerAddress:
        ids = await self._consents.eligible_address_ids(customer_id=customer.customer_id, store_id=customer.store_id)
        if address_id not in ids:
            raise NotFound()
        stmt = select(CustomerAddress).where(
            CustomerAddress.id == address_id, CustomerAddress.customer_id == customer.customer_id, CustomerAddress.status == "active"
        )
        if for_update:
            stmt = stmt.with_for_update()
        row = await self._s.scalar(stmt)
        if row is None:
            raise NotFound()
        return row

    async def mark_used(self, row: CustomerAddress) -> None:
        row.last_used_at = datetime.now(UTC)
        await self._s.flush()

    # -------------------------------------------------------------------------------------------- writes
    async def save(
        self, customer: CustomerSession, address: AddressIn, consent_in: ConsentIn, *, make_default: bool, evidence: dict[str, Any]
    ) -> tuple[CustomerAddress, bool, CustomerConsent]:
        if not consent_in.address_save:
            raise ConsentRequired()
        if consent_in.notice_version != self._settings.address_save_notice_version:
            raise ValidationFailed(details=[{"field": "consent.notice_version", "issue": "notice_outdated"}])
        a, phone = self._validated(address)
        now = datetime.now(UTC)
        consent = await self._consents.give(
            merchant_id=customer.merchant_id, store_id=customer.store_id, customer_id=customer.customer_id,
            notice_version=consent_in.notice_version, evidence=evidence, now=now,
        )
        digest = self._dedupe_hash(customer.customer_id, a.normalized)
        row = await self._s.scalar(
            select(CustomerAddress).where(
                CustomerAddress.customer_id == customer.customer_id, CustomerAddress.normalized_hash == digest, CustomerAddress.status == "active"
            )
        )
        created = row is None
        if row is None:
            count = await self._s.scalar(
                select(func.count()).select_from(CustomerAddress).where(
                    CustomerAddress.customer_id == customer.customer_id, CustomerAddress.status == "active"
                )
            )
            if (count or 0) >= self._settings.max_saved_addresses:
                raise AddressLimitReached()
            row = CustomerAddress(id=uuid7(), merchant_id=customer.merchant_id, customer_id=customer.customer_id,
                                  origin_store_id=customer.store_id, status="active", normalized_hash=digest, is_default=False)
            self._write_fields(row, a, phone, address.label)
            self._s.add(row)
            await self._s.flush()
            make_default = make_default or count == 0
        await self._consents.grant(consent, row.id, now=now)
        if make_default:
            await self.set_default(row, customer)
        return row, created, consent

    async def update(self, row: CustomerAddress, customer: CustomerSession, address: AddressIn, *, make_default: bool | None) -> CustomerAddress:
        a, phone = self._validated(address)
        digest = self._dedupe_hash(customer.customer_id, a.normalized)
        clash = await self._s.scalar(
            select(CustomerAddress.id).where(
                CustomerAddress.customer_id == customer.customer_id, CustomerAddress.normalized_hash == digest,
                CustomerAddress.status == "active", CustomerAddress.id != row.id,
            )
        )
        if clash is not None:
            raise Conflict(code="duplicate_address", message="This address is already saved.")
        self._write_fields(row, a, phone, address.label if address.label is not None else row.label)
        row.normalized_hash = digest
        await self._s.flush()
        if make_default:
            await self.set_default(row, customer)
        return row

    async def set_default(self, row: CustomerAddress, customer: CustomerSession) -> None:
        await self._s.execute(
            update(CustomerAddress)
            .where(CustomerAddress.customer_id == customer.customer_id, CustomerAddress.is_default.is_(True), CustomerAddress.id != row.id)
            .values(is_default=False)
        )
        row.is_default = True
        await self._s.flush()

    async def erase(self, row: CustomerAddress, *, reason: str) -> None:
        """Delete = erase: every field is wiped and every grant revoked; only a PII-free tombstone remains."""
        now = datetime.now(UTC)
        for f in ENCRYPTED_FIELDS:
            setattr(row, f"{f}_enc", None)
        row.city = row.state_code = row.pincode = row.normalized_hash = row.label = None
        row.is_default = False
        row.status, row.deleted_at, row.deleted_reason = "deleted", now, reason[:32]
        await self._s.flush()
        await self._consents.revoke_grants_for_address(row.id, now=now)

    async def erase_if_ungranted(self, address_ids: list[uuid.UUID], *, reason: str) -> int:
        still = await self._consents.still_granted(address_ids)
        erased = 0
        for aid in set(address_ids) - still:
            row = await self._s.scalar(select(CustomerAddress).where(CustomerAddress.id == aid, CustomerAddress.status == "active").with_for_update())
            if row is not None:
                await self.erase(row, reason=reason)
                erased += 1
        return erased
