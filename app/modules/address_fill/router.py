"""Address Fill APIs (store-facing; WordPress calls these server-to-server, ADR-002).

All routes need an operational ``ADDRESS_FILL`` entitlement. Customer routes also need a trusted session bound to
the calling store. Consent routes live here because revoking a consent erases addresses, which is this module's
job (dependency direction: address_fill -> consent).
"""

from __future__ import annotations

import uuid
import json
from datetime import UTC, datetime, timedelta

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import Container, ContainerDep, SessionDep
from app.core.exceptions import FeatureDisabled, NotFound, ReauthenticationRequired, ValidationFailed
from app.core.principals import StorePrincipal
from app.core.security import hash_secret
from app.modules.address_fill.assist import IN_STATES, assess
from app.modules.address_fill.interfaces import ProviderAddress
from app.modules.address_fill.models import AddressConfirmation
from app.modules.address_fill.schemas import (
    ActivityItem,
    ActivityOut,
    AddressFull,
    AddressListOut,
    AddressPreview,
    AssistIn,
    AssistOut,
    ConfirmIn,
    ConfirmOut,
    ConsentCreateIn,
    ConsentOut,
    Issue,
    RevokeConsentOut,
    SaveAddressIn,
    SavedAddressOut,
    SelectIn,
    UpdateAddressIn,
)
from app.modules.address_fill.service import AddressVault
from app.modules.audit.interfaces import AuditEntry
from app.modules.audit.service import AuditService
from app.modules.authentication.dependencies import StoreDep
from app.modules.configuration.interfaces import address_fill_settings
from app.modules.consent.interfaces import ConsentService
from app.modules.customer_identity.dependencies import CustomerDep, OptionalCustomerDep
from app.modules.customer_identity.interfaces import CustomerSession
from app.modules.entitlement.dependencies import require_product
from app.modules.entitlement.usage import UsageMeter
from app.modules.merchant.dependencies import MerchantDep
from app.modules.store.models import Store

router = APIRouter(prefix="/address-fill", tags=["address-fill"], dependencies=[Depends(require_product("ADDRESS_FILL"))])
# Merchant console (seller login, not a store token): what happened at checkout, without any customer data.
merchant_router = APIRouter(prefix="/address-fill", tags=["address-fill"])
consent_router = APIRouter(prefix="/consents", tags=["address-fill"], dependencies=[Depends(require_product("ADDRESS_FILL"))])


def confirmation_context(confirmation_id: uuid.UUID) -> str:
    return f"address_confirmations.address_snapshot_enc|{confirmation_id}"


def _confirmed_address(c: Container, row: AddressConfirmation) -> dict[str, str] | None:
    if not row.address_snapshot_enc or (row.snapshot_expires_at and row.snapshot_expires_at <= datetime.now(UTC)):
        return None
    return json.loads(c.cipher.decrypt(row.address_snapshot_enc, context=confirmation_context(row.id)))


def _vault(session: AsyncSession, c: Container) -> AddressVault:
    return AddressVault(session, cipher=c.cipher, pepper=c.pepper, settings=c.settings)


async def _require_retrieval(session: AsyncSession, store_id: uuid.UUID) -> None:
    if not (await address_fill_settings(session, store_id)).saved_address_retrieval:
        raise FeatureDisabled()


def _require_recent_otp(customer: CustomerSession, c: Container) -> None:
    if not customer.recently_authenticated(datetime.now(UTC), c.settings.customer_reauth_window_s):
        raise ReauthenticationRequired()


async def _audit(session: AsyncSession, c: Container, principal: StorePrincipal, action: str, resource_id: str | None, **meta: object) -> None:
    await AuditService(session, pepper=c.pepper).record(AuditEntry(
        actor_type="customer", merchant_id=principal.merchant_id, store_id=principal.store_id, action=action,
        resource_type="customer_address", resource_id=resource_id, outcome="success", metadata=dict(meta),  # type: ignore[arg-type]
    ))


def _consent_out(c: object | None) -> ConsentOut | None:
    if c is None:
        return None
    return ConsentOut(id=c.id, purpose=c.purpose, notice_version=c.notice_version, status=c.status,  # type: ignore[attr-defined]
                      granted_at=c.granted_at, revoked_at=c.revoked_at)  # type: ignore[attr-defined]


