"""Merchant address review workflow (Phase 4F). Advisory only: nothing here changes a WooCommerce order or a saved
customer address.

States::

    PENDING_REVIEW -> CONFIRMED | IMPROVEMENT_REQUESTED | CORRECTED -> RESOLVED
    any open state -> CANCELLED;  any open state -> RESOLVED by authorised override

* ``request_improvement`` is recorded with ``notification_status = not_sent``. No SMS, email or WhatsApp integration
  exists, so nothing is claimed to have been delivered.
* ``record_correction`` takes an address the **customer confirmed** (``customer_confirmed=true`` is mandatory),
  reassesses it (new assessment linked to the old one) and moves the review to CORRECTED. The order itself is not
  edited by BigShip; the merchant applies the change in WooCommerce.
* ``reassess`` re-runs the stored address against the current dataset and rules (state unchanged).
* ``override`` closes a review as RESOLVED with a mandatory reason. Only a merchant user with role owner or admin may
  override; a store connector credential may not.
* Concurrency: the review row is locked (``SELECT … FOR UPDATE``) and carries a ``version``. A caller may send the
  version it saw (``expected_version`` / ``If-Match``); a stale one gets ``412``.
* Idempotency: an action may carry an ``idempotency_key``. Replaying the same key with the same parameters returns
  the stored result without a second transition; the same key with other parameters is ``409``.
* History rows are append-only (DB trigger) and include the actor, the transition and an encrypted note. Every
  transition also writes a PII-free audit record.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.encryption import EnvelopeCipher
from app.core.exceptions import Conflict, Forbidden, InvalidStateTransition, NotFound, PreconditionFailed, ValidationFailed
from app.modules.address_intelligence.models import TERMINAL_REVIEW_STATES, AddressAssessment, AddressReview, AddressReviewAction
from app.modules.address_intelligence.service import AssessmentService
from app.modules.audit.interfaces import AuditEntry
from app.modules.audit.service import AuditService
from app.shared.address.types import StructuredAddress

TERMINAL = frozenset(TERMINAL_REVIEW_STATES)
TRANSITIONS: dict[str, dict[str, str]] = {
    "PENDING_REVIEW": {"confirm": "CONFIRMED", "request_improvement": "IMPROVEMENT_REQUESTED", "record_correction": "CORRECTED",
                       "reassess": "PENDING_REVIEW", "cancel": "CANCELLED", "override": "RESOLVED"},
    "CONFIRMED": {"resolve": "RESOLVED", "request_improvement": "IMPROVEMENT_REQUESTED", "record_correction": "CORRECTED",
                  "reassess": "CONFIRMED", "cancel": "CANCELLED", "override": "RESOLVED"},
    "IMPROVEMENT_REQUESTED": {"confirm": "CONFIRMED", "record_correction": "CORRECTED", "reassess": "IMPROVEMENT_REQUESTED",
                              "cancel": "CANCELLED", "override": "RESOLVED"},
    "CORRECTED": {"confirm": "CONFIRMED", "resolve": "RESOLVED", "request_improvement": "IMPROVEMENT_REQUESTED", "reassess": "CORRECTED",
                  "cancel": "CANCELLED", "override": "RESOLVED"},
}
ACTIONS = frozenset(a for t in TRANSITIONS.values() for a in t)
OVERRIDE_ROLES = frozenset({"owner", "admin"})
NOTE_MAX = 500


def note_context(action_id: uuid.UUID) -> str:
    return f"address_review_actions.note_enc|{action_id}"


@dataclass(frozen=True, slots=True)
class ReviewActor:
    type: Literal["merchant_user", "store", "system"]
    ref: str  # merchant user reference, "store:<id>" or a job name; never customer data
    roles: frozenset[str] = field(default_factory=frozenset)


@dataclass(frozen=True, slots=True)
class ActionResult:
    review: AddressReview
    action: AddressReviewAction
    replayed: bool
    new_assessment: AddressAssessment | None = None


def _fingerprint(action: str, note: str | None, reason: str | None, corrected: StructuredAddress | None) -> str:
    payload = json.dumps([action, note or "", reason or "", asdict(corrected) if corrected else None], sort_keys=True)
    return hashlib.sha256(payload.encode()).hexdigest()


class ReviewService:
    def __init__(self, session: AsyncSession, *, cipher: EnvelopeCipher, pepper: bytes, assessments: AssessmentService) -> None:
        self._s = session
        self._cipher = cipher
        self._pepper = pepper
        self._assessments = assessments

    # ------------------------------------------------------------------------------------------------ queries
    async def get(self, review_id: uuid.UUID, *, merchant_id: uuid.UUID, store_id: uuid.UUID | None = None, for_update: bool = False) -> AddressReview:
        stmt = select(AddressReview).where(AddressReview.id == review_id, AddressReview.merchant_id == merchant_id)
        if store_id is not None:
            stmt = stmt.where(AddressReview.store_id == store_id)
        if for_update:
            stmt = stmt.with_for_update()
        review = await self._s.scalar(stmt)
        if review is None:
            raise NotFound()
        return review

    async def for_assessment(self, assessment_id: uuid.UUID) -> AddressReview | None:
        return await self._s.scalar(select(AddressReview).where(
            (AddressReview.origin_assessment_id == assessment_id) | (AddressReview.current_assessment_id == assessment_id)))

    async def history(self, review_id: uuid.UUID) -> list[dict[str, Any]]:
        rows = (await self._s.scalars(select(AddressReviewAction).where(AddressReviewAction.review_id == review_id)
                                      .order_by(AddressReviewAction.created_at, AddressReviewAction.id))).all()
        return [{"id": str(r.id), "action": r.action, "from_state": r.from_state, "to_state": r.to_state, "actor_type": r.actor_type,
                 "actor_ref": r.actor_ref, "note": self._cipher.decrypt(r.note_enc, context=note_context(r.id)) if r.note_enc else None,
                 "new_assessment_id": str(r.new_assessment_id) if r.new_assessment_id else None, "notification_status": r.notification_status,
                 "correction_source": r.correction_source, "created_at": r.created_at.isoformat()} for r in rows]

    # ------------------------------------------------------------------------------------------------ open
    async def open_for(self, assessment: AddressAssessment, *, actor: ReviewActor) -> tuple[AddressReview, bool]:
        """Open (or return) the review for an assessment. One review per assessment and one open review per order."""
        existing = await self._existing_open(assessment)
        if existing is not None:
            return existing, False
        now = datetime.now(UTC)
        review = AddressReview(merchant_id=assessment.merchant_id, store_id=assessment.store_id, origin_assessment_id=assessment.id,
                               current_assessment_id=assessment.id, order_ref=assessment.order_ref, state="PENDING_REVIEW", version=1,
                               opened_at=now, updated_at=now)
        try:
            async with self._s.begin_nested():
                self._s.add(review)
                await self._s.flush()
                self._s.add(AddressReviewAction(merchant_id=review.merchant_id, review_id=review.id, action="open", from_state=None,
                                                to_state="PENDING_REVIEW", actor_type=actor.type, actor_ref=actor.ref[:128], created_at=now))
                await self._s.flush()
        except IntegrityError:
            winner = await self._existing_open(assessment)
            if winner is None:
                raise
            return winner, False
        await self._audit(review, actor, "address_review.opened", frm=None, to="PENDING_REVIEW")
        return review, True

    async def _existing_open(self, assessment: AddressAssessment) -> AddressReview | None:
        found = await self._s.scalar(select(AddressReview).where(AddressReview.origin_assessment_id == assessment.id))
        if found is None and assessment.order_ref:
            found = await self._s.scalar(select(AddressReview).where(
                AddressReview.store_id == assessment.store_id, AddressReview.order_ref == assessment.order_ref,
                AddressReview.state.not_in(TERMINAL)))
        return found

    # ------------------------------------------------------------------------------------------------ act
    async def act(
        self, review_id: uuid.UUID, *, merchant_id: uuid.UUID, action: str, actor: ReviewActor, store_id: uuid.UUID | None = None,
        expected_version: int | None = None, idempotency_key: str | None = None, note: str | None = None, reason: str | None = None,
        corrected_address: StructuredAddress | None = None, customer_confirmed: bool = False,
    ) -> ActionResult:
        if action not in ACTIONS:
            raise ValidationFailed(details=[{"field": "action", "issue": "unknown_action"}])
        review = await self.get(review_id, merchant_id=merchant_id, store_id=store_id, for_update=True)  # serialises concurrent actions
        fp = _fingerprint(action, note, reason, corrected_address)
        if idempotency_key:
            prior = await self._s.scalar(select(AddressReviewAction).where(AddressReviewAction.review_id == review.id,
                                                                          AddressReviewAction.idempotency_key == idempotency_key))
            if prior is not None:
                if prior.request_fingerprint != fp:
                    raise Conflict(code="idempotency_key_reused", message="This idempotency key was already used for a different action.")
                new = await self._assessments.get(prior.new_assessment_id, merchant_id=merchant_id) if prior.new_assessment_id else None
                return ActionResult(review, prior, replayed=True, new_assessment=new)
        if expected_version is not None and expected_version != review.version:
            raise PreconditionFailed(details=[{"field": "version", "issue": f"current_is_{review.version}"}])
        if review.state in TERMINAL:
            raise InvalidStateTransition(message="This review is closed.")
        target = TRANSITIONS[review.state].get(action)
        if target is None:
            raise InvalidStateTransition(details=[{"field": "action", "issue": f"not_allowed_from_{review.state.lower()}"}])
        if action == "override":
            if actor.type != "merchant_user" or not (actor.roles & OVERRIDE_ROLES):
                raise Forbidden(code="role_required", message="Only an account owner or admin can override a review.")
            if not reason or len(reason.strip()) < 10:
                raise ValidationFailed(details=[{"field": "reason", "issue": "required_min_10_chars"}])
        if action == "record_correction":
            if corrected_address is None:
                raise ValidationFailed(details=[{"field": "corrected_address", "issue": "required"}])
            if not customer_confirmed:
                raise ValidationFailed(details=[{"field": "customer_confirmed", "issue": "customer_confirmation_required"}])

        new_assessment = None
        if action in ("record_correction", "reassess"):
            current = await self._assessments.get(review.current_assessment_id, merchant_id=review.merchant_id)
            address = corrected_address
            if address is None:
                snap = self._assessments.snapshot(current)
                if snap is None:
                    raise InvalidStateTransition(code="snapshot_purged", message="The stored address is no longer retained; record a correction instead.")
                address = StructuredAddress(**snap["address"])
            new_assessment, _, _ = await self._assessments.persist(
                merchant_id=review.merchant_id, store_id=review.store_id, addr=address, source="review", order_ref=review.order_ref,
                supersedes_id=current.id,
            )
            review.current_assessment_id = new_assessment.id

        now = datetime.now(UTC)
        frm = review.state
        review.state, review.updated_at, review.version = target, now, review.version + 1
        if target in TERMINAL:
            review.closed_at = now
        if action == "override":
            review.overridden = True
        action_id = uuid.uuid4()
        text = ((reason if action == "override" else note) or "").strip() or None
        row = AddressReviewAction(
            id=action_id, merchant_id=review.merchant_id, review_id=review.id, action=action, from_state=frm, to_state=target,
            actor_type=actor.type, actor_ref=actor.ref[:128],
            note_enc=self._cipher.encrypt(text[:NOTE_MAX], context=note_context(action_id)) if text else None,
            new_assessment_id=new_assessment.id if new_assessment else None,
            notification_status="not_sent" if action == "request_improvement" else "not_applicable",
            correction_source="customer_confirmed" if action == "record_correction" else None,
            idempotency_key=idempotency_key[:128] if idempotency_key else None, request_fingerprint=fp, created_at=now,
        )
        self._s.add(row)
        await self._s.flush()
        await self._audit(review, actor, f"address_review.{action}", frm=frm, to=target,
                          new_assessment_id=str(new_assessment.id) if new_assessment else None)
        return ActionResult(review, row, replayed=False, new_assessment=new_assessment)

    async def _audit(self, review: AddressReview, actor: ReviewActor, action: str, *, frm: str | None, to: str,
                     **meta: object) -> None:
        await AuditService(self._s, pepper=self._pepper).record(AuditEntry(
            actor_type=actor.type, actor_id=actor.ref[:128], merchant_id=review.merchant_id, store_id=review.store_id, action=action,
            resource_type="address_review", resource_id=str(review.id), outcome="success",
            metadata={"from_state": frm, "to_state": to, **{k: v for k, v in meta.items() if v is not None}},
        ))
