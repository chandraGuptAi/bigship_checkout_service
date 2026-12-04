from __future__ import annotations

from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base, TimestampMixin, UUIDPrimaryKeyMixin, check_in

KYC_STATUSES = ("not_started", "in_progress", "verified", "action_required", "unknown")
MERCHANT_STATUSES = ("active", "suspended", "closed")
IDENTITY_PROVIDERS = ("mock", "bigship", "local")


class Merchant(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Local reference to a BigShip merchant. Identity, passwords and KYC remain in BigShip/VaaS."""

    __tablename__ = "merchants"
    __table_args__ = (
        UniqueConstraint("identity_provider", "bigship_merchant_ref"),
        CheckConstraint(check_in("identity_provider", IDENTITY_PROVIDERS), name="identity_provider"),
        CheckConstraint(check_in("kyc_status", KYC_STATUSES), name="kyc_status"),
        CheckConstraint(check_in("status", MERCHANT_STATUSES), name="status"),
    )

    identity_provider: Mapped[str] = mapped_column(String(16), nullable=False)  # mock | bigship | local (own signup)
    bigship_merchant_ref: Mapped[str] = mapped_column(String(64), nullable=False)
    profile_ref: Mapped[str | None] = mapped_column(String(128))
    display_name: Mapped[str | None] = mapped_column(String(200))
    kyc_status: Mapped[str] = mapped_column(String(24), nullable=False, default="unknown")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="active")
    identity_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