async def _assess_with_provider(c: Container, address: dict[str, str | None], idempotency_key: str) -> AssistOut:
    a = assess(address)
    provider = c.address_provider
    result = None
    if a.status != "incomplete" and provider is not None and provider.name != "none":
        n = a.normalized
        result = await provider.check(
            ProviderAddress(line1=n["line1"] or "", line2=n.get("line2"), landmark=n.get("landmark"), city=n["city"] or "",
                            state=IN_STATES.get(n["state"] or "", n["state"] or ""), pincode=n["pincode"] or ""),
            idempotency_key=idempotency_key,
        )
    return AssistOut(
        status=a.status, issues=[Issue(**i) for i in a.issues], normalized=a.normalized, changed_fields=a.changed_fields,
        state_name=IN_STATES.get(a.normalized.get("state") or ""), provider=provider.name if provider else "none",
        provider_status=result.status if result else "unavailable", suggestion=result.suggestion if result else None,
    )


# --------------------------------------------------------------------------------------------------- vault


@router.get("/addresses", response_model=AddressListOut, summary="Eligible saved addresses for this verified customer at this store")
async def list_addresses(customer: CustomerDep, session: SessionDep, c: ContainerDep) -> AddressListOut:
    await _require_retrieval(session, customer.store_id)
    vault = _vault(session, c)
    rows = await vault.eligible(customer)
    consent = await ConsentService(session).active(customer_id=customer.customer_id, store_id=customer.store_id)
    return AddressListOut(items=[vault.listing(r) for r in rows], max_addresses=c.settings.max_saved_addresses,
                          consent=_consent_out(consent), current_notice_version=c.settings.address_save_notice_version)


@router.post("/addresses/{address_id}/select", response_model=AddressFull, summary="Reveal one eligible address after the customer picks it")
async def select_address(
    address_id: uuid.UUID, body: SelectIn, customer: CustomerDep, principal: StoreDep, session: SessionDep, c: ContainerDep
) -> AddressFull:
    await _require_retrieval(session, customer.store_id)
    vault = _vault(session, c)
    row = await vault.get_eligible(address_id, customer)
    # One retrieval per (checkout session, address): re-selecting in the same checkout is not counted twice.
    key = hash_secret(f"{principal.store_id}|{body.checkout_session}|{row.id}", pepper=c.pepper, purpose="usage-retrieval")
    await UsageMeter(session).record(principal, product="ADDRESS_FILL", metric="address_retrieval", idempotency_key=f"address_retrieval:{key}")
    await vault.mark_used(row)
    await _audit(session, c, principal, "address.selected", str(row.id))
    return vault.full(row)


@router.post("/addresses", response_model=SavedAddressOut, status_code=201, summary="Save an address (explicit consent required)")
async def save_address(
    body: SaveAddressIn, customer: CustomerDep, principal: StoreDep, session: SessionDep, c: ContainerDep, response: Response
) -> SavedAddressOut:
    await _require_retrieval(session, customer.store_id)
    vault = _vault(session, c)
    row, created, consent = await vault.save(
        customer, body.address, body.consent, make_default=body.make_default,
        evidence={"channel": "checkout", "store_id": str(customer.store_id), "notice_version": body.consent.notice_version},
    )
    if not created:
        response.status_code = 200  # idempotent: the same address saved twice is one entry
    await _audit(session, c, principal, "address.saved", str(row.id), created=created)
    return SavedAddressOut(address=vault.preview(row), created=created, consent=_consent_out(consent))  # type: ignore[arg-type]


@router.patch("/addresses/{address_id}", response_model=AddressPreview, summary="Edit a saved address (fresh OTP required)")
async def update_address(
    address_id: uuid.UUID, body: UpdateAddressIn, customer: CustomerDep, principal: StoreDep, session: SessionDep, c: ContainerDep
) -> AddressPreview:
    vault = _vault(session, c)
    row = await vault.get_eligible(address_id, customer, for_update=True)  # ownership before re-auth: no oracle
    _require_recent_otp(customer, c)
    row = await vault.update(row, customer, body.address, make_default=body.make_default)
    await _audit(session, c, principal, "address.updated", str(row.id))
    return vault.preview(row)


