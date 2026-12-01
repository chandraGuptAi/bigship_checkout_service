"""Address assessments: reference lookup -> deterministic engine -> optional provider evidence -> idempotent persistence.

* The customer's address is never modified. Suggestions always need customer confirmation.
* An encrypted snapshot (address + suggestions) is kept only for order and review assessments, which the review
  workflow may need to reassess, and only until ``snapshot_expires_at``. Checkout and API assessments keep scores,
  PII-free reasons and PII-free suggestion metadata only.
* Outside local/test a synthetic postal fixture is never treated as reference data: the assessment then reports the
  reference as unavailable (Q8), it never marks a PIN invalid because the reference is missing.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.database import system_context
from app.core.encryption import EnvelopeCipher
from app.core.exceptions import Conflict, InvalidStateTransition, NotFound
from app.core.security import hash_secret
from app.modules.address_intelligence.directory import PinDirectory
from app.modules.address_intelligence.engine import assess, normalize
from app.modules.address_intelligence.models import SNAPSHOT_SOURCES, AddressAssessment, AddressAssessmentReason
from app.modules.address_intelligence.providers import NOT_CONFIGURED, ProviderEvidence, ProviderRegistry
from app.modules.address_intelligence.rules import get_rules
from app.shared.address.normalize import PIN_RE
from app.shared.address.types import CheckResult, NormalizedAddress, QualityAssessment, ReferenceEvidence, StructuredAddress, SuggestedCorrection
from app.shared.ids import uuid7

_FINGERPRINT_FIELDS = ("line1", "line2", "landmark", "city", "state", "pincode", "country")


def snapshot_context(assessment_id: uuid.UUID) -> str:
    return f"address_assessments.address_snapshot_enc|{assessment_id}"


@dataclass
class Evaluation:
    result: QualityAssessment
    normalized: NormalizedAddress
    reference: ReferenceEvidence | None
    provider: ProviderEvidence


def suggestion_metadata(items: list[SuggestedCorrection]) -> list[dict[str, Any]]:
    """PII-free view of suggestions (which field, why, from what evidence), safe to keep for analytics."""
    return [{"field": s.field, "reason": s.reason[:120], "evidence_source": s.evidence_source, "confidence": s.confidence} for s in items]


class AssessmentService:
    def __init__(self, session: AsyncSession, *, settings: Settings, cipher: EnvelopeCipher, pepper: bytes, providers: ProviderRegistry) -> None:
        self._s = session
        self._settings = settings
        self._cipher = cipher
        self._pepper = pepper
        self._providers = providers

    def fingerprint(self, merchant_id: uuid.UUID, addr: StructuredAddress) -> str:
        canonical = json.dumps([(getattr(addr, f) or "").strip().casefold() for f in _FINGERPRINT_FIELDS])
        return hash_secret(canonical, pepper=self._pepper, purpose=f"ai-address|{merchant_id}")

    def checkout_ref(self, store_id: uuid.UUID, checkout_session: str) -> str:
        return hash_secret(f"{store_id}|{checkout_session}", pepper=self._pepper, purpose="ai-checkout")[:64]

    async def reference(self, n: NormalizedAddress) -> ReferenceEvidence | None:
        if not (n.pincode and PIN_RE.match(n.pincode)):
            return None
        ref = await PinDirectory(self._s).lookup(n.pincode)
        if ref.available and ref.dataset_kind != "official" and self._settings.is_production_like:
            # Q8: test fixtures are never authoritative outside local/test. Report "reference unavailable" instead.
            return ReferenceEvidence(available=False, pincode=n.pincode, found=False)
        return ref

    async def evaluate(self, addr: StructuredAddress, *, idempotency_key: str, use_providers: bool = True) -> Evaluation:
        n = normalize(addr)
        ref = await self.reference(n)
        result = assess(addr, ref, get_rules(self._settings.address_scoring_rule_version))
        provider = NOT_CONFIGURED
        if use_providers and result.quality_status != "UNABLE_TO_ASSESS":
            provider = await self._providers.evidence(n, idempotency_key=idempotency_key)
        if ref is not None and not ref.available:
            result = replace(result, reference_dataset_version=None)
        return Evaluation(result, n, ref, provider)

    async def _find_by_key(self, store_id: uuid.UUID, idempotency_key: str) -> AddressAssessment | None:
        return await self._s.scalar(
            select(AddressAssessment).where(AddressAssessment.store_id == store_id, AddressAssessment.idempotency_key == idempotency_key)
        )

    async def persist(
        self, *, merchant_id: uuid.UUID, store_id: uuid.UUID, addr: StructuredAddress, source: str, order_ref: str | None = None,
        checkout_session: str | None = None, idempotency_key: str | None = None, supersedes_id: uuid.UUID | None = None,
        evaluation: Evaluation | None = None,
    ) -> tuple[AddressAssessment, Evaluation | None, bool]:
        """Returns ``(assessment, evaluation, created)``.

        Same key + same address replays the stored assessment (``evaluation`` is then ``None``); the same key with
        another address is ``409 idempotency_key_reused``. A concurrent request with the same key loses cleanly.
        """
        fp = self.fingerprint(merchant_id, addr)
        if idempotency_key:
            existing = await self._find_by_key(store_id, idempotency_key)
            if existing is not None:
                if existing.input_fingerprint != fp:
                    raise Conflict(code="idempotency_key_reused", message="This idempotency key was already used for a different address.")
                return existing, None, False
        ev = evaluation or await self.evaluate(addr, idempotency_key=idempotency_key or uuid.uuid4().hex)
        r = ev.result
        aid = uuid7()
        now = datetime.now(UTC)
        keep_snapshot = source in SNAPSHOT_SOURCES
        snapshot = {"address": asdict(addr), "suggestions": [asdict(s) for s in r.suggestions]} if keep_snapshot else None
        row = AddressAssessment(
            id=aid, merchant_id=merchant_id, store_id=store_id, source=source, order_ref=order_ref,
            checkout_ref=self.checkout_ref(store_id, checkout_session) if checkout_session else None,
            idempotency_key=idempotency_key, input_fingerprint=fp,
            address_snapshot_enc=self._cipher.encrypt(json.dumps(snapshot), context=snapshot_context(aid)) if snapshot else None,
            snapshot_expires_at=now + timedelta(days=self._settings.address_assessment_snapshot_days) if snapshot else None,
            quality_score=r.quality_score, quality_status=r.quality_status, evidence_confidence=r.evidence_confidence, consistency=r.consistency,
            completeness=r.completeness, address_type=r.address_type, recommended_action=r.recommended_action, rule_version=r.rule_version,
            reference_dataset_version=r.reference_dataset_version,
            reference_dataset_kind=ev.reference.dataset_kind if ev.reference and ev.reference.available else None,
            provider_status=ev.provider.status, provider_evidence=ev.provider.provenance(), dimensions=r.dimensions,
            suggestion_count=len(r.suggestions), suggestion_fields=suggestion_metadata(r.suggestions), supersedes_id=supersedes_id, created_at=now,
        )
        try:
            async with self._s.begin_nested():
                self._s.add(row)
                await self._s.flush()
                for c in r.checks:
                    self._s.add(AddressAssessmentReason(merchant_id=merchant_id, assessment_id=aid, code=c.code, dimension=c.dimension,
                                                        status=c.status.value, severity=c.severity.value, field=c.field, message=c.message[:200]))
                await self._s.flush()
        except IntegrityError:
            if not idempotency_key:
                raise
            winner = await self._find_by_key(store_id, idempotency_key)
            if winner is None:
                raise
            if winner.input_fingerprint != fp:
                raise Conflict(code="idempotency_key_reused", message="This idempotency key was already used for a different address.") from None
            return winner, None, False
        return row, ev, True

    async def get(self, assessment_id: uuid.UUID, *, merchant_id: uuid.UUID, store_id: uuid.UUID | None = None) -> AddressAssessment:
        stmt = select(AddressAssessment).where(AddressAssessment.id == assessment_id, AddressAssessment.merchant_id == merchant_id)
        if store_id is not None:
            stmt = stmt.where(AddressAssessment.store_id == store_id)
        row = await self._s.scalar(stmt)
        if row is None:
            raise NotFound()
        return row

    async def reasons(self, assessment_id: uuid.UUID) -> list[AddressAssessmentReason]:
        return list((await self._s.scalars(
            select(AddressAssessmentReason).where(AddressAssessmentReason.assessment_id == assessment_id).order_by(AddressAssessmentReason.id)
        )).all())

    def snapshot(self, row: AddressAssessment) -> dict[str, Any] | None:
        if not row.address_snapshot_enc:
            return None
        if row.snapshot_expires_at is not None and row.snapshot_expires_at <= datetime.now(UTC):
            return None  # due for purge: treat as gone even before the maintenance job runs
        return json.loads(self._cipher.decrypt(row.address_snapshot_enc, context=snapshot_context(row.id)))

    async def record_suggestion_outcome(self, row: AddressAssessment, outcome: str) -> AddressAssessment:
        """The connector reports what the customer chose. Recorded once; a different later answer is a conflict."""
        if row.suggestion_count == 0:
            raise InvalidStateTransition(code="no_suggestions", message="This assessment has no suggestions.")
        if row.suggestion_outcome is not None:
            if row.suggestion_outcome != outcome:
                raise Conflict(code="outcome_already_recorded", message="A different outcome was already recorded for this assessment.")
            return row
        row.suggestion_outcome, row.suggestion_outcome_at = outcome, datetime.now(UTC)
        await self._s.flush()
        return row


async def purge_expired_snapshots(session: AsyncSession, *, now: datetime | None = None, merchant_id: uuid.UUID | None = None) -> int:
    """Retention: drop encrypted snapshots past ``snapshot_expires_at``. Scores, reasons and history stay. Idempotent."""
    now = now or datetime.now(UTC)
    stmt = (update(AddressAssessment)
            .where(AddressAssessment.address_snapshot_enc.is_not(None), AddressAssessment.snapshot_expires_at <= now)
            .values(address_snapshot_enc=None, snapshot_purged_at=now)
            .execution_options(synchronize_session=False))
    if merchant_id is not None:
        stmt = stmt.where(AddressAssessment.merchant_id == merchant_id)
    async with system_context(session, reason="address intelligence: snapshot retention purge"):
        result = await session.execute(stmt)
    return int(result.rowcount or 0)  # type: ignore[attr-defined]


def checks_out(checks: list[CheckResult] | list[AddressAssessmentReason]) -> list[dict[str, Any]]:
    out = []
    for c in checks:
        status = c.status.value if hasattr(c.status, "value") else c.status
        severity = c.severity.value if hasattr(c.severity, "value") else c.severity
        out.append({"code": c.code, "dimension": c.dimension, "status": status, "severity": severity, "field": c.field, "message": c.message})
    return out


def suggestions_out(items: list[SuggestedCorrection] | list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [asdict(s) if isinstance(s, SuggestedCorrection) else s for s in items]
