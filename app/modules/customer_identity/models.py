"""Customer identity tables. All rows are merchant-scoped and protected by RLS (ARCHITECTURE ADR-010).

A customer exists per merchant: the same phone number at two merchants is two unrelated customers, and their
blind indexes differ because the merchant id is part of the index purpose. Cross-merchant discovery is therefore
impossible at the application layer, at the database layer (RLS) and for anyone reading a database dump.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint, text
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import Uuid

from app.core.database import Base, TimestampMixin, UUIDPrimaryKeyMixin, check_in

CUSTOMER_STATUSES = ("active", "locked", "deleted")
IDENTITY_KINDS = ("phone",)
OTP_PURPOSES = ("login", "reauth")
OTP_STATUSES = ("pending", "verified", "failed", "expired", "superseded")
SESSION_STATUSES = ("active", "rotated", "revoked")


class Customer(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "customers"
    __table_args__ = (
        CheckConstraint(check_in("status", CUSTOMER_STATUSES), name="status"),
        Index("ix_customers_merchant_id_created_at", "merchant_id", "created_at"),
    )

    merchant_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("merchants.id"), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="active")
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class CustomerIdentity(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A verified phone number. ``value_enc`` is envelope-encrypted; ``value_bidx`` is the keyed lookup hash."""

    __tablename__ = "customer_identities"
    __table_args__ = (
        UniqueConstraint("merchant_id", "kind", "value_bidx"),
        CheckConstraint(check_in("kind", IDENTITY_KINDS), name="kind"),
        Index("ix_customer_identities_customer_id", "customer_id"),
    )

    merchant_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("merchants.id"), nullable=False)
    customer_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("customers.id", ondelete="CASCADE"), nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False, default="phone")
    value_enc: Mapped[str] = mapped_column(Text, nullable=False)
    value_bidx: Mapped[str] = mapped_column(String(96), nullable=False)
    bidx_key_version: Mapped[str] = mapped_column(String(16), nullable=False)
    verified_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class OtpChallenge(UUIDPrimaryKeyMixin, Base):
    """One OTP delivery. Only a keyed hash of the code is stored. Consumption is a single conditional UPDATE."""

    __tablename__ = "otp_challenges"
    __table_args__ = (
        CheckConstraint(check_in("purpose", OTP_PURPOSES), name="purpose"),
        CheckConstraint(check_in("status", OTP_STATUSES), name="status"),
        CheckConstraint("attempts >= 0 AND attempts <= max_attempts", name="attempts_bounded"),
        CheckConstraint("purpose <> 'reauth' OR session_family_id IS NOT NULL", name="reauth_needs_session"),
        Index("ix_otp_challenges_store_id_phone_bidx_status", "store_id", "phone_bidx", "status"),
        Index("ix_otp_challenges_merchant_id_created_at", "merchant_id", "created_at"),
    )

    merchant_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("merchants.id"), nullable=False)
    store_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("stores.id"), nullable=False)
    purpose: Mapped[str] = mapped_column(String(16), nullable=False, default="login")
    phone_bidx: Mapped[str] = mapped_column(String(96), nullable=False)
    phone_enc: Mapped[str] = mapped_column(Text, nullable=False)
    checkout_binding: Mapped[str] = mapped_column(String(64), nullable=False)  # HMAC of the store's checkout session
    session_family_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True))  # reauth: the session being stepped up
    code_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=text("now()"))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ip_hash: Mapped[str | None] = mapped_column(String(64))


class TrustedSession(UUIDPrimaryKeyMixin, Base):
    """A customer session at one store. Tokens rotate; a family shares one absolute expiry and is revoked as a unit."""

    __tablename__ = "trusted_sessions"
    __table_args__ = (
        CheckConstraint(check_in("status", SESSION_STATUSES), name="status"),
        CheckConstraint("expires_at > created_at", name="expiry_after_creation"),
        Index("ix_trusted_sessions_store_id_customer_id", "store_id", "customer_id", postgresql_where=text("status = 'active'")),
        Index("ix_trusted_sessions_family_id", "family_id"),
        Index("uq_trusted_sessions_one_active_per_family", "family_id", unique=True, postgresql_where=text("status = 'active'")),
    )

    merchant_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("merchants.id"), nullable=False)
    store_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("stores.id"), nullable=False)
    customer_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("customers.id", ondelete="CASCADE"), nullable=False)
    family_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    parent_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True))
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="active")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=text("now()"))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)  # absolute, never extended
    authenticated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)  # last OTP for this family
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    rotated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_reason: Mapped[str | None] = mapped_column(String(32))
