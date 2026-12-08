"""Customer address vault and checkout confirmations. Merchant-scoped with forced RLS (ADR-010).

Identifying fields are envelope-encrypted per row and field (context ``customer_addresses.<field>|<row id>``).
City, state code, PIN and country stay plain for validation (DATABASE_DESIGN §3). On deletion every field, the
plain ones included, is wiped and only a tombstone remains, so erasure does not depend on key destruction.
``customer_id`` is a bare UUID (ADR-001 rule 4).
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import Boolean, CheckConstraint, DateTime, ForeignKey, Index, String, Text, UniqueConstraint, text
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import Uuid

from app.core.database import Base, TimestampMixin, UUIDPrimaryKeyMixin, check_in

ADDRESS_STATUSES = ("active", "deleted")
ENCRYPTED_FIELDS = ("first_name", "last_name", "phone", "company", "line1", "line2", "landmark")
CONFIRMATION_SOURCES = ("saved", "edited", "manual")
VALIDATION_STATUSES = ("ok", "needs_attention", "incomplete")


class CustomerAddress(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "customer_addresses"
    __table_args__ = (
        CheckConstraint(check_in("status", ADDRESS_STATUSES), name="status"),
        CheckConstraint(
            "status <> 'active' OR (first_name_enc IS NOT NULL AND line1_enc IS NOT NULL AND city IS NOT NULL "
            "AND pincode IS NOT NULL AND normalized_hash IS NOT NULL)",
            name="active_is_complete",
        ),
        CheckConstraint(
            "status <> 'deleted' OR (deleted_at IS NOT NULL AND first_name_enc IS NULL AND last_name_enc IS NULL AND phone_enc IS NULL "
            "AND company_enc IS NULL AND line1_enc IS NULL AND line2_enc IS NULL AND landmark_enc IS NULL AND city IS NULL "
            "AND pincode IS NULL AND normalized_hash IS NULL AND NOT is_default)",
            name="deleted_is_erased",
        ),
        Index("uq_customer_addresses_dedupe", "customer_id", "normalized_hash", unique=True, postgresql_where=text("status = 'active'")),
        Index("uq_customer_addresses_one_default", "customer_id", unique=True, postgresql_where=text("status = 'active' AND is_default")),
        Index("ix_customer_addresses_merchant_id_customer_id", "merchant_id", "customer_id"),
    )

    merchant_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("merchants.id"), nullable=False)
    customer_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    origin_store_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("stores.id"), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="active")
    label: Mapped[str | None] = mapped_column(String(32))
    first_name_enc: Mapped[str | None] = mapped_column(Text)
    last_name_enc: Mapped[str | None] = mapped_column(Text)
    phone_enc: Mapped[str | None] = mapped_column(Text)
    company_enc: Mapped[str | None] = mapped_column(Text)
    line1_enc: Mapped[str | None] = mapped_column(Text)
    line2_enc: Mapped[str | None] = mapped_column(Text)
    landmark_enc: Mapped[str | None] = mapped_column(Text)
    city: Mapped[str | None] = mapped_column(String(80))
    state_code: Mapped[str | None] = mapped_column(String(8))
    pincode: Mapped[str | None] = mapped_column(String(6))
    country: Mapped[str] = mapped_column(String(2), nullable=False, default="IN")
    normalized_hash: Mapped[str | None] = mapped_column(String(64))  # keyed; dedupe within one customer only
    is_default: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deleted_reason: Mapped[str | None] = mapped_column(String(32))


class AddressConfirmation(UUIDPrimaryKeyMixin, Base):
    """The customer-confirmed address source for one checkout: outcome, order number and an encrypted, expiring address snapshot."""

    __tablename__ = "address_confirmations"
    __table_args__ = (
        UniqueConstraint("store_id", "checkout_ref"),
        CheckConstraint(check_in("source", CONFIRMATION_SOURCES), name="source"),
        CheckConstraint(check_in("validation_status", VALIDATION_STATUSES), name="validation_status"),
        Index("ix_address_confirmations_merchant_id_created_at", "merchant_id", "created_at"),
    )

    merchant_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("merchants.id"), nullable=False)
    store_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("stores.id"), nullable=False)
    customer_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True))
    address_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True))
    checkout_ref: Mapped[str] = mapped_column(String(64), nullable=False)  # keyed hash of the checkout session
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    validation_status: Mapped[str] = mapped_column(String(16), nullable=False)
    issue_codes: Mapped[str | None] = mapped_column(String(256))  # comma-separated codes, never values
    provider_status: Mapped[str] = mapped_column(String(24), nullable=False, default="unavailable")
    order_ref: Mapped[str | None] = mapped_column(String(64))  # the store's order number, for the seller
    # The confirmed address (encrypted), so the seller sees which address the order used; cleared after expiry.
    address_snapshot_enc: Mapped[str | None] = mapped_column(Text)
    snapshot_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=text("now()"))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=text("now()"))
