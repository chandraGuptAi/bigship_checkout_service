"""Persisted CX Risk evaluations (merchant-scoped, forced RLS). Reasons hold codes and counts only, never customer data."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, SmallInteger, String, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import Uuid

from app.core.database import Base, UUIDPrimaryKeyMixin, check_in, utcnow

RISK_LEVELS = ("LOW", "MEDIUM", "HIGH", "INSUFFICIENT_DATA")


class CxAssessment(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "cx_assessments"
    __table_args__ = (
        CheckConstraint(check_in("risk_level", RISK_LEVELS), name="risk_level"),
        UniqueConstraint("store_id", "eval_ref", name="uq_cx_assessments_store_ref"),
        Index("ix_cx_assessments_merchant_created", "merchant_id", "created_at"),
    )

    merchant_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("merchants.id"), nullable=False)
    store_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("stores.id"), nullable=False)
    eval_ref: Mapped[str] = mapped_column(String(100), nullable=False)  # checkout binding or order ref; re-evaluation replaces
    risk_level: Mapped[str] = mapped_column(String(18), nullable=False)
    score: Mapped[int | None] = mapped_column(SmallInteger)
    reasons: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False)
    decision: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    rule_version: Mapped[str] = mapped_column(String(16), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow, server_default=text("now()"))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow, server_default=text("now()"))
