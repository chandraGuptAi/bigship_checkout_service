"""Address Intelligence API contracts (v1). Responses never echo free text the customer did not just send in the same
request; stored addresses are only returned decrypted to the merchant (review detail) or the owning store."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.modules.address_fill.schemas import AddressIn
from app.shared.address.types import StructuredAddress

ReviewActionName = Literal["confirm", "request_improvement", "record_correction", "reassess", "resolve", "close", "cancel", "override"]


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid", str_max_length=200)


def to_structured(a: AddressIn) -> StructuredAddress:
    return StructuredAddress(line1=a.line1, line2=a.line2, landmark=a.landmark, city=a.city, state=a.state, pincode=a.pincode,
                             country=a.country, first_name=a.first_name, last_name=a.last_name, company=a.company)


class AssessIn(_In):
    """``checkout_session`` marks a checkout-time call (metered once per checkout); without it, the call is an API call."""

    address: AddressIn
    checkout_session: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{16,128}$")


class OrderAssessIn(_In):
    order_ref: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9._:-]+$")
    address: AddressIn
    checkout_session: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{16,128}$")


class SuggestionOutcomeIn(_In):
    outcome: Literal["accepted", "partially_accepted", "dismissed"]


class ReviewActionIn(_In):
    action: ReviewActionName
    note: str | None = Field(default=None, max_length=500)
    reason: str | None = Field(default=None, max_length=500)
    corrected_address: AddressIn | None = None
    customer_confirmed: bool = False
    expected_version: int | None = Field(default=None, ge=1)


class CheckOut(BaseModel):
    code: str
    dimension: str
    status: str
    severity: str
    field: str | None
    message: str


class SuggestionOut(BaseModel):
    field: str
    current: str | None
    suggested: str
    reason: str
    evidence_source: str
    confidence: str
    requires_customer_confirmation: bool = True


class ProviderOut(BaseModel):
    provider: str
    status: str
    error: str | None = None
    gate: str | None = None
    sources: list[str] = []
    affects_score: bool = False


class VerifyOut(BaseModel):
    quality_status: str
    evidence_confidence: str
    consistency: str
    recommended_action: str
    reasons: list[CheckOut]
    reference_available: bool
    reference_dataset_version: str | None
    reference_is_test_data: bool
    rule_version: str
    provider: ProviderOut
    deliverability_guaranteed: Literal[False] = False


class NormalizeOut(BaseModel):
    normalized: dict[str, str | None]
    components: dict[str, Any]
    changed_fields: list[str]
    address_type: str
    note: str = "Normalised values are suggestions; the customer's address is never changed without their confirmation."


class SuggestOut(BaseModel):
    suggestions: list[SuggestionOut]
    rule_version: str
    reference_dataset_version: str | None


class AssessmentOut(BaseModel):
    assessment_id: uuid.UUID
    store_id: uuid.UUID
    source: str
    order_ref: str | None
    quality_score: int | None
    quality_status: str
    evidence_confidence: str
    consistency: str
    completeness: float
    address_type: str
    recommended_action: str
    rule_version: str
    ruleset_version: str  # alias kept for the original contract wording
    reference_dataset_version: str | None
    reference_is_test_data: bool
    dimensions: dict[str, Any]
    reasons: list[CheckOut]
    suggestions: list[SuggestionOut] | None  # null when not retained (only present on the creating response or a retained snapshot)
    suggestion_count: int
    suggestion_fields: list[dict[str, Any]]
    suggestion_outcome: str | None
    provider: ProviderOut
    snapshot_retained: bool
    snapshot_expires_at: datetime | None
    supersedes_id: uuid.UUID | None
    created_at: datetime
    replayed: bool = False
    review_id: uuid.UUID | None = None
    deliverability_guaranteed: Literal[False] = False
    address: dict[str, Any] | None = None  # the address as entered: seller console only, null when not kept (checkout/API) or purged


class AssessmentListOut(BaseModel):
    items: list[AssessmentOut]
    next_cursor: str | None


class ReviewHistoryOut(BaseModel):
    id: str
    action: str
    from_state: str | None
    to_state: str
    actor_type: str
    actor_ref: str
    note: str | None
    new_assessment_id: str | None
    notification_status: str
    correction_source: str | None
    created_at: str


class ReviewOut(BaseModel):
    review_id: uuid.UUID
    store_id: uuid.UUID
    order_ref: str | None
    state: str
    version: int
    overridden: bool
    origin_assessment_id: uuid.UUID
    current_assessment_id: uuid.UUID
    current_quality_score: int | None = None
    current_quality_status: str | None = None
    opened_at: datetime
    updated_at: datetime
    closed_at: datetime | None
    allowed_actions: list[str]
    history: list[ReviewHistoryOut] | None = None
    current_assessment: AssessmentOut | None = None
    address: dict[str, Any] | None = None  # decrypted snapshot for the merchant; null once purged


class ReviewListOut(BaseModel):
    items: list[ReviewOut]
    next_cursor: str | None


class ReviewActionOut(BaseModel):
    review: ReviewOut
    action_id: uuid.UUID
    replayed: bool
    notification_status: str
    new_assessment_id: uuid.UUID | None


class OrderAddressOut(BaseModel):
    order_ref: str
    assessment: AssessmentOut | None
    review: ReviewOut | None
    stale: bool  # True when the latest assessment was made with an older rule set or postal dataset


class StatusOut(BaseModel):
    rule_version: str
    reference_available: bool
    production_reference_available: bool
    reference_dataset_version: str | None
    reference_is_test_data: bool
    reference_note: str | None
    providers: list[dict[str, Any]]
    external_evidence_enabled: bool
    advisory_only: Literal[True] = True


class AnalyticsOverviewOut(BaseModel):
    """All figures come from persisted rows. A rate with no denominator is null. No delivery, RTO or revenue figures exist."""

    filters: dict[str, Any]
    data_available: bool
    assessments: dict[str, Any]
    orders: dict[str, Any]
    common_reasons: list[dict[str, Any]]
    reviews: dict[str, Any]
    suggestions: dict[str, Any]
    usage: dict[str, Any]
    reference_data: dict[str, Any]
    note: str


class AnalyticsDailyOut(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    from_: datetime = Field(alias="from")
    to: datetime
    store_id: uuid.UUID | None
    days: list[dict[str, Any]]

