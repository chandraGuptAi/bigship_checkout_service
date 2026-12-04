from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import Uuid

from app.core.database import Base, TimestampMixin, UUIDPrimaryKeyMixin, check_in

ACCOUNT_STATUSES = ("active", "disabled")


class MerchantAccount(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A login created through this platform's signup. One account owns exactly one merchant (provider ``local``).

    The email is stored lower-case; the mobile number as 10 digits. Passwords are stored only as scrypt hashes.
    Email and mobile verification are not implemented yet, so ``*_verified_at`` stay empty.
    """

    __tablename__ = "merchant_accounts"
    __table_args__ = (
        UniqueConstraint("email"),
        UniqueConstraint("mobile"),
        UniqueConstraint("merchant_id"),
        CheckConstraint(check_in("status", ACCOUNT_STATUSES), name="status"),
    )

    merchant_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("merchants.id"), nullable=False)
    email: Mapped[str] = mapped_column(String(254), nullable=False)
    mobile: Mapped[str] = mapped_column(String(10), nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    full_name: Mapped[str] = mapped_column(String(120), nullable=False)
    business_name: Mapped[str] = mapped_column(String(200), nullable=False)
    website: Mapped[str | None] = mapped_column(String(2048))
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="active")
    email_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    mobile_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