@router.post("/addresses/{address_id}/default", response_model=AddressPreview, summary="Make an eligible address the default")
async def default_address(address_id: uuid.UUID, customer: CustomerDep, session: SessionDep, c: ContainerDep) -> AddressPreview:
    vault = _vault(session, c)
    row = await vault.get_eligible(address_id, customer, for_update=True)
    await vault.set_default(row, customer)
    return vault.preview(row)


@router.delete("/addresses/{address_id}", status_code=204, summary="Delete (erase) a saved address (fresh OTP required)")
async def delete_address(address_id: uuid.UUID, customer: CustomerDep, principal: StoreDep, session: SessionDep, c: ContainerDep) -> Response:
    vault = _vault(session, c)
    row = await vault.get_eligible(address_id, customer, for_update=True)
    _require_recent_otp(customer, c)
    await vault.erase(row, reason="customer_deleted")
    await _audit(session, c, principal, "address.erased", str(address_id), reason="customer_deleted")
    return Response(status_code=204)


# ------------------------------------------------------------------------------------------ assist, confirm


@router.post("/assist", response_model=AssistOut, summary="Basic normalisation and required-field validation (no scoring)")
async def assist(body: AssistIn, principal: StoreDep, session: SessionDep, c: ContainerDep) -> AssistOut:
    if not (await address_fill_settings(session, principal.store_id)).basic_address_assistance:
        raise FeatureDisabled()
    key = hash_secret(str(uuid.uuid4()), pepper=c.pepper, purpose="assist-idem")[:40]
    return await _assess_with_provider(c, body.address.model_dump(exclude={"label", "country", "phone"}), key)


@router.post("/confirm", response_model=ConfirmOut, summary="Record the customer-confirmed address source for this checkout")
async def confirm(body: ConfirmIn, principal: StoreDep, customer: OptionalCustomerDep, session: SessionDep, c: ContainerDep) -> ConfirmOut:
    address_id = None
    if body.source in ("saved", "edited"):
        if customer is None or body.address_id is None:
            raise NotFound()
        address_id = (await _vault(session, c).get_eligible(body.address_id, customer)).id
    checkout_ref = hash_secret(f"{principal.store_id}|{body.checkout_session}", pepper=c.pepper, purpose="address-confirmation")
    validation = await _assess_with_provider(c, body.address.model_dump(exclude={"label", "country", "phone"}), checkout_ref[:40])
    row = await session.scalar(
        select(AddressConfirmation).where(AddressConfirmation.store_id == principal.store_id, AddressConfirmation.checkout_ref == checkout_ref)
    )
    if row is None:
        row = AddressConfirmation(merchant_id=principal.merchant_id, store_id=principal.store_id, checkout_ref=checkout_ref)
        session.add(row)
    row.customer_id = customer.customer_id if customer else None
    row.address_id = address_id
    row.source = body.source
    row.validation_status = validation.status
    row.issue_codes = ",".join(sorted({i.code for i in validation.issues}))[:256] or None
    row.provider_status = validation.provider_status
    row.updated_at = datetime.now(UTC)
    if body.order_ref:
        row.order_ref = body.order_ref
    await session.flush()
    snapshot = {k: v for k, v in body.address.model_dump(exclude={"label", "country"}).items() if v}
    row.address_snapshot_enc = c.cipher.encrypt(json.dumps(snapshot), context=confirmation_context(row.id))
    row.snapshot_expires_at = row.updated_at + timedelta(days=c.settings.address_assessment_snapshot_days)
    await UsageMeter(session).record(principal, product="ADDRESS_FILL", metric="address_confirmation", idempotency_key=f"address_confirmation:{checkout_ref}")
    return ConfirmOut(confirmation_id=row.id, source=row.source, validation=validation)


# ----------------------------------------------------------------------------------------------- consents


