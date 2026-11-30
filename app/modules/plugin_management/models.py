from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import Uuid

from app.core.database import Base, TimestampMixin, UUIDPrimaryKeyMixin, check_in, utcnow
from app.modules.plugin_management.state import INSTALLATION_STATES

RELEASE_CHANNELS = ("stable", "beta", "dev")
RELEASE_STATUSES = ("draft", "published", "yanked")
DOWNLOAD_PURPOSES = ("merchant_download", "update")
OPERATIONAL_STATUSES = ("ok", "degraded", "error")
_BOUND_STATES = "('REGISTERED', 'PENDING_AUTHORIZATION', 'DISCONNECTED')"


class PluginRelease(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "plugin_releases"
    __table_args__ = (
        UniqueConstraint("plugin_slug", "platform", "version"),
        CheckConstraint(check_in("channel", RELEASE_CHANNELS), name="channel"),
        CheckConstraint(check_in("status", RELEASE_STATUSES), name="status"),
        CheckConstraint("status <> 'published' OR published_at IS NOT NULL", name="published_at_set"),
        CheckConstraint("sha256 ~ '^[0-9a-f]{64}$'", name="sha256_hex"),
    )

    plugin_slug: Mapped[str] = mapped_column(String(64), nullable=False)
    plugin_name: Mapped[str] = mapped_column(String(128), nullable=False)
    platform: Mapped[str] = mapped_column(String(16), nullable=False)
    version: Mapped[str] = mapped_column(String(32), nullable=False)
    api_contract_version: Mapped[str] = mapped_column(String(16), nullable=False)
    channel: Mapped[str] = mapped_column(String(16), nullable=False)
    min_wp: Mapped[str] = mapped_column(String(16), nullable=False)
    min_php: Mapped[str] = mapped_column(String(16), nullable=False)
    min_wc: Mapped[str] = mapped_column(String(16), nullable=False)
    tested_wp: Mapped[str | None] = mapped_column(String(16))
    tested_wc: Mapped[str | None] = mapped_column(String(16))
    min_supported_connector_version: Mapped[str] = mapped_column(String(32), nullable=False)
    artifact_key: Mapped[str] = mapped_column(String(255), nullable=False)
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    signature: Mapped[str] = mapped_column(Text, nullable=False)
    signing_key_id: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="draft")
    production_ready: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    release_notes: Mapped[str | None] = mapped_column(Text)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), default=utcnow, nullable=False)


class PluginInstallation(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "plugin_installations"
    __table_args__ = (
        CheckConstraint(check_in("status", INSTALLATION_STATES), name="status"),
        CheckConstraint(
            "previous_status IS NULL OR " + check_in("previous_status", INSTALLATION_STATES), name="previous_status"
        ),
        CheckConstraint(check_in("environment", ("sandbox", "production")), name="environment"),
        # Lifecycle constraint: every state past authorisation must be bound to a merchant and store.
        CheckConstraint(
            f"status IN {_BOUND_STATES} OR (merchant_id IS NOT NULL AND store_id IS NOT NULL)", name="bound_when_authorized"
        ),
        CheckConstraint(
            "operational_status IS NULL OR " + check_in("operational_status", OPERATIONAL_STATUSES), name="operational_status"
        ),
        Index("ix_plugin_installations_merchant_id_status", "merchant_id", "status"),
        Index("ix_plugin_installations_store_id", "store_id"),
    )

    installation_uid: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False, unique=True)
    merchant_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), ForeignKey("merchants.id"))
    store_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), ForeignKey("stores.id"))
    environment: Mapped[str] = mapped_column(String(16), nullable=False)
    site_url: Mapped[str] = mapped_column(String(2048), nullable=False)
    site_host: Mapped[str] = mapped_column(String(253), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="REGISTERED")
    previous_status: Mapped[str | None] = mapped_column(String(32))
    plugin_version: Mapped[str] = mapped_column(String(32), nullable=False)
    wp_version: Mapped[str | None] = mapped_column(String(16))
    wc_version: Mapped[str | None] = mapped_column(String(16))
    php_version: Mapped[str | None] = mapped_column(String(16))
    supports_classic: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    supports_blocks: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    hpos_enabled: Mapped[bool | None] = mapped_column(Boolean)
    operational_status: Mapped[str | None] = mapped_column(String(16))
    config_revision: Mapped[int | None] = mapped_column(Integer)
    last_sync_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error_code: Mapped[str | None] = mapped_column(String(64))
    last_heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_checklist: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    registered_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), default=utcnow, nullable=False)
    authorized_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    activated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deactivated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    suspended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    disconnected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PluginDownload(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "plugin_downloads"
    __table_args__ = (
        CheckConstraint(check_in("purpose", DOWNLOAD_PURPOSES), name="purpose"),
        CheckConstraint("expires_at > issued_at", name="expiry_after_issue"),
        Index("ix_plugin_downloads_merchant_id_issued_at", "merchant_id", "issued_at"),
    )

    merchant_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("merchants.id"), nullable=False)
    release_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("plugin_releases.id"), nullable=False)
    installation_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), ForeignKey("plugin_installations.id"))
    purpose: Mapped[str] = mapped_column(String(24), nullable=False)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    issued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ip_hash: Mapped[str | None] = mapped_column(String(64))


class PluginHeartbeat(UUIDPrimaryKeyMixin, Base):
    """PII-free connector health report. Never contains customer, order or unrelated site data."""

    __tablename__ = "plugin_heartbeats"
    __table_args__ = (
        Index("ix_plugin_heartbeats_installation_id_received_at", "installation_id", text("received_at DESC")),
        Index("ix_plugin_heartbeats_merchant_id_received_at", "merchant_id", text("received_at DESC")),
        CheckConstraint(check_in("operational_status", OPERATIONAL_STATUSES), name="operational_status"),
    )

    installation_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("plugin_installations.id"), nullable=False
    )
    merchant_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("merchants.id"), nullable=False)
    store_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("stores.id"), nullable=False)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), default=utcnow, nullable=False)
    plugin_version: Mapped[str] = mapped_column(String(32), nullable=False)
    config_revision: Mapped[int | None] = mapped_column(Integer)
    operational_status: Mapped[str] = mapped_column(String(16), nullable=False)
    capabilities: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    last_sync_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error_code: Mapped[str | None] = mapped_column(String(64))
