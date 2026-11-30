from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, Index, String, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import Uuid

from app.core.database import Base, TimestampMixin, UUIDPrimaryKeyMixin, check_in, utcnow

PRODUCT_CODES = ("ADDRESS_FILL", "ADDRESS_INTELLIGENCE", "CX_RISK")
IMPLEMENTATION_STATUSES = ("pending", "available")
SUBSCRIPTION_STATUSES = ("active", "grace", "expired", "cancelled", "suspended")
SUBSCRIPTION_SOURCES = ("vaas", "mock")


class Product(Base):
    """Product catalogue. ``implementation_status`` stays ``pending`` until the business module ships (Phases 3-5)."""

    __tablename__ = "products"
    __table_args__ = (
        CheckConstraint(check_in("code", PRODUCT_CODES), name="code"),
        CheckConstraint(check_in("implementation_status", IMPLEMENTATION_STATUSES), name="implementation_status"),
    )

    code: Mapped[str] = mapped_column(String(32), primary_key=True)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    implementation_status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), default=utcnow, nullable=False)


class Subscription(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Mirror of a VaaS subscription. VaaS is the source of truth; this table is never edited by merchants."""

    __tablename__ = "subscriptions"
    __table_args__ = (
        CheckConstraint(check_in("status", SUBSCRIPTION_STATUSES), name="status"),
        CheckConstraint(check_in("environment", ("sandbox", "production")), name="environment"),
        CheckConstraint(check_in("source", SUBSCRIPTION_SOURCES), name="source"),
        CheckConstraint("status <> 'grace' OR grace_until IS NOT NULL", name="grace_needs_deadline"),
        Index("ix_subscriptions_merchant_id_product_code_environment", "merchant_id", "product_code", "environment"),
    )

    merchant_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("merchants.id"), nullable=False)
    product_code: Mapped[str] = mapped_column(String(32), ForeignKey("products.code"), nullable=False)
    environment: Mapped[str] = mapped_column(String(16), nullable=False)
    vaas_subscription_ref: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    current_period_start: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    current_period_end: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    grace_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    quota: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    features: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    vaas_version: Mapped[int] = mapped_column(BigInteger, nullable=False)
    source: Mapped[str] = mapped_column(String(8), nullable=False)
    synced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), default=utcnow, nullable=False)
