from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, String, func, text
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import Uuid

from app.core.database import Base, UUIDPrimaryKeyMixin, check_in, utcnow

REQUEST_STATUSES = ("pending", "approved", "denied", "expired", "exchanged")
FAMILY_STATUSES = ("active", "revoked")
CREDENTIAL_STATUSES = ("active", "rotated", "revoked")


class AuthorizationRequest(UUIDPrimaryKeyMixin, Base):
    """A connect attempt started by the plugin (`/connect/initiate`). ``id`` is the opaque connect_request_id."""

    __tablename__ = "authorization_requests"
    __table_args__ = (
        CheckConstraint(check_in("status", REQUEST_STATUSES), name="status"),
        CheckConstraint(check_in("environment", ("sandbox", "production")), name="environment"),
        CheckConstraint("status IN ('pending', 'expired') OR decided_at IS NOT NULL", name="decided_at_set"),
        CheckConstraint("status NOT IN ('approved', 'exchanged') OR merchant_id IS NOT NULL", name="approved_has_merchant"),
        Index("ix_authorization_requests_installation_id_created_at", "installation_id", "created_at"),
    )

    installation_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("plugin_installations.id"), nullable=False
    )
    environment: Mapped[str] = mapped_column(String(16), nullable=False)
    site_url: Mapped[str] = mapped_column(String(2048), nullable=False)
    redirect_uri: Mapped[str] = mapped_column(String(2048), nullable=False)
    code_challenge: Mapped[str] = mapped_column(String(64), nullable=False)
    state: Mapped[str] = mapped_column(String(128), nullable=False)  # opaque to us; the plugin verifies it
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    merchant_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), ForeignKey("merchants.id"))
    store_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), ForeignKey("stores.id"))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), default=utcnow, nullable=False)


class AuthorizationCode(UUIDPrimaryKeyMixin, Base):
    """Single-use, 60-second code. Only its keyed hash is stored. Consumption is one atomic UPDATE."""

    __tablename__ = "authorization_codes"
    __table_args__ = (CheckConstraint("expires_at > created_at", name="expiry_after_creation"),)

    request_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("authorization_requests.id"), nullable=False, unique=True
    )
    code_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    merchant_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("merchants.id"), nullable=False)
    store_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("stores.id"), nullable=False)
    installation_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("plugin_installations.id"), nullable=False
    )
    family_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True))  # set on exchange; revoked on replay
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), default=utcnow, nullable=False)


class RefreshTokenFamily(UUIDPrimaryKeyMixin, Base):
    """All refresh tokens descended from one code exchange. Reuse of any rotated member revokes the whole family."""

    __tablename__ = "refresh_token_families"
    __table_args__ = (
        CheckConstraint(check_in("status", FAMILY_STATUSES), name="status"),
        CheckConstraint("status <> 'revoked' OR revoked_at IS NOT NULL", name="revoked_at_set"),
        Index("ix_refresh_token_families_store_id_status", "store_id", "status"),
    )

    merchant_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("merchants.id"), nullable=False)
    store_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("stores.id"), nullable=False)
    installation_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("plugin_installations.id"), nullable=False
    )
    environment: Mapped[str] = mapped_column(String(16), nullable=False)
    scopes: Mapped[str] = mapped_column(String(255), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="active")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), default=utcnow, nullable=False)
    last_rotated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_reason: Mapped[str | None] = mapped_column(String(64))


class StoreCredential(UUIDPrimaryKeyMixin, Base):
    """One refresh token generation. Exactly one ``active`` member per family (partial unique index)."""

    __tablename__ = "store_credentials"
    __table_args__ = (
        CheckConstraint(check_in("status", CREDENTIAL_STATUSES), name="status"),
        Index("uq_store_credentials_one_active_per_family", "family_id", unique=True, postgresql_where=text("status = 'active'")),
        Index("ix_store_credentials_store_id_status", "store_id", "status"),
    )

    family_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("refresh_token_families.id"), nullable=False
    )
    merchant_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("merchants.id"), nullable=False)
    store_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("stores.id"), nullable=False)
    refresh_token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="active")
    issued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    rotated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
