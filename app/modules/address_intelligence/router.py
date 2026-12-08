"""Address Intelligence APIs (Phase 4G).

Store routes (the WordPress connector, server-to-server) need an **operational** ``ADDRESS_INTELLIGENCE`` entitlement
for new assessments and a **licensed** one for reads and review actions. Address Fill is never required, and Address
Fill never requires this product. Merchant routes (VaaS / BigShip credential) read the merchant's own data; review
actions also need the review's store to hold a valid licence. Everything is advisory: nothing here blocks a checkout,
holds an order or edits a WooCommerce order or saved address.

Metering (existing Phase 3 meter, idempotent + atomic quota): ``checkout_assessment`` once per checkout session,
``order_assessment`` once per order, ``api_assessment`` once per ``Idempotency-Key`` (or per call without one).
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, Query, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import Container, ContainerDep, SessionDep
from app.core.exceptions import FeatureDisabled, Forbidden, ValidationFailed
from app.core.principals import StorePrincipal
from app.core.security import hash_secret
from app.modules.address_intelligence.analytics import MAX_RANGE_DAYS, AnalyticsService
from app.modules.address_intelligence.directory import PinDirectory
from app.modules.address_intelligence.engine import normalize
from app.modules.address_intelligence.models import AddressAssessment, AddressReview
from app.modules.address_intelligence.reviews import OVERRIDE_ROLES, TERMINAL, TRANSITIONS, ReviewActor, ReviewService
from app.modules.address_intelligence.schemas import (
    AnalyticsDailyOut,
    AnalyticsOverviewOut,
    AssessIn,
    AssessmentListOut,
    AssessmentOut,
    CheckOut,
    NormalizeOut,
    OrderAddressOut,
    OrderAssessIn,
    ProviderOut,
    ReviewActionIn,
    ReviewActionOut,
    ReviewHistoryOut,
    ReviewListOut,
    ReviewOut,
    StatusOut,
    SuggestionOut,
    SuggestionOutcomeIn,
    SuggestOut,
    VerifyOut,
    to_structured,
)
from app.modules.address_intelligence.service import AssessmentService, Evaluation, checks_out, suggestions_out
from app.modules.authentication.dependencies import Actor, ActorDep, StoreDep
from app.modules.configuration.interfaces import address_intelligence_settings
from app.modules.entitlement.dependencies import ensure_product, require_product
from app.modules.entitlement.usage import UsageMeter
from app.modules.merchant.dependencies import MerchantDep
from app.modules.store.service import StoreService

PRODUCT = "ADDRESS_INTELLIGENCE"
router = APIRouter(prefix="/address-intelligence", tags=["address-intelligence"])
Operational = Depends(require_product(PRODUCT))
Licensed = Depends(require_product(PRODUCT, operational=False))
FromQuery = Annotated[datetime | None, Query(alias="from")]
ToQuery = Annotated[datetime | None, Query(alias="to")]
IdemHeader = Annotated[str | None, Header(alias="Idempotency-Key", pattern=r"^[A-Za-z0-9._:-]{8,100}$")]
_IF_MATCH = re.compile(r'^(?:W/)?"rv-(\d+)"$')


# ------------------------------------------------------------------------------------------------ helpers


def _services(session: AsyncSession, c: Container) -> tuple[AssessmentService, ReviewService]:
    a = AssessmentService(session, settings=c.settings, cipher=c.cipher, pepper=c.pepper, providers=c.provider_registry)
    return a, ReviewService(session, cipher=c.cipher, pepper=c.pepper, assessments=a)


async def _meter(session: AsyncSession, c: Container, principal: StorePrincipal, metric: str, raw_key: str) -> None:
    key = hash_secret(f"{principal.store_id}|{raw_key}", pepper=c.pepper, purpose="usage-ai")[:48]
    await UsageMeter(session).record(principal, product=PRODUCT, metric=metric, idempotency_key=f"{metric}:{key}")


def _provider(p: dict[str, Any] | None) -> ProviderOut:
    p = p or {}
    return ProviderOut(provider=p.get("provider", "none"), status=p.get("status", "not_configured"), error=p.get("error"),
                       gate=p.get("gate"), sources=list(p.get("sources") or []))


def _assessment_out(row: AddressAssessment, reasons: list[Any], *, suggestions: list[dict[str, Any]] | None, replayed: bool = False,
                    review_id: uuid.UUID | None = None, address: dict[str, Any] | None = None) -> AssessmentOut:
    return AssessmentOut(
        assessment_id=row.id, store_id=row.store_id, source=row.source, order_ref=row.order_ref, quality_score=row.quality_score,
        quality_status=row.quality_status, evidence_confidence=row.evidence_confidence, consistency=row.consistency,
        completeness=row.completeness, address_type=row.address_type, recommended_action=row.recommended_action,
        rule_version=row.rule_version, ruleset_version=row.rule_version, reference_dataset_version=row.reference_dataset_version,
        reference_is_test_data=row.reference_dataset_kind == "synthetic_fixture", dimensions=row.dimensions,
        reasons=[CheckOut(**r) for r in checks_out(reasons)],
        suggestions=[SuggestionOut(**s) for s in suggestions] if suggestions is not None else None,
        suggestion_count=row.suggestion_count, suggestion_fields=row.suggestion_fields, suggestion_outcome=row.suggestion_outcome,
        provider=_provider(row.provider_evidence), snapshot_retained=row.address_snapshot_enc is not None,
        snapshot_expires_at=row.snapshot_expires_at, supersedes_id=row.supersedes_id, created_at=row.created_at, replayed=replayed,
        review_id=review_id, address=address,
    )


def _address_of(a: AssessmentService, row: AddressAssessment) -> dict[str, Any] | None:
    snap = a.snapshot(row)
    if not snap or not isinstance(snap.get("address"), dict):
        return None
    return {k: v for k, v in snap["address"].items() if v not in (None, "")}


async def _stored_out(a: AssessmentService, row: AddressAssessment, **kw: Any) -> AssessmentOut:
    snap = a.snapshot(row)
    return _assessment_out(row, await a.reasons(row.id), suggestions=snap["suggestions"] if snap else None, **kw)


def _allowed_actions(review: AddressReview, actor: Actor | None) -> list[str]:
    if review.state in TERMINAL:
        return []
    moves = sorted(TRANSITIONS[review.state])
    can_override = bool(actor and actor.merchant and actor.merchant.roles & OVERRIDE_ROLES)
    return [m for m in moves if m != "override" or can_override]


async def _review_out(r: ReviewService, a: AssessmentService, review: AddressReview, actor: Actor | None, *, detail: bool) -> ReviewOut:
    current = await a.get(review.current_assessment_id, merchant_id=review.merchant_id)
    out = ReviewOut(
        review_id=review.id, store_id=review.store_id, order_ref=review.order_ref, state=review.state, version=review.version,
        overridden=review.overridden, origin_assessment_id=review.origin_assessment_id, current_assessment_id=review.current_assessment_id,
        current_quality_score=current.quality_score, current_quality_status=current.quality_status, opened_at=review.opened_at,
        updated_at=review.updated_at, closed_at=review.closed_at, allowed_actions=_allowed_actions(review, actor),
    )
    if detail:
        out.history = [ReviewHistoryOut(**h) for h in await r.history(review.id)]
        out.current_assessment = await _stored_out(a, current)
        snap = a.snapshot(current)
        out.address = snap["address"] if snap else None
    return out


def _etag(review: AddressReview) -> str:
    return f'W/"rv-{review.version}"'


async def _require_checkout_assistance(session: AsyncSession, principal: StorePrincipal, checkout_session: str | None) -> None:
    if checkout_session and not (await address_intelligence_settings(session, principal.store_id)).checkout_assistance:
        raise FeatureDisabled()


async def _evaluate(a: AssessmentService, body: AssessIn) -> Evaluation:
    return await a.evaluate(to_structured(body.address), idempotency_key=uuid.uuid4().hex)


def _verify_out(ev: Evaluation) -> VerifyOut:
    r = ev.result
    ref = ev.reference
    return VerifyOut(
        quality_status=r.quality_status, evidence_confidence=r.evidence_confidence, consistency=r.consistency,
        recommended_action=r.recommended_action, reasons=[CheckOut(**c) for c in checks_out(r.checks)],
        reference_available=bool(ref and ref.available), reference_dataset_version=r.reference_dataset_version,
        reference_is_test_data=bool(ref and ref.available and ref.dataset_kind == "synthetic_fixture"), rule_version=r.rule_version,
        provider=_provider(ev.provider.provenance()),
    )


def _usage_key(metric_source: str, checkout_session: str | None, idem: str | None) -> tuple[str, str]:
    if checkout_session:
        return "checkout_assessment", f"checkout|{checkout_session}"
    return "api_assessment", f"api|{metric_source}|{idem or uuid.uuid4().hex}"


# ------------------------------------------------------------------------------------------- store: checkout/API


@router.post("/verify", response_model=VerifyOut, dependencies=[Operational], summary="Validation status and reasons (no score)")
async def verify(body: AssessIn, principal: StoreDep, session: SessionDep, c: ContainerDep, idem: IdemHeader = None) -> VerifyOut:
    await _require_checkout_assistance(session, principal, body.checkout_session)
    await _meter(session, c, principal, *_usage_key("verify", body.checkout_session, idem))
    a, _ = _services(session, c)
    return _verify_out(await _evaluate(a, body))


@router.post("/normalize", response_model=NormalizeOut, dependencies=[Operational], summary="Parsed and normalised components")
async def normalize_address(body: AssessIn, principal: StoreDep, session: SessionDep, c: ContainerDep, idem: IdemHeader = None) -> NormalizeOut:
    await _require_checkout_assistance(session, principal, body.checkout_session)
    await _meter(session, c, principal, *_usage_key("normalize", body.checkout_session, idem))
    n = normalize(to_structured(body.address))
    comp = n.components
    return NormalizeOut(
        normalized={"line1": n.line1, "line2": n.line2, "landmark": n.landmark, "city": n.city, "state": n.state_code,
                    "state_name": n.state_name, "pincode": n.pincode, "country": n.country},
        components={"house_identifier": comp.house_identifier, "building": comp.building, "street": comp.street, "locality": comp.locality,
                    "village": comp.village, "landmark_phrase": comp.landmark_phrase, "commercial_unit": comp.commercial_unit,
                    "placeholder_fields": list(comp.placeholder_fields)},
        changed_fields=list(n.changed_fields), address_type=comp.address_type,
    )


@router.post("/suggest", response_model=SuggestOut, dependencies=[Operational],
             summary="Candidate corrections with evidence and source; [] when there is no evidence")
async def suggest(body: AssessIn, principal: StoreDep, session: SessionDep, c: ContainerDep, idem: IdemHeader = None) -> SuggestOut:
    await _require_checkout_assistance(session, principal, body.checkout_session)
    await _meter(session, c, principal, *_usage_key("suggest", body.checkout_session, idem))
    a, _ = _services(session, c)
    ev = await _evaluate(a, body)
    return SuggestOut(suggestions=[SuggestionOut(**s) for s in suggestions_out(ev.result.suggestions)], rule_version=ev.result.rule_version,
                      reference_dataset_version=ev.result.reference_dataset_version)


@router.post("/score", response_model=AssessmentOut, status_code=201, dependencies=[Operational],
             summary="Persisted quality assessment (score, status, reasons, suggestions). Advisory only")
async def score(body: AssessIn, principal: StoreDep, session: SessionDep, c: ContainerDep, response: Response,
                idem: IdemHeader = None) -> AssessmentOut:
    await _require_checkout_assistance(session, principal, body.checkout_session)
    await _meter(session, c, principal, *_usage_key("score", body.checkout_session, idem))
    a, _ = _services(session, c)
    addr = to_structured(body.address)
    key = idem
    if key is None and body.checkout_session:
        # The same address re-sent in the same checkout (debounce, page reload) replays the stored assessment.
        key = f"co:{a.checkout_ref(principal.store_id, body.checkout_session)[:40]}:{a.fingerprint(principal.merchant_id, addr)[:40]}"
    row, ev, created = await a.persist(merchant_id=principal.merchant_id, store_id=principal.store_id, addr=addr,
                                       source="checkout" if body.checkout_session else "api", checkout_session=body.checkout_session,
                                       idempotency_key=key)
    if not created:
        response.status_code = 200
        return _assessment_out(row, await a.reasons(row.id), suggestions=None, replayed=True)
    assert ev is not None
    return _assessment_out(row, ev.result.checks, suggestions=suggestions_out(ev.result.suggestions))


@router.post("/assessments/{assessment_id}/suggestion-outcome", response_model=AssessmentOut, dependencies=[Operational],
             summary="Record what the customer chose for the suggestions (accepted / partially_accepted / dismissed)")
async def suggestion_outcome(assessment_id: uuid.UUID, body: SuggestionOutcomeIn, principal: StoreDep, session: SessionDep,
                             c: ContainerDep) -> AssessmentOut:
    a, _ = _services(session, c)
    row = await a.record_suggestion_outcome(await a.get(assessment_id, merchant_id=principal.merchant_id, store_id=principal.store_id),
                                            body.outcome)
    return _assessment_out(row, await a.reasons(row.id), suggestions=None)


# ------------------------------------------------------------------------------------------------- store: orders


@router.post("/orders/assess", response_model=AssessmentOut, status_code=201, dependencies=[Operational],
             summary="Assess a new order's shipping address; opens a merchant review when it is not HIGH_QUALITY")
async def assess_order(body: OrderAssessIn, principal: StoreDep, session: SessionDep, c: ContainerDep, response: Response) -> AssessmentOut:
    cfg = await address_intelligence_settings(session, principal.store_id)
    if not cfg.order_review:
        raise FeatureDisabled()
    await _meter(session, c, principal, "order_assessment", f"order|{body.order_ref}")
    a, r = _services(session, c)
    addr = to_structured(body.address)
    key = f"order:{body.order_ref}:{a.fingerprint(principal.merchant_id, addr)[:40]}"
    row, ev, created = await a.persist(merchant_id=principal.merchant_id, store_id=principal.store_id, addr=addr, source="order",
                                       order_ref=body.order_ref, checkout_session=body.checkout_session, idempotency_key=key)
    review_id = None
    if row.quality_status != "HIGH_QUALITY" and cfg.flag_low_quality_addresses:
        review, _ = await r.open_for(row, actor=ReviewActor(type="store", ref=f"store:{principal.store_id}"))
        review_id = review.id
    else:
        existing = await r.for_assessment(row.id)
        review_id = existing.id if existing else None
    if not created:
        response.status_code = 200
        return await _stored_out(a, row, replayed=True, review_id=review_id)
    assert ev is not None
    return _assessment_out(row, ev.result.checks, suggestions=suggestions_out(ev.result.suggestions), review_id=review_id)


@router.get("/orders/{order_ref}", response_model=OrderAddressOut, dependencies=[Licensed],
            summary="Latest assessment and review for one order of this store (WooCommerce order screen)")
async def order_address(order_ref: str, principal: StoreDep, session: SessionDep, c: ContainerDep) -> OrderAddressOut:
    if not re.fullmatch(r"[A-Za-z0-9._:-]{1,64}", order_ref):
        raise ValidationFailed(details=[{"field": "order_ref", "issue": "invalid_format"}])
    a, r = _services(session, c)
    review = await session.scalar(select(AddressReview).where(AddressReview.store_id == principal.store_id, AddressReview.order_ref == order_ref)
                                  .order_by(AddressReview.opened_at.desc()).limit(1))
    latest = await session.scalar(select(AddressAssessment).where(AddressAssessment.store_id == principal.store_id,
                                                                  AddressAssessment.order_ref == order_ref)
                                  .order_by(AddressAssessment.created_at.desc(), AddressAssessment.id.desc()).limit(1))
    if latest is None:
        return OrderAddressOut(order_ref=order_ref, assessment=None, review=None, stale=False)
    active = await PinDirectory(session).active_dataset()
    stale = latest.rule_version != c.settings.address_scoring_rule_version or (
        active is not None and latest.reference_dataset_version is not None and latest.reference_dataset_version != active.version)
    actor = Actor(store=principal)
    return OrderAddressOut(order_ref=order_ref, assessment=await _stored_out(a, latest, review_id=review.id if review else None),
                           review=await _review_out(r, a, review, actor, detail=True) if review else None, stale=stale)


# ----------------------------------------------------------------------------------- merchant or store: reads


async def _actor_entitled(session: AsyncSession, c: Container, actor: Actor, store_id: uuid.UUID) -> None:
    """Store credentials: licensed product on their own store. Merchant credentials read their own data freely."""
    actor.check_store(store_id)
    if actor.store:
        await ensure_product(session, c, store_id=store_id, merchant_id=actor.merchant_id, product=PRODUCT, operational=False)
    else:
        await StoreService(session, c.redis).get(store_id, merchant_id=actor.merchant_id)  # another merchant's store: 404


@router.get("/status", response_model=StatusOut, summary="Readiness: rule version, postal reference, providers (advisory only)")
async def status(actor: ActorDep, session: SessionDep, c: ContainerDep) -> StatusOut:
    if actor.store:
        await _actor_entitled(session, c, actor, actor.store.store_id)
    health = await PinDirectory(session).health()
    active = health["active"]
    return StatusOut(
        rule_version=c.settings.address_scoring_rule_version, reference_available=health["reference_available"],
        production_reference_available=health["production_reference_available"],
        reference_dataset_version=active["version"] if active else None,
        reference_is_test_data=bool(active and active["kind"] == "synthetic_fixture"), reference_note=health["note"],
        providers=c.provider_registry.describe(), external_evidence_enabled=c.settings.address_intelligence_external_evidence,
    )


@router.get("/assessments/{assessment_id}", response_model=AssessmentOut, summary="One assessment (merchant, or the store that made it)")
async def get_assessment(assessment_id: uuid.UUID, actor: ActorDep, session: SessionDep, c: ContainerDep) -> AssessmentOut:
    a, r = _services(session, c)
    row = await a.get(assessment_id, merchant_id=actor.merchant_id, store_id=actor.store.store_id if actor.store else None)
    await _actor_entitled(session, c, actor, row.store_id)
    review = await r.for_assessment(row.id)
    return await _stored_out(a, row, review_id=review.id if review else None)


@router.get("/assessments", response_model=AssessmentListOut, summary="Assessments, newest first (cursor-paginated)")
async def list_assessments(
    actor: ActorDep, session: SessionDep, c: ContainerDep, store_id: uuid.UUID | None = None,
    quality_status: Annotated[str | None, Query(pattern=r"^(HIGH_QUALITY|NEEDS_ATTENTION|INCOMPLETE|UNABLE_TO_ASSESS)$")] = None,
    source: Annotated[str | None, Query(pattern=r"^(checkout|order|api|review)$")] = None,
    date_from: FromQuery = None, date_to: ToQuery = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50, cursor: uuid.UUID | None = None,
) -> AssessmentListOut:
    if actor.store:
        store_id = store_id or actor.store.store_id
    if store_id is not None:
        await _actor_entitled(session, c, actor, store_id)
    stmt = select(AddressAssessment).where(AddressAssessment.merchant_id == actor.merchant_id)
    if store_id is not None:
        stmt = stmt.where(AddressAssessment.store_id == store_id)
    if quality_status:
        stmt = stmt.where(AddressAssessment.quality_status == quality_status)
    if source:
        stmt = stmt.where(AddressAssessment.source == source)
    if date_from:
        stmt = stmt.where(AddressAssessment.created_at >= date_from)
    if date_to:
        stmt = stmt.where(AddressAssessment.created_at < date_to)
    if cursor:
        stmt = stmt.where(AddressAssessment.id < cursor)
    rows = (await session.scalars(stmt.order_by(AddressAssessment.id.desc()).limit(limit + 1))).all()
    a, _ = _services(session, c)
    page = rows[:limit]
    # The seller sees the address of their own orders (kept encrypted for order/review checks until the snapshot expires).
    seller = actor.merchant is not None
    return AssessmentListOut(items=[_assessment_out(x, await a.reasons(x.id), suggestions=None, address=_address_of(a, x) if seller else None) for x in page],
                             next_cursor=str(page[-1].id) if len(rows) > limit else None)


@router.get("/reviews", response_model=ReviewListOut, summary="Merchant address reviews (filters: state, store, date)")
async def list_reviews(
    actor: ActorDep, session: SessionDep, c: ContainerDep, store_id: uuid.UUID | None = None,
    state: Annotated[str | None, Query(pattern=r"^(PENDING_REVIEW|CONFIRMED|IMPROVEMENT_REQUESTED|CORRECTED|RESOLVED|CANCELLED|open)$")] = None,
    date_from: FromQuery = None, date_to: ToQuery = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50, cursor: uuid.UUID | None = None,
) -> ReviewListOut:
    if actor.store:
        store_id = store_id or actor.store.store_id
    if store_id is not None:
        await _actor_entitled(session, c, actor, store_id)
    stmt = select(AddressReview).where(AddressReview.merchant_id == actor.merchant_id)
    if store_id is not None:
        stmt = stmt.where(AddressReview.store_id == store_id)
    if state == "open":
        stmt = stmt.where(AddressReview.state.not_in(TERMINAL))
    elif state:
        stmt = stmt.where(AddressReview.state == state)
    if date_from:
        stmt = stmt.where(AddressReview.opened_at >= date_from)
    if date_to:
        stmt = stmt.where(AddressReview.opened_at < date_to)
    if cursor:
        stmt = stmt.where(AddressReview.id < cursor)
    rows = (await session.scalars(stmt.order_by(AddressReview.id.desc()).limit(limit + 1))).all()
    a, r = _services(session, c)
    page = rows[:limit]
    return ReviewListOut(items=[await _review_out(r, a, x, actor, detail=False) for x in page],
                         next_cursor=str(page[-1].id) if len(rows) > limit else None)


@router.get("/reviews/{review_id}", response_model=ReviewOut, summary="One review with history and the current assessment")
async def get_review(review_id: uuid.UUID, actor: ActorDep, session: SessionDep, c: ContainerDep, response: Response) -> ReviewOut:
    a, r = _services(session, c)
    review = await r.get(review_id, merchant_id=actor.merchant_id, store_id=actor.store.store_id if actor.store else None)
    await _actor_entitled(session, c, actor, review.store_id)
    response.headers["ETag"] = _etag(review)
    return await _review_out(r, a, review, actor, detail=True)


@router.post("/reviews/{review_id}/actions", response_model=ReviewActionOut,
             summary="Review action (confirm, request_improvement, record_correction, reassess, resolve/close, cancel, override)")
async def review_action(
    review_id: uuid.UUID, body: ReviewActionIn, actor: ActorDep, session: SessionDep, c: ContainerDep, response: Response,
    idem: IdemHeader = None, if_match: Annotated[str | None, Header()] = None,
) -> ReviewActionOut:
    a, r = _services(session, c)
    peek = await r.get(review_id, merchant_id=actor.merchant_id, store_id=actor.store.store_id if actor.store else None)
    actor.check_store(peek.store_id)
    await ensure_product(session, c, store_id=peek.store_id, merchant_id=actor.merchant_id, product=PRODUCT, operational=False)
    expected = body.expected_version
    if if_match:
        m = _IF_MATCH.match(if_match.strip())
        if not m:
            raise ValidationFailed(details=[{"field": "If-Match", "issue": "invalid_format"}])
        expected = int(m.group(1))
    if body.action == "override" and not actor.merchant:
        raise Forbidden(code="role_required", message="Only an account owner or admin can override a review.")
    who = (ReviewActor(type="merchant_user", ref=actor.merchant.user_ref, roles=actor.merchant.roles) if actor.merchant
           else ReviewActor(type="store", ref=f"store:{actor.store.store_id}"))  # type: ignore[union-attr]
    result = await r.act(
        review_id, merchant_id=actor.merchant_id, store_id=peek.store_id, action="resolve" if body.action == "close" else body.action,
        actor=who, expected_version=expected, idempotency_key=idem, note=body.note, reason=body.reason,
        corrected_address=to_structured(body.corrected_address) if body.corrected_address else None,
        customer_confirmed=body.customer_confirmed,
    )
    response.headers["ETag"] = _etag(result.review)
    return ReviewActionOut(review=await _review_out(r, a, result.review, actor, detail=True), action_id=result.action.id,
                           replayed=result.replayed, notification_status=result.action.notification_status,
                           new_assessment_id=result.new_assessment.id if result.new_assessment else None)


# ------------------------------------------------------------------------------------------------ analytics (4I)


async def _range(session: AsyncSession, c: Container, principal: Any, store_id: uuid.UUID | None, date_from: datetime | None,
                 date_to: datetime | None) -> tuple[datetime, datetime]:
    end = (date_to or datetime.now(UTC)).astimezone(UTC)
    start = (date_from or end - timedelta(days=30)).astimezone(UTC)
    if start >= end:
        raise ValidationFailed(details=[{"field": "from", "issue": "must_be_before_to"}])
    if end - start > timedelta(days=MAX_RANGE_DAYS):
        raise ValidationFailed(details=[{"field": "from", "issue": f"range_exceeds_{MAX_RANGE_DAYS}_days"}])
    if store_id is not None:
        await StoreService(session, c.redis).get(store_id, merchant_id=principal.merchant_id)  # another merchant's store: 404
    return start, end


@router.get("/analytics/overview", response_model=AnalyticsOverviewOut,
            summary="Address quality, reasons, reviews, suggestion acceptance and usage from persisted assessments (merchant)")
async def analytics_overview(principal: MerchantDep, session: SessionDep, c: ContainerDep, store_id: uuid.UUID | None = None,
                             date_from: FromQuery = None, date_to: ToQuery = None,
                             top_reasons: Annotated[int, Query(ge=1, le=25)] = 10) -> AnalyticsOverviewOut:
    start, end = await _range(session, c, principal, store_id, date_from, date_to)
    data = await AnalyticsService(session).overview(principal.merchant_id, start=start, end=end, store_id=store_id, top_reasons=top_reasons)
    return AnalyticsOverviewOut(**data)


@router.get("/analytics/daily", response_model=AnalyticsDailyOut, summary="Assessments per UTC day (days without data are omitted)")
async def analytics_daily(principal: MerchantDep, session: SessionDep, c: ContainerDep, store_id: uuid.UUID | None = None,
                          date_from: FromQuery = None, date_to: ToQuery = None) -> AnalyticsDailyOut:
    start, end = await _range(session, c, principal, store_id, date_from, date_to)
    days = await AnalyticsService(session).daily(principal.merchant_id, start=start, end=end, store_id=store_id)
    return AnalyticsDailyOut(**{"from": start, "to": end}, store_id=store_id, days=days)

