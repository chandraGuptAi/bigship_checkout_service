from __future__ import annotations

import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.modules.customer_identity.schemas import CheckoutSession


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid", str_max_length=200)


class AddressIn(_In):
    """Shopper-entered address. Lengths are generous; the stricter rules live in assist.assess (reported, not echoed)."""

    first_name: str | None = Field(default=None, max_length=80)
    last_name: str | None = Field(default=None, max_length=80)
    phone: str | None = Field(default=None, max_length=32)
    company: str | None = Field(default=None, max_length=120)
    line1: str | None = Field(default=None, max_length=200)
    line2: str | None = Field(default=None, max_length=200)
    landmark: str | None = Field(default=None, max_length=120)
    city: str | None = Field(default=None, max_length=80)
    state: str | None = Field(default=None, max_length=64)
    pincode: str | None = Field(default=None, max_length=12)
    country: Literal["IN"] = "IN"
    label: str | None = Field(default=None, pattern=r"^[\w .'-]{1,32}$")


class ConsentIn(_In):
    address_save: bool
    notice_version: str = Field(pattern=r"^[A-Za-z0-9._-]{1,32}$")


class SaveAddressIn(_In):
    address: AddressIn
    consent: ConsentIn
    make_default: bool = False


class UpdateAddressIn(_In):
    address: AddressIn
    make_default: bool | None = None


class SelectIn(_In):
    checkout_session: str = CheckoutSession


class AssistIn(_In):
    address: AddressIn


class ConfirmIn(_In):
    checkout_session: str = CheckoutSession
    source: Literal["saved", "edited", "manual"]
    address_id: uuid.UUID | None = None
    address: AddressIn
    order_ref: str | None = Field(default=None, pattern=r"^[A-Za-z0-9._#/-]{1,64}$")


class ConsentCreateIn(_In):
    purpose: Literal["address_save"]
    notice_version: str = Field(pattern=r"^[A-Za-z0-9._-]{1,32}$")


class Issue(BaseModel):
    field: str
    code: str


class AssistOut(BaseModel):
    status: Literal["ok", "needs_attention", "incomplete"]
    issues: list[Issue]
    normalized: dict[str, str | None]
    changed_fields: list[str]
    state_name: str | None
    provider: str
    provider_status: str
    suggestion: dict[str, str] | None  # evidence-backed only; never applied without the customer
    deliverability_guaranteed: Literal[False] = False


class AddressPreview(BaseModel):
    """Masked view of a saved address. The checkout list (``GET /addresses``) also fills the full fields below, so a
    verified customer can tell their addresses apart, as on Amazon. Other responses leave them empty."""

    id: uuid.UUID
    label: str | None
    is_default: bool
    name_preview: str | None
    line1_preview: str | None
    city: str
    state_code: str | None
    pincode: str
    country: str
    last_used_at: datetime | None
    name: str | None = None
    line1: str | None = None
    line2: str | None = None
    landmark: str | None = None
    state_name: str | None = None


class AddressFull(BaseModel):
    id: uuid.UUID
    label: str | None
    is_default: bool
    first_name: str
    last_name: str | None
    phone: str | None
    company: str | None
    line1: str
    line2: str | None
    landmark: str | None
    city: str
    state_code: str | None
    state_name: str | None
    pincode: str
    country: str


class ConsentOut(BaseModel):
    id: uuid.UUID
    purpose: str
    notice_version: str
    status: str
    granted_at: datetime
    revoked_at: datetime | None


class AddressListOut(BaseModel):
    items: list[AddressPreview]
    max_addresses: int
    consent: ConsentOut | None
    current_notice_version: str


class SavedAddressOut(BaseModel):
    address: AddressPreview
    created: bool
    consent: ConsentOut


class ConfirmOut(BaseModel):
    confirmation_id: uuid.UUID
    source: str
    validation: AssistOut


class RevokeConsentOut(BaseModel):
    consent_id: uuid.UUID
    addresses_erased: int


class ActivityItem(BaseModel):
    """One checkout where the customer confirmed an address. Outcome only: no customer, phone or address text."""

    id: uuid.UUID
    created_at: datetime
    store_id: uuid.UUID
    store_name: str
    source: str  # saved | edited | manual
    validation_status: str
    issues: list[str]
    returning_customer: bool
    order_ref: str | None = None
    address: dict[str, str] | None = None  # the address the order used (seller console); null once the snapshot expires


class ActivityOut(BaseModel):
    items: list[ActivityItem]
    total: int
    by_source: dict[str, int]
    by_quality: dict[str, int]
