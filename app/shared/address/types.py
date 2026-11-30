"""Typed address-domain interfaces shared by Address Fill (basic assistance) and Address Intelligence (paid).

Pure data: no I/O, no entitlement or commercial logic. Product modules decide what they may compute and return.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Literal

AddressType = Literal["apartment", "commercial", "rural", "urban", "unknown"]


class EvidenceStatus(StrEnum):
    """How a check's evidence should be read. Only VALID and INVALID are confirmations."""

    VALID = "VALID"
    INVALID = "INVALID"
    MISSING_INFORMATION = "MISSING_INFORMATION"
    AMBIGUOUS = "AMBIGUOUS"
    REFERENCE_UNAVAILABLE = "REFERENCE_UNAVAILABLE"
    UNSUPPORTED_COUNTRY = "UNSUPPORTED_COUNTRY"
    PROVIDER_FAILURE = "PROVIDER_FAILURE"
    NOT_APPLICABLE = "NOT_APPLICABLE"


class Severity(StrEnum):
    INFO = "INFO"
    WARNING = "WARNING"
    CRITICAL = "CRITICAL"


@dataclass(frozen=True, slots=True)
class StructuredAddress:
    """Customer-entered address, unmodified. Every product keeps this as the source of truth."""

    line1: str | None = None
    line2: str | None = None
    landmark: str | None = None
    city: str | None = None
    state: str | None = None
    pincode: str | None = None
    country: str | None = "IN"
    first_name: str | None = None
    last_name: str | None = None
    company: str | None = None


@dataclass(frozen=True, slots=True)
class NormalizedAddress:
    """Deterministic clean-up of a StructuredAddress plus parsed components. Never written back silently."""

    line1: str | None
    line2: str | None
    landmark: str | None
    city: str | None
    state_code: str | None
    state_name: str | None
    pincode: str | None
    country: str | None
    changed_fields: tuple[str, ...]
    components: AddressComponents


@dataclass(frozen=True, slots=True)
class AddressComponents:
    house_identifier: str | None = None  # flat / house / plot / door number
    building: str | None = None
    street: str | None = None
    locality: str | None = None
    village: str | None = None
    landmark_phrase: str | None = None
    commercial_unit: str | None = None
    address_type: AddressType = "unknown"
    placeholder_fields: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class PostOfficeRecord:
    pincode: str
    post_office: str
    district: str
    state_code: str | None
    state_name: str
    locality: str | None = None
    office_type: str | None = None


@dataclass(frozen=True, slots=True)
class ReferenceEvidence:
    """What the local PIN directory knows about one PIN. ``available`` False means: no claim either way."""

    available: bool
    pincode: str
    found: bool
    records: tuple[PostOfficeRecord, ...] = ()
    dataset_version: str | None = None
    dataset_kind: Literal["official", "synthetic_fixture"] | None = None
    source: str | None = None

    @property
    def states(self) -> set[str]:
        return {r.state_code for r in self.records if r.state_code}

    @property
    def districts(self) -> set[str]:
        return {r.district for r in self.records}

    @property
    def places(self) -> set[str]:
        names = {r.post_office for r in self.records} | {r.locality for r in self.records if r.locality}
        return names


@dataclass(frozen=True, slots=True)
class ValidationContext:
    source: Literal["checkout", "order", "api", "review"] = "api"
    order_ref: str | None = None
    checkout_ref: str | None = None


@dataclass(frozen=True, slots=True)
class CheckResult:
    """One explainable validation result. ``message`` is safe to show; it never contains the customer's text."""

    code: str
    dimension: str
    status: EvidenceStatus
    severity: Severity
    message: str
    field: str | None = None


@dataclass(frozen=True, slots=True)
class SuggestedCorrection:
    field: str
    current: str | None
    suggested: str
    reason: str
    evidence_source: str
    confidence: Literal["HIGH", "MEDIUM", "LOW"]
    requires_customer_confirmation: bool = True  # always: corrections are never applied silently


@dataclass(frozen=True, slots=True)
class ProviderCapability:
    name: str
    capabilities: frozenset[str]  # e.g. {"pin_lookup", "verify", "geocode"}
    sends_address_text: bool
    external_ai: bool
    approved_for_production: bool


@dataclass
class QualityAssessment:
    quality_score: int | None
    quality_status: Literal["HIGH_QUALITY", "NEEDS_ATTENTION", "INCOMPLETE", "UNABLE_TO_ASSESS"]
    evidence_confidence: Literal["HIGH", "MEDIUM", "LOW"]
    completeness: float
    consistency: Literal["CONSISTENT", "INCONSISTENT", "UNVERIFIED"]
    address_type: AddressType
    rule_version: str
    reference_dataset_version: str | None
    recommended_action: Literal["NONE", "REVIEW", "REQUEST_IMPROVEMENT", "MANUAL_CHECK"]
    checks: list[CheckResult] = field(default_factory=list)
    suggestions: list[SuggestedCorrection] = field(default_factory=list)
    dimensions: dict[str, dict[str, object]] = field(default_factory=dict)
    deliverability_guaranteed: Literal[False] = False
