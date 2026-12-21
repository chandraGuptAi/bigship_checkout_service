from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import Uuid

from app.core.database import Base, TimestampMixin, UUIDPrimaryKeyMixin, check_in

ENVIRONMENTS = ("sandbox", "production")
PLATFORMS = ("woocommerce", "bagisto", "laravel", "php")
CONNECTION_STATUSES = ("pending", "connected", "disconnected", "suspended")
FALLBACK_POLICIES = ("allow_all_methods",)  # the only safe default until CX Risk exists (Phase 5)


class Store(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "stores"
    __table_args__ = (
        UniqueConstraint("merchant_id", "environment", "site_url"),
        # One live owner per site and environment: blocks reassignment to another merchant (DATABASE_DESIGN §1).
        Index(
            "uq_stores_live_site",
            "environment",
            "site_url",
            unique=True,
            postgresql_where=text("connection_status IN ('connected', 'suspended')"),
        ),
        Index("ix_stores_merchant_id_created_at", "merchant_id", "created_at"),
        CheckConstraint(check_in("environment", ENVIRONMENTS), name="environment"),
        CheckConstraint(check_in("platform", PLATFORMS), name="platform"),
        CheckConstraint(check_in("connection_status", CONNECTION_STATUSES), name="connection_status"),
        CheckConstraint(check_in("fallback_policy", FALLBACK_POLICIES), name="fallback_policy"),
        CheckConstraint("connection_status <> 'connected' OR connected_at IS NOT NULL", name="connected_at_set"),
        CheckConstraint("config_version >= 1", name="config_version_positive"),
    )

    merchant_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("merchants.id"), nullable=False)
    platform: Mapped[str] = mapped_column(String(16), nullable=False, default="woocommerce")
    environment: Mapped[str] = mapped_column(String(16), nullable=False)
    site_url: Mapped[str] = mapped_column(String(2048), nullable=False)  # canonical: scheme://host[:port][/path]
    site_host: Mapped[str] = mapped_column(String(253), nullable=False)
    display_name: Mapped[str | None] = mapped_column(String(200))
    connection_status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    current_installation_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("plugin_installations.id", use_alter=True)
    )
    current_credential_family_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True))
    capabilities: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    fallback_policy: Mapped[str] = mapped_column(String(32), nullable=False, default="allow_all_methods")
    config_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    last_heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    webhook_secret_enc: Mapped[str | None] = mapped_column(Text)
    connected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    disconnected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