@consent_router.post("", response_model=ConsentOut, status_code=201, summary="Record address-save consent at this store")
async def give_consent(body: ConsentCreateIn, customer: CustomerDep, principal: StoreDep, session: SessionDep, c: ContainerDep) -> ConsentOut:
    if body.notice_version != c.settings.address_save_notice_version:
        raise ValidationFailed(details=[{"field": "notice_version", "issue": "notice_outdated"}])
    consent = await ConsentService(session).give(
        merchant_id=customer.merchant_id, store_id=customer.store_id, customer_id=customer.customer_id, notice_version=body.notice_version,
        evidence={"channel": "checkout", "notice_version": body.notice_version},
    )
    await AuditService(session, pepper=c.pepper).record(AuditEntry(
        actor_type="customer", merchant_id=principal.merchant_id, store_id=principal.store_id, action="consent.given",
        resource_type="consent", resource_id=str(consent.id), outcome="success", metadata={"purpose": body.purpose},
    ))
    return _consent_out(consent)  # type: ignore[return-value]


@consent_router.get("", response_model=list[ConsentOut], summary="This customer's consents at this store")
async def list_consents(customer: CustomerDep, session: SessionDep) -> list[ConsentOut]:
    rows = await ConsentService(session).list(customer_id=customer.customer_id, store_id=customer.store_id)
    return [_consent_out(r) for r in rows]  # type: ignore[misc]


@consent_router.delete("/{consent_id}", response_model=RevokeConsentOut, summary="Revoke consent; addresses no longer granted anywhere are erased")
async def revoke_consent(consent_id: uuid.UUID, customer: CustomerDep, principal: StoreDep, session: SessionDep, c: ContainerDep) -> RevokeConsentOut:
    address_ids = await ConsentService(session).revoke(consent_id, customer_id=customer.customer_id, store_id=customer.store_id)
    erased = await _vault(session, c).erase_if_ungranted(address_ids, reason="consent_revoked")
    await AuditService(session, pepper=c.pepper).record(AuditEntry(
        actor_type="customer", merchant_id=principal.merchant_id, store_id=principal.store_id, action="consent.revoked",
        resource_type="consent", resource_id=str(consent_id), outcome="success", metadata={"addresses_erased": erased},
    ))
    return RevokeConsentOut(consent_id=consent_id, addresses_erased=erased)



# ----------------------------------------------------------------------------------------------- merchant


@merchant_router.get("/activity", response_model=ActivityOut, summary="Recent checkouts that used Address Fill, with the order number and the address the order used (merchant)")
async def activity(
    principal: MerchantDep, session: SessionDep, c: ContainerDep, store_id: uuid.UUID | None = None, source: str | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20, offset: Annotated[int, Query(ge=0)] = 0,
) -> ActivityOut:
    where = [AddressConfirmation.merchant_id == principal.merchant_id]
    if store_id is not None:
        where.append(AddressConfirmation.store_id == store_id)
    by_source = {k: int(n) for k, n in (await session.execute(
        select(AddressConfirmation.source, func.count()).where(*where).group_by(AddressConfirmation.source))).all()}
    by_quality = {k: int(n) for k, n in (await session.execute(
        select(AddressConfirmation.validation_status, func.count()).where(*where).group_by(AddressConfirmation.validation_status))).all()}
    if source is not None:
        where.append(AddressConfirmation.source == source)
    total = int(await session.scalar(select(func.count()).select_from(AddressConfirmation).where(*where)) or 0)
    rows = (await session.execute(
        select(AddressConfirmation, Store.display_name, Store.site_url).join(Store, Store.id == AddressConfirmation.store_id)
        .where(*where).order_by(AddressConfirmation.created_at.desc()).limit(limit).offset(offset)
    )).all()
    items = [ActivityItem(
        id=r.id, created_at=r.created_at, store_id=r.store_id, store_name=name or url, source=r.source,
        validation_status=r.validation_status, issues=[i for i in (r.issue_codes or "").split(",") if i],
        returning_customer=r.customer_id is not None, order_ref=r.order_ref, address=_confirmed_address(c, r),
    ) for r, name, url in rows]
    return ActivityOut(items=items, total=total, by_source=by_source, by_quality=by_quality)
