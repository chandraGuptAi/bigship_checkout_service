"""Address Intelligence tenant data: assessments, reasons, reviews and review actions (merchant-scoped, forced RLS).

Sensitive content (the address snapshot with suggestions, and free-text notes) is envelope-encrypted per row. Reasons
are PII-free codes. The snapshot is purged after the retention period while scores and reasons stay for analytics.
Scoring rule versions are public, immutable reference rows (read-all RLS like the PIN directory).
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import Boolean, CheckConstraint, DateTime, Float, ForeignKey, Index, Integer, SmallInteger, String, Text, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import Uuid

from app.core.database import Base, UUIDPrimaryKeyMixin, check_in, utcnow

QUALITY_STATUSES = ("HIGH_QUALITY", "NEEDS_ATTENTION", "INCOMPLETE", "UNABLE_TO_ASSESS")
CONFIDENCE = ("HIGH", "MEDIUM", "LOW")
CONSISTENCY = ("CONSISTENT", "INCONSISTENT", "UNVERIFIED")
SOURCES = ("checkout", "order", "api", "review")
ACTIONS_RECOMMENDED = ("NONE", "REVIEW", "REQUEST_IMPROVEMENT", "MANUAL_CHECK")
REVIEW_STATES = ("PENDING_REVIEW", "CONFIRMED", "IMPROVEMENT_REQUESTED", "CORRECTED", "RESOLVED", "CANCELLED")
REVIEW_ACTIONS = ("open", "confirm", "request_improvement", "record_correction", "reassess", "resolve", "cancel", "override")
TERMINAL_REVIEW_STATES = ("RESOLVED", "CANCELLED")
SUGGESTION_OUTCOMES = ("accepted", "partially_accepted", "dismissed")
# Snapshots (encrypted address + suggestions) are kept only where a later step needs them: order review and the
# reassessment of a review. Checkout assistance and plain API scoring keep scores, reasons and PII-free suggestion
# metadata only.
SNAPSHOT_SOURCES = ("order", "review")


class ScoringRuleVersion(Base):
    __tablename__ = "address_scoring_rules"
    __table_args__ = (CheckConstraint(check_in("status", ("active", "retired")), name="status"),)

    version: Mapped[str] = mapped_column(String(16), primary_key=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    definition: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow, server_default=text("now()"))


class AddressAssessment(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "address_assessments"
    __table_args__ = (
        CheckConstraint(check_in("quality_status", QUALITY_STATUSES), name="quality_status"),
        CheckConstraint(check_in("evidence_confidence", CONFIDENCE), name="evidence_confidence"),
        CheckConstraint(check_in("consistency", CONSISTENCY), name="consistency"),
        CheckConstraint(check_in("source", SOURCES), name="source"),
        CheckConstraint(check_in("recommended_action", ACTIONS_RECOMMENDED), name="recommended_action"),
        CheckConstraint("quality_score IS NULL OR (quality_score >= 0 AND quality_score <= 100)", name="score_range"),
        CheckConstraint("completeness >= 0 AND completeness <= 1", name="completeness_range"),
        CheckConstraint("suggestion_outcome IS NULL OR " + check_in("suggestion_outcome", SUGGESTION_OUTCOMES), name="suggestion_outcome"),
        CheckConstraint("address_snapshot_enc IS NULL OR snapshot_expires_at IS NOT NULL", name="snapshot_has_expiry"),
        CheckConstraint("snapshot_purged_at IS NULL OR address_snapshot_enc IS NULL", name="purged_snapshot_is_empty"),
        CheckConstraint("order_ref IS NULL OR source IN ('order', 'review')", name="order_ref_source"),
        Index("uq_address_assessments_idempotency", "store_id", "idempotency_key", unique=True, postgresql_where=text("idempotency_key IS NOT NULL")),
        Index("ix_address_assessments_merchant_id_created_at", "merchant_id", "created_at"),
        Index("ix_address_assessments_store_id_order_ref", "store_id", "order_ref"),
        Index("ix_address_assessments_store_id_created_at", "store_id", "created_at"),
        Index("ix_address_assessments_snapshot_expires_at", "snapshot_expires_at", postgresql_where=text("address_snapshot_enc IS NOT NULL")),
    )

    merchant_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("merchants.id"), nullable=False)
    store_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("stores.id"), nullable=False)
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    order_ref: Mapped[str | None] = mapped_column(String(64))
    checkout_ref: Mapped[str | None] = mapped_column(String(64))  # keyed hash, never the raw checkout session
    idempotency_key: Mapped[str | None] = mapped_column(String(128))
    input_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)  # merchant-keyed HMAC of the address
    address_snapshot_enc: Mapped[str | None] = mapped_column(Text)  # original + normalized + suggestions (encrypted)
    snapshot_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # purge due after this
    snapshot_purged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    quality_score: Mapped[int | None] = mapped_column(SmallInteger)
    quality_status: Mapped[str] = mapped_column(String(24), nullable=False)
    evidence_confidence: Mapped[str] = mapped_column(String(8), nullable=False)
    consistency: Mapped[str] = mapped_column(String(16), nullable=False)
    completeness: Mapped[float] = mapped_column(Float, nullable=False)
    address_type: Mapped[str] = mapped_column(String(16), nullable=False)
    recommended_action: Mapped[str] = mapped_column(String(24), nullable=False)
    rule_version: Mapped[str] = mapped_column(String(16), ForeignKey("address_scoring_rules.version"), nullable=False)
    reference_dataset_version: Mapped[str | None] = mapped_column(String(64))
    reference_dataset_kind: Mapped[str | None] = mapped_column(String(24))
    provider_status: Mapped[str] = mapped_column(String(24), nullable=False, default="not_configured")
    provider_evidence: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))  # provenance, PII-free
    dimensions: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))  # PII-free
    suggestion_count: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=0)
    # [{field, reason, evidence_source, confidence}] -- no current or suggested values (those are customer data)
    suggestion_fields: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False, server_default=text("'[]'::jsonb"))
    suggestion_outcome: Mapped[str | None] = mapped_column(String(24))  # reported by the connector after the customer chose
    suggestion_outcome_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    supersedes_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), ForeignKey("address_assessments.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow, server_default=text("now()"))


class AddressAssessmentReason(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "address_assessment_reasons"
    __table_args__ = (
        Index("ix_address_assessment_reasons_assessment_id", "assessment_id"),
        Index("ix_address_assessment_reasons_merchant_id_code", "merchant_id", "code"),
    )

    merchant_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("merchants.id"), nullable=False)
    assessment_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("address_assessments.id", ondelete="CASCADE"), nullable=False)
    code: Mapped[str] = mapped_column(String(48), nullable=False)
    dimension: Mapped[str] = mapped_column(String(24), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    severity: Mapped[str] = mapped_column(String(8), nullable=False)
    field: Mapped[str | None] = mapped_column(String(16))
    message: Mapped[str] = mapped_column(String(200), nullable=False)  # fixed text per code, never customer input


class AddressReview(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "address_reviews"
    __table_args__ = (
        CheckConstraint(check_in("state", REVIEW_STATES), name="state"),
        CheckConstraint("NOT overridden OR state = 'RESOLVED'", name="override_resolves"),
        CheckConstraint("(state IN ('RESOLVED', 'CANCELLED')) = (closed_at IS NOT NULL)", name="closed_at_matches_state"),
        CheckConstraint("version >= 1", name="version_positive"),
        Index("uq_address_reviews_origin_assessment", "origin_assessment_id", unique=True),
        # At most one open review per order: re-sending an order event reuses it.
        Index("uq_address_reviews_open_order", "store_id", "order_ref", unique=True,
              postgresql_where=text("order_ref IS NOT NULL AND state NOT IN ('RESOLVED', 'CANCELLED')")),
        Index("ix_address_reviews_merchant_id_state", "merchant_id", "state"),
        Index("ix_address_reviews_store_id_order_ref", "store_id", "order_ref"),
        Index("ix_address_reviews_merchant_id_opened_at", "merchant_id", "opened_at"),
    )

    merchant_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("merchants.id"), nullable=False)
    store_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("stores.id"), nullable=False)
    origin_assessment_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("address_assessments.id"), nullable=False)
    current_assessment_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("address_assessments.id"), nullable=False)
    order_ref: Mapped[str | None] = mapped_column(String(64))
    state: Mapped[str] = mapped_column(String(24), nullable=False, default="PENDING_REVIEW")
    overridden: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)  # optimistic concurrency (If-Match / expected_version)
    opened_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow, server_default=text("now()"))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow, server_default=text("now()"))
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AddressReviewAction(UUIDPrimaryKeyMixin, Base):
    """Append-only review history. A DB trigger rejects UPDATE/DELETE outside the maintenance bypass (purge, KEK re-wrap)."""

    __tablename__ = "address_review_actions"
    __table_args__ = (
        CheckConstraint(check_in("action", REVIEW_ACTIONS), name="action"),
        CheckConstraint(check_in("notification_status", ("not_applicable", "not_sent")), name="notification_status"),
        CheckConstraint(check_in("actor_type", ("merchant_user", "store", "system")), name="actor_type"),
        CheckConstraint("correction_source IS NULL OR correction_source = 'customer_confirmed'", name="correction_source"),
        Index("ix_address_review_actions_review_id_created_at", "review_id", "created_at"),
        Index("uq_address_review_actions_idempotency", "review_id", "idempotency_key", unique=True,
              postgresql_where=text("idempotency_key IS NOT NULL")),
    )

    merchant_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("merchants.id"), nullable=False)
    review_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("address_reviews.id", ondelete="CASCADE"), nullable=False)
    action: Mapped[str] = mapped_column(String(24), nullable=False)
    from_state: Mapped[str | None] = mapped_column(String(24))
    to_state: Mapped[str] = mapped_column(String(24), nullable=False)
    actor_type: Mapped[str] = mapped_column(String(16), nullable=False)
    actor_ref: Mapped[str] = mapped_column(String(128), nullable=False)
    note_enc: Mapped[str | None] = mapped_column(Text)
    new_assessment_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), ForeignKey("address_assessments.id"))
    notification_status: Mapped[str] = mapped_column(String(16), nullable=False, default="not_applicable")
    correction_source: Mapped[str | None] = mapped_column(String(24))
    idempotency_key: Mapped[str | None] = mapped_column(String(128))
    request_fingerprint: Mapped[str | None] = mapped_column(String(64))  # action + parameters, to detect key reuse
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow, server_default=text("now()"))
