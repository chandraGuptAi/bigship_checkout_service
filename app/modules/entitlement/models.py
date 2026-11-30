from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import Uuid

from app.core.database import Base, TimestampMixin, UUIDPrimaryKeyMixin


class Entitlement(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Store assignment of a merchant-level product. Rows are created on connect; the merchant can unassign.

    An assignment is not a licence: a valid subscription is still required (EntitlementService computes both).
    """

    __tablename__ = "entitlements"
    __table_args__ = (UniqueConstraint("store_id", "product_code"),)

    merchant_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("merchants.id"), nullable=False)
    store_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("stores.id"), nullable=False)
    product_code: Mapped[str] = mapped_column(String(32), ForeignKey("products.code"), nullable=False)
    assigned: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    assigned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    unassigned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
