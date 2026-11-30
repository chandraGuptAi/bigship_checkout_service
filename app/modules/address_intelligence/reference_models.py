"""Indian PIN directory: versioned postal reference datasets (public reference data, shared by all tenants).

Not tenant data, so there is no merchant_id. RLS still applies: the runtime role may only read; writes need the
named maintenance bypass (system_context), so request code can never alter the reference by accident.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime

from sqlalchemy import Boolean, CheckConstraint, Date, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint, text
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import Uuid

from app.core.database import Base, UUIDPrimaryKeyMixin, check_in, utcnow

DATASET_KINDS = ("official", "synthetic_fixture")
DATASET_STATUSES = ("staged", "active", "retired", "failed")


class PostalDataset(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "postal_datasets"
    __table_args__ = (
        CheckConstraint(check_in("kind", DATASET_KINDS), name="kind"),
        CheckConstraint(check_in("status", DATASET_STATUSES), name="status"),
        CheckConstraint("status <> 'active' OR activated_at IS NOT NULL", name="active_has_activation_time"),
        Index("uq_postal_datasets_one_active", "status", unique=True, postgresql_where=text("status = 'active'")),
    )

    version: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    kind: Mapped[str] = mapped_column(String(24), nullable=False)
    source: Mapped[str] = mapped_column(String(200), nullable=False)
    source_url: Mapped[str | None] = mapped_column(String(500))
    license: Mapped[str] = mapped_column(String(200), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="staged")
    checksum_sha256: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    record_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    pin_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    rejected_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    effective_date: Mapped[date | None] = mapped_column(Date)
    imported_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow, server_default=text("now()"))
    activated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    retired_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    notes: Mapped[str | None] = mapped_column(Text)


class PostalRecord(UUIDPrimaryKeyMixin, Base):
    """One post office under one PIN. A PIN usually has several; a PIN is never assumed to map to one city.

    UUID key (not a sequence): the runtime role has no sequence privileges, by design.
    """

    __tablename__ = "postal_records"
    __table_args__ = (
        UniqueConstraint("dataset_id", "pincode", "post_office", "district"),
        CheckConstraint("pincode ~ '^[1-9][0-9]{5}$'", name="pincode_format"),
        Index("ix_postal_records_dataset_id_pincode", "dataset_id", "pincode"),
    )

    dataset_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("postal_datasets.id", ondelete="CASCADE"), nullable=False)
    pincode: Mapped[str] = mapped_column(String(6), nullable=False)
    post_office: Mapped[str] = mapped_column(String(150), nullable=False)
    office_type: Mapped[str | None] = mapped_column(String(16))
    delivery: Mapped[bool | None] = mapped_column(Boolean)
    locality: Mapped[str | None] = mapped_column(String(150))
    district: Mapped[str] = mapped_column(String(100), nullable=False)
    state_name: Mapped[str] = mapped_column(String(100), nullable=False)
    state_code: Mapped[str | None] = mapped_column(String(8))
    country: Mapped[str] = mapped_column(String(2), nullable=False, default="IN")
