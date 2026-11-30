"""Consents and address grants. Merchant-scoped with forced RLS (ADR-010).

``customer_id`` and ``address_id`` are bare UUIDs: cross-module foreign keys are allowed only to the tenant anchors
``merchants`` and ``stores`` (ADR-001 rule 4). The services check them instead.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, String, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import Uuid

from app.core.database import Base, TimestampMixin, UUIDPrimaryKeyMixin, check_in

CONSENT_PURPOSES = ("address_save",)  # cross_store_address_reuse stays unavailable (pinned off, D8)
CONSENT_STATUSES = ("active", "revoked")
GRANT_STATUSES = ("active", "revoked")


class CustomerConsent(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A purpose-specific, versioned, revocable consent given at one store (DPDP: specific, informed, revocable)."""

    __tablename__ = "customer_consents"
    __table_args__ = (
        CheckConstraint(check_in("purpose", CONSENT_PURPOSES), name="purpose"),
        CheckConstraint(check_in("status", CONSENT_STATUSES), name="status"),
        CheckConstraint("status <> 'revoked' OR revoked_at IS NOT NULL", name="revoked_at_set"),
        Index("uq_customer_consents_one_active", "customer_id", "store_id", "purpose", unique=True, postgresql_where=text("status = 'active'")),
        Index("ix_customer_consents_merchant_id_customer_id", "merchant_id", "customer_id"),
    )

    merchant_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("merchants.id"), nullable=False)
    store_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("stores.id"), nullable=False)
    customer_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    purpose: Mapped[str] = mapped_column(String(32), nullable=False)
    notice_version: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="active")
    granted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_reason: Mapped[str | None] = mapped_column(String(32))
    evidence: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))  # PII-free


class AddressGrant(UUIDPrimaryKeyMixin, Base):
    """Store S may show address A only while an active grant (A, S) exists under an active consent."""

    __tablename__ = "address_grants"
    __table_args__ = (
        CheckConstraint(check_in("status", GRANT_STATUSES), name="status"),
        Index("uq_address_grants_one_active", "address_id", "store_id", unique=True, postgresql_where=text("status = 'active'")),
        Index("ix_address_grants_store_id_customer_id", "store_id", "customer_id"),
        Index("ix_address_grants_consent_id", "consent_id"),
    )

    merchant_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("merchants.id"), nullable=False)
    store_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("stores.id"), nullable=False)
    customer_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    address_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    consent_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("customer_consents.id"), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="active")
    granted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
