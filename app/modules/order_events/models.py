"""Order history for CX Risk: merchant-scoped orders, idempotent events and a small PostgreSQL job queue (forced RLS).

No customer PII is stored: ``customer_key`` is a keyed hash (merchant-scoped, so the same person at two merchants has two
unrelated keys; cross-merchant sharing is disabled).
"""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import Boolean, CheckConstraint, DateTime, ForeignKey, Index, Integer, Numeric, String, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import Uuid

from app.core.database import Base, UUIDPrimaryKeyMixin, check_in, utcnow

PAYMENT_METHODS = ("COD", "PREPAID")
ORDER_STATUSES = ("PLACED", "CANCELLED", "DELIVERED", "RTO")
EVENT_TYPES = ("order_placed", "order_cancelled", "delivered", "rto")
EVENT_SOURCES = ("plugin", "erp", "merchant")
LOGISTICS_EVENTS = ("delivered", "rto")  # accepted only from verified logistics sources (ERP / merchant credential)
JOB_STATUSES = ("pending", "done", "failed")


class CxOrder(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "cx_orders"
    __table_args__ = (
        CheckConstraint(check_in("payment_method", PAYMENT_METHODS), name="payment_method"),
        CheckConstraint(check_in("status", ORDER_STATUSES), name="status"),
        UniqueConstraint("store_id", "order_ref", name="uq_cx_orders_store_order"),
        Index("ix_cx_orders_merchant_customer", "merchant_id", "customer_key"),
        Index("ix_cx_orders_merchant_placed", "merchant_id", "placed_at"),
    )

    merchant_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("merchants.id"), nullable=False)
    store_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("stores.id"), nullable=False)
    order_ref: Mapped[str] = mapped_column(String(64), nullable=False)
    customer_key: Mapped[str] = mapped_column(String(64), nullable=False)
    payment_method: Mapped[str] = mapped_column(String(8), nullable=False)
    amount: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    status: Mapped[str] = mapped_column(String(12), nullable=False, default="PLACED", server_default="PLACED")
    assessment_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True))  # the CX Risk evaluation shown at checkout, if any
    placed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    outcome_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    outcome_source: Mapped[str | None] = mapped_column(String(12))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow, server_default=text("now()"))


class OrderEvent(UUIDPrimaryKeyMixin, Base):
    """Every accepted event, once. ``applied`` is false while the order it refers to is still unknown (out-of-order delivery)."""

    __tablename__ = "cx_order_events"
    __table_args__ = (
        CheckConstraint(check_in("event_type", EVENT_TYPES), name="event_type"),
        CheckConstraint(check_in("source", EVENT_SOURCES), name="source"),
        UniqueConstraint("store_id", "event_id", name="uq_cx_order_events_store_event"),
        Index("ix_cx_order_events_pending", "store_id", "order_ref", postgresql_where=text("NOT applied")),
    )

    merchant_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("merchants.id"), nullable=False)
    store_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("stores.id"), nullable=False)
    event_id: Mapped[str] = mapped_column(String(100), nullable=False)
    order_ref: Mapped[str] = mapped_column(String(64), nullable=False)
    event_type: Mapped[str] = mapped_column(String(20), nullable=False)
    source: Mapped[str] = mapped_column(String(12), nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    applied: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow, server_default=text("now()"))


class Job(UUIDPrimaryKeyMixin, Base):
    """Minimal durable queue (``FOR UPDATE SKIP LOCKED``). First consumer: ERP outcome checks."""

    __tablename__ = "jobs"
    __table_args__ = (
        CheckConstraint(check_in("status", JOB_STATUSES), name="status"),
        UniqueConstraint("dedupe_key", name="uq_jobs_dedupe_key"),
        Index("ix_jobs_due", "run_at", postgresql_where=text("status = 'pending'")),
    )

    merchant_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("merchants.id"), nullable=False)
    kind: Mapped[str] = mapped_column(String(40), nullable=False)
    dedupe_key: Mapped[str] = mapped_column(String(160), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    status: Mapped[str] = mapped_column(String(8), nullable=False, default="pending", server_default="pending")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    run_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    last_error: Mapped[str | None] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow, server_default=text("now()"))
