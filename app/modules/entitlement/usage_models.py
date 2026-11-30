"""Usage metering tables (owned by ``entitlement``; merchant-scoped with forced RLS).

* ``usage_records``: one row per billable-candidate event, made idempotent by ``(merchant_id, idempotency_key)``.
  Durable accounting. Store-level aggregation reads it.
* ``usage_counters``: merchant-level running total per (product, environment, metric, period). Quota enforcement
  increments it with one conditional upsert, which is atomic under concurrency.

No prices, rates or charging rules are stored or implied (Q12). VaaS owns billing.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, Index, Integer, PrimaryKeyConstraint, String, UniqueConstraint, text
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import Uuid

from app.core.database import Base, UUIDPrimaryKeyMixin, check_in

PERIOD_RE = r"^\d{4}-(0[1-9]|1[0-2])$"


class UsageRecord(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "usage_records"
    __table_args__ = (
        UniqueConstraint("merchant_id", "idempotency_key"),
        CheckConstraint("quantity > 0", name="quantity_positive"),
        CheckConstraint(check_in("environment", ("sandbox", "production")), name="environment"),
        CheckConstraint(f"period_key ~ '{PERIOD_RE}'", name="period_key_format"),
        Index("ix_usage_records_merchant_id_period_key", "merchant_id", "period_key"),
        Index("ix_usage_records_store_id_period_key", "store_id", "period_key"),
    )

    merchant_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("merchants.id"), nullable=False)
    store_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("stores.id"), nullable=False)
    product_code: Mapped[str] = mapped_column(String(32), ForeignKey("products.code"), nullable=False)
    environment: Mapped[str] = mapped_column(String(16), nullable=False)
    metric: Mapped[str] = mapped_column(String(48), nullable=False)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    period_key: Mapped[str] = mapped_column(String(7), nullable=False)  # UTC calendar month (Q12: billing period TBD)
    idempotency_key: Mapped[str] = mapped_column(String(160), nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=text("now()"))


class UsageCounter(Base):
    __tablename__ = "usage_counters"
    __table_args__ = (
        PrimaryKeyConstraint("merchant_id", "product_code", "environment", "metric", "period_key"),
        CheckConstraint("used >= 0", name="used_non_negative"),
    )

    merchant_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("merchants.id"), nullable=False)
    product_code: Mapped[str] = mapped_column(String(32), ForeignKey("products.code"), nullable=False)
    environment: Mapped[str] = mapped_column(String(16), nullable=False)
    metric: Mapped[str] = mapped_column(String(48), nullable=False)
    period_key: Mapped[str] = mapped_column(String(7), nullable=False)
    used: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=text("now()"))
