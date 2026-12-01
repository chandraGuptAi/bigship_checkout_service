"""Phase 4E/4F: assessment persistence, retention, review workflow, concurrency, tenant isolation, leakage.

Real PostgreSQL through the restricted runtime role (RLS on) and real Redis. Postal data: the SYNTHETIC fixture only.
All addresses are synthetic.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.exc import DBAPIError, IntegrityError

from app.core.database import system_context, tenant_scope
from app.core.exceptions import Conflict, Forbidden, InvalidStateTransition, NotFound, PreconditionFailed, ValidationFailed
from app.modules.address_intelligence.directory import CACHE
from app.modules.address_intelligence.models import AddressAssessment, AddressReview, AddressReviewAction
from app.modules.address_intelligence.providers import ProviderRegistry
from app.modules.address_intelligence.reviews import ReviewActor, ReviewService
from app.modules.address_intelligence.service import AssessmentService, purge_expired_snapshots
from app.modules.audit.models import AuditLog
from app.shared.address.types import StructuredAddress
from tests.integration.phase2 import Harness
from tests.integration.phase4 import FIXTURE_VERSION, postal_fixture

__all__ = ["postal_fixture"]

GOOD = StructuredAddress(line1="Flat 12, Sea Breeze Apartments, 14th Road", line2="Hill Road, Bandra West", city="Mumbai", state="MH",
                         pincode="400050", first_name="Test", last_name="Customer")
WEAK = StructuredAddress(line1="near temple", city="Pune", state="MH", pincode="400050")
FIXABLE = StructuredAddress(line1="Flat 12, Sea Breeze Apartments, 14th Road", line2="Hill Road", city="Mumbay", state="Maharashtra",
                            pincode="400 050")
MERCHANT_USER = ReviewActor(type="merchant_user", ref="user-1", roles=frozenset({"staff"}))
ADMIN = ReviewActor(type="merchant_user", ref="admin-1", roles=frozenset({"admin"}))


class Ctx:
    def __init__(self, h: Harness, store_id: uuid.UUID, merchant_id: uuid.UUID, ref: str) -> None:
        self.h, self.store_id, self.merchant_id, self.ref = h, store_id, merchant_id, ref

    def services(self, s, settings=None):  # type: ignore[no-untyped-def]
        c = self.h.container
        a = AssessmentService(s, settings=settings or c.settings, cipher=c.cipher, pepper=c.pepper, providers=c.provider_registry)
        return a, ReviewService(s, cipher=c.cipher, pepper=c.pepper, assessments=a)

    def session(self):  # type: ignore[no-untyped-def]
        return self.h.container.session_factory()

    async def assess(self, addr: StructuredAddress = WEAK, *, source: str = "order", order_ref: str | None = None, key: str | None = None):  # type: ignore[no-untyped-def]
        async with self.session() as s, s.begin():
            await tenant_scope(s, self.merchant_id)
            a, _ = self.services(s)
            row, ev, created = await a.persist(merchant_id=self.merchant_id, store_id=self.store_id, addr=addr, source=source,
                                               order_ref=order_ref if source in ("order", "review") else None, idempotency_key=key)
            return row, ev, created

    async def open_review(self, addr: StructuredAddress = WEAK) -> uuid.UUID:
        row, _, _ = await self.assess(addr, order_ref=f"wc-{uuid.uuid4().hex[:8]}")
        async with self.session() as s, s.begin():
            await tenant_scope(s, self.merchant_id)
            _, r = self.services(s)
            review, created = await r.open_for(row, actor=ReviewActor(type="store", ref=f"store:{self.store_id}"))
            assert created
            return review.id

    async def act(self, review_id: uuid.UUID, action: str, actor: ReviewActor = MERCHANT_USER, **kw):  # type: ignore[no-untyped-def]
        async with self.session() as s, s.begin():
            await tenant_scope(s, self.merchant_id)
            _, r = self.services(s)
            return await r.act(review_id, merchant_id=self.merchant_id, action=action, actor=actor, **kw)


async def _ctx(h: Harness, owner_engine, ref: str) -> Ctx:  # type: ignore[no-untyped-def]
    conn = await h.connect(ref)
    async with owner_engine.connect() as c:
        mid = (await c.execute(text("SELECT merchant_id FROM stores WHERE id = :s"), {"s": uuid.UUID(conn.store_id)})).scalar_one()
    return Ctx(h, uuid.UUID(conn.store_id), mid, ref)


@pytest.fixture
async def ctx(harness: Harness, owner_engine, postal_fixture) -> Ctx:  # type: ignore[no-untyped-def]
    return await _ctx(harness, owner_engine, f"AI_{uuid.uuid4().hex[:8]}")


# ------------------------------------------------------------------------------------------------ assessments


async def test_order_assessment_persists_score_versions_reasons_and_encrypted_snapshot(ctx: Ctx, owner_engine) -> None:  # type: ignore[no-untyped-def]
    row, ev, created = await ctx.assess(FIXABLE, order_ref="wc-1001")
    assert created and ev is not None
    assert row.quality_score == ev.result.quality_score and row.quality_status == ev.result.quality_status
    assert row.rule_version == "1.0.0" and row.reference_dataset_version == FIXTURE_VERSION and row.reference_dataset_kind == "synthetic_fixture"
    assert row.provider_status == "not_configured" and row.provider_evidence["affects_score"] is False
    assert row.suggestion_count == 3 and {f["field"] for f in row.suggestion_fields} == {"city", "state", "pincode"}
    assert all(set(f) == {"field", "reason", "evidence_source", "confidence"} for f in row.suggestion_fields)  # no values
    assert row.snapshot_expires_at is not None and timedelta(days=89) < row.snapshot_expires_at - datetime.now(UTC) <= timedelta(days=90)
    async with owner_engine.connect() as c:
        raw = (await c.execute(text("SELECT address_snapshot_enc, suggestion_fields::text, dimensions::text FROM address_assessments WHERE id = :i"),
                               {"i": row.id})).one()
        reasons = (await c.execute(text("SELECT code, message FROM address_assessment_reasons WHERE assessment_id = :i"), {"i": row.id})).all()
    assert raw[0] and "Sea Breeze" not in raw[0] and "Mumbay" not in raw[0]  # ciphertext only
    assert "Mumbay" not in raw[1] and "Sea Breeze" not in raw[2]
    assert {r[0] for r in reasons} >= {"PIN_FOUND"} and all("Sea Breeze" not in r[1] and "Mumbay" not in r[1] for r in reasons)
    async with ctx.session() as s, s.begin():
        await tenant_scope(s, ctx.merchant_id)
        a, _ = ctx.services(s)
        snap = a.snapshot(await a.get(row.id, merchant_id=ctx.merchant_id))
    assert snap and snap["address"]["city"] == "Mumbay" and {x["field"] for x in snap["suggestions"]} == {"city", "state", "pincode"}
    assert all(x["requires_customer_confirmation"] for x in snap["suggestions"])


async def test_checkout_and_api_assessments_keep_no_snapshot(ctx: Ctx) -> None:
    for source in ("checkout", "api"):
        row, _, _ = await ctx.assess(GOOD, source=source)
        assert row.address_snapshot_enc is None and row.snapshot_expires_at is None and row.order_ref is None
        assert row.quality_status == "HIGH_QUALITY" and row.quality_score == 100


async def test_scores_are_deterministic_across_requests(ctx: Ctx) -> None:
    a, _, _ = await ctx.assess(WEAK, source="api")
    b, _, _ = await ctx.assess(WEAK, source="api")
    assert a.id != b.id and (a.quality_score, a.quality_status, a.dimensions) == (b.quality_score, b.quality_status, b.dimensions)


async def test_duplicate_requests_replay_and_key_reuse_conflicts(ctx: Ctx) -> None:
    first, _, created = await ctx.assess(WEAK, source="api", key="idem-0001")
    again, ev, created2 = await ctx.assess(WEAK, source="api", key="idem-0001")
    assert created and not created2 and ev is None and again.id == first.id
    with pytest.raises(Conflict) as exc:
        await ctx.assess(GOOD, source="api", key="idem-0001")
    assert exc.value.code == "idempotency_key_reused"


async def test_concurrent_duplicate_requests_create_one_assessment(ctx: Ctx, owner_engine) -> None:  # type: ignore[no-untyped-def]
    key = f"race-{uuid.uuid4().hex[:8]}"
    results = await asyncio.gather(*[ctx.assess(WEAK, source="api", key=key) for _ in range(5)])
    assert len({r[0].id for r in results}) == 1 and sum(1 for r in results if r[2]) == 1
    async with owner_engine.connect() as c:
        n = (await c.execute(text("SELECT count(*) FROM address_assessments WHERE store_id = :s AND idempotency_key = :k"),
                             {"s": ctx.store_id, "k": key})).scalar()
    assert n == 1


async def test_missing_reference_is_unavailable_never_invalid(ctx: Ctx) -> None:
    async with ctx.session() as s, s.begin():
        await tenant_scope(s, ctx.merchant_id)
        async with system_context(s, reason="test: simulate no active postal dataset"):
            await s.execute(text("UPDATE postal_datasets SET status = 'retired', retired_at = now() WHERE status = 'active'"))
        CACHE.clear()
        a, _ = ctx.services(s)
        ev = await a.evaluate(GOOD, idempotency_key="k" * 16)
        await s.rollback()
    CACHE.clear()
    codes = {c.code: c.status.value for c in ev.result.checks}
    assert codes["PIN_REFERENCE_UNAVAILABLE"] == "REFERENCE_UNAVAILABLE" and "PIN_FORMAT_INVALID" not in codes
    assert ev.result.reference_dataset_version is None and ev.result.evidence_confidence == "LOW"
    assert ev.result.dimensions["pin"]["applicable"] is False  # excluded from the denominator, not scored as failure


async def test_synthetic_reference_is_not_authoritative_in_production_like_settings(ctx: Ctx) -> None:
    prod_like = SimpleNamespace(is_production_like=True, address_scoring_rule_version="1.0.0", address_assessment_snapshot_days=90)
    async with ctx.session() as s, s.begin():
        await tenant_scope(s, ctx.merchant_id)
        a = AssessmentService(s, settings=prod_like, cipher=ctx.h.container.cipher, pepper=ctx.h.container.pepper,  # type: ignore[arg-type]
                              providers=ProviderRegistry(settings=ctx.h.container.settings))
        ev = await a.evaluate(GOOD, idempotency_key="k" * 16)
    assert ev.reference is not None and ev.reference.available is False
    assert "PIN_FOUND" not in {c.code for c in ev.result.checks} and ev.result.reference_dataset_version is None


async def test_unknown_pin_in_available_dataset_is_ambiguous_not_invalid(ctx: Ctx) -> None:
    row, ev, _ = await ctx.assess(StructuredAddress(line1="House 4, Lake Road", line2="Fixture Colony", city="Mumbai", state="MH",
                                                     pincode="400099"), source="api")
    assert ev is not None
    codes = {c.code: c.status.value for c in ev.result.checks}
    assert codes.get("PIN_NOT_IN_REFERENCE") == "AMBIGUOUS" and "PIN_FORMAT_INVALID" not in codes


async def test_snapshot_retention_purge_keeps_scores_and_blocks_reassess(ctx: Ctx, owner_engine) -> None:  # type: ignore[no-untyped-def]
    review_id = await ctx.open_review()
    async with ctx.session() as s, s.begin():
        await tenant_scope(s, ctx.merchant_id)
        review = await ctx.services(s)[1].get(review_id, merchant_id=ctx.merchant_id)
        aid = review.current_assessment_id
    async with owner_engine.begin() as c:
        await c.execute(text("UPDATE address_assessments SET snapshot_expires_at = now() - interval '1 minute' WHERE id = :i"), {"i": aid})
    async with ctx.session() as s, s.begin():
        await tenant_scope(s, ctx.merchant_id)
        assert ctx.services(s)[0].snapshot(await ctx.services(s)[0].get(aid, merchant_id=ctx.merchant_id)) is None  # expired = gone
        purged = await purge_expired_snapshots(s, merchant_id=ctx.merchant_id)
    assert purged == 1
    async with ctx.session() as s, s.begin():
        await tenant_scope(s, ctx.merchant_id)
        assert await purge_expired_snapshots(s, merchant_id=ctx.merchant_id) == 0  # idempotent
        row = await ctx.services(s)[0].get(aid, merchant_id=ctx.merchant_id)
    assert row.address_snapshot_enc is None and row.snapshot_purged_at is not None and row.quality_score is not None
    with pytest.raises(InvalidStateTransition) as exc:
        await ctx.act(review_id, "reassess")
    assert exc.value.code == "snapshot_purged"
    res = await ctx.act(review_id, "record_correction", corrected_address=GOOD, customer_confirmed=True)
    assert res.review.state == "CORRECTED"


async def test_suggestion_outcome_is_recorded_once(ctx: Ctx) -> None:
    row, _, _ = await ctx.assess(FIXABLE, source="checkout")
    plain, _, _ = await ctx.assess(GOOD, source="checkout")
    async with ctx.session() as s, s.begin():
        await tenant_scope(s, ctx.merchant_id)
        a, _ = ctx.services(s)
        r = await a.record_suggestion_outcome(await a.get(row.id, merchant_id=ctx.merchant_id), "accepted")
        assert r.suggestion_outcome == "accepted"
        assert (await a.record_suggestion_outcome(r, "accepted")).suggestion_outcome == "accepted"  # replay
        with pytest.raises(Conflict):
            await a.record_suggestion_outcome(r, "dismissed")
        with pytest.raises(InvalidStateTransition):
            await a.record_suggestion_outcome(await a.get(plain.id, merchant_id=ctx.merchant_id), "accepted")


# ------------------------------------------------------------------------------------------------ reviews


async def test_review_lifecycle_history_and_audit(ctx: Ctx, owner_engine) -> None:  # type: ignore[no-untyped-def]
    rid = await ctx.open_review()
    r1 = await ctx.act(rid, "request_improvement", note="Please add the flat number")
    assert r1.review.state == "IMPROVEMENT_REQUESTED" and r1.action.notification_status == "not_sent"  # recorded, not delivered
    r2 = await ctx.act(rid, "record_correction", corrected_address=GOOD, customer_confirmed=True, note="Customer confirmed by phone")
    assert r2.review.state == "CORRECTED" and r2.new_assessment is not None and r2.action.correction_source == "customer_confirmed"
    assert r2.new_assessment.supersedes_id == r2.review.origin_assessment_id and r2.new_assessment.source == "review"
    assert r2.new_assessment.quality_status == "HIGH_QUALITY" and r2.review.current_assessment_id == r2.new_assessment.id
    r3 = await ctx.act(rid, "resolve")
    assert r3.review.state == "RESOLVED" and r3.review.closed_at is not None and r3.review.version == 4
    async with ctx.session() as s, s.begin():
        await tenant_scope(s, ctx.merchant_id)
        hist = await ctx.services(s)[1].history(rid)
    assert [h["action"] for h in hist] == ["open", "request_improvement", "record_correction", "resolve"]
    assert hist[1]["note"] == "Please add the flat number" and hist[0]["actor_type"] == "store"
    async with owner_engine.connect() as c:
        notes = (await c.execute(text("SELECT note_enc FROM address_review_actions WHERE review_id = :r AND note_enc IS NOT NULL"), {"r": rid})).all()
        audits = (await c.execute(select(AuditLog.action, AuditLog.metadata_).where(AuditLog.resource_id == str(rid))
                                  .order_by(AuditLog.occurred_at, AuditLog.id))).all()
    assert notes and all("flat number" not in n[0] for n in notes)
    assert [a[0] for a in audits] == ["address_review.opened", "address_review.request_improvement", "address_review.record_correction",
                                      "address_review.resolve"]
    assert all("Sea Breeze" not in str(a[1]) and "flat number" not in str(a[1]) for a in audits)


async def test_invalid_and_terminal_transitions_are_rejected(ctx: Ctx) -> None:
    rid = await ctx.open_review()
    with pytest.raises(InvalidStateTransition):
        await ctx.act(rid, "resolve")  # PENDING_REVIEW cannot be resolved without a decision
    with pytest.raises(ValidationFailed):
        await ctx.act(rid, "teleport")
    await ctx.act(rid, "cancel")
    for action in ("confirm", "reassess", "override"):
        with pytest.raises(InvalidStateTransition):
            await ctx.act(rid, action, actor=ADMIN, reason="long enough reason")


async def test_correction_requires_customer_confirmation_and_address(ctx: Ctx) -> None:
    rid = await ctx.open_review()
    with pytest.raises(ValidationFailed) as e1:
        await ctx.act(rid, "record_correction", corrected_address=GOOD)
    assert e1.value.details[0]["issue"] == "customer_confirmation_required"
    with pytest.raises(ValidationFailed):
        await ctx.act(rid, "record_correction", customer_confirmed=True)


async def test_override_needs_owner_or_admin_and_reason(ctx: Ctx) -> None:
    rid = await ctx.open_review()
    with pytest.raises(Forbidden):
        await ctx.act(rid, "override", actor=ReviewActor(type="store", ref="store:x", roles=frozenset({"owner"})), reason="store cannot override")
    with pytest.raises(Forbidden):
        await ctx.act(rid, "override", actor=MERCHANT_USER, reason="staff cannot override this")
    with pytest.raises(ValidationFailed):
        await ctx.act(rid, "override", actor=ADMIN, reason="short")
    res = await ctx.act(rid, "override", actor=ADMIN, reason="Verified with customer on call")
    assert res.review.state == "RESOLVED" and res.review.overridden


async def test_reassess_uses_stored_address_and_keeps_state(ctx: Ctx) -> None:
    rid = await ctx.open_review(FIXABLE)
    await ctx.act(rid, "confirm")
    res = await ctx.act(rid, "reassess")
    assert res.review.state == "CONFIRMED" and res.new_assessment is not None and res.new_assessment.input_fingerprint
    assert res.new_assessment.supersedes_id is not None and res.new_assessment.rule_version == "1.0.0"


async def test_idempotent_review_actions(ctx: Ctx) -> None:
    rid = await ctx.open_review()
    a = await ctx.act(rid, "confirm", idempotency_key="act-0001", note="ok")
    b = await ctx.act(rid, "confirm", idempotency_key="act-0001", note="ok")
    assert not a.replayed and b.replayed and a.action.id == b.action.id and b.review.version == 2
    with pytest.raises(Conflict) as exc:
        await ctx.act(rid, "cancel", idempotency_key="act-0001")
    assert exc.value.code == "idempotency_key_reused"


async def test_stale_version_and_concurrent_actions(ctx: Ctx) -> None:
    rid = await ctx.open_review()
    with pytest.raises(PreconditionFailed):
        await ctx.act(rid, "confirm", expected_version=7)
    results = await asyncio.gather(ctx.act(rid, "confirm", expected_version=1), ctx.act(rid, "cancel", expected_version=1),
                                   return_exceptions=True)
    ok = [r for r in results if not isinstance(r, BaseException)]
    failed = [r for r in results if isinstance(r, BaseException)]
    assert len(ok) == 1 and len(failed) == 1 and isinstance(failed[0], PreconditionFailed)
    async with ctx.session() as s, s.begin():
        await tenant_scope(s, ctx.merchant_id)
        hist = await ctx.services(s)[1].history(rid)
    assert len(hist) == 2  # open + exactly one winner


async def test_one_open_review_per_order(ctx: Ctx) -> None:
    order = f"wc-{uuid.uuid4().hex[:6]}"
    first, _, _ = await ctx.assess(WEAK, order_ref=order)
    second, _, _ = await ctx.assess(WEAK, order_ref=order)
    async with ctx.session() as s, s.begin():
        await tenant_scope(s, ctx.merchant_id)
        _, r = ctx.services(s)
        rv1, c1 = await r.open_for(first, actor=MERCHANT_USER)
        rv2, c2 = await r.open_for(second, actor=MERCHANT_USER)
    assert c1 and not c2 and rv1.id == rv2.id


async def test_review_history_is_append_only(ctx: Ctx) -> None:
    rid = await ctx.open_review()
    async with ctx.session() as s:
        async with s.begin():
            await tenant_scope(s, ctx.merchant_id)
            with pytest.raises(DBAPIError, match="append-only"):
                async with s.begin_nested():
                    await s.execute(update(AddressReviewAction).where(AddressReviewAction.review_id == rid).values(actor_ref="tampered"))
            with pytest.raises(DBAPIError, match="append-only"):
                async with s.begin_nested():
                    await s.execute(text("DELETE FROM address_review_actions WHERE review_id = :r"), {"r": rid})


# ------------------------------------------------------------------------------------------------ isolation


async def test_cross_merchant_and_cross_store_access_is_denied(harness: Harness, owner_engine, ctx: Ctx) -> None:  # type: ignore[no-untyped-def]
    other = await _ctx(harness, owner_engine, f"AI_OTHER_{uuid.uuid4().hex[:6]}")
    rid = await ctx.open_review()
    row, _, _ = await ctx.assess(WEAK, source="api")
    # Service layer: another merchant gets 404 for both resources.
    async with other.session() as s, s.begin():
        await tenant_scope(s, other.merchant_id)
        a, r = other.services(s)
        with pytest.raises(NotFound):
            await a.get(row.id, merchant_id=other.merchant_id)
        with pytest.raises(NotFound):
            await r.get(rid, merchant_id=other.merchant_id)
        # Even asking with the right merchant id, RLS hides the rows from the other tenant's transaction.
        with pytest.raises(NotFound):
            await a.get(row.id, merchant_id=ctx.merchant_id)
        for table in ("address_assessments", "address_assessment_reasons", "address_reviews", "address_review_actions"):
            visible = (await s.execute(text(f"SELECT count(*) FROM {table} WHERE merchant_id = :m"), {"m": ctx.merchant_id})).scalar()  # noqa: S608
            assert visible == 0, table
    # Cross-store within the same merchant: scoped lookups are 404.
    second = await harness.connect(ctx.ref)  # a second store of the same merchant
    async with ctx.session() as s, s.begin():
        await tenant_scope(s, ctx.merchant_id)
        a, r = ctx.services(s)
        with pytest.raises(NotFound):
            await a.get(row.id, merchant_id=ctx.merchant_id, store_id=uuid.UUID(second.store_id))
        with pytest.raises(NotFound):
            await r.get(rid, merchant_id=ctx.merchant_id, store_id=uuid.UUID(second.store_id))


async def test_database_rejects_store_of_another_merchant(harness: Harness, owner_engine, ctx: Ctx) -> None:  # type: ignore[no-untyped-def]
    other = await _ctx(harness, owner_engine, f"AI_X_{uuid.uuid4().hex[:6]}")
    async with ctx.session() as s, s.begin():
        await tenant_scope(s, ctx.merchant_id)
        a, _ = ctx.services(s)
        with pytest.raises(IntegrityError, match="store does not belong to merchant"):
            await a.persist(merchant_id=ctx.merchant_id, store_id=other.store_id, addr=WEAK, source="api")
    async with ctx.session() as s, s.begin():
        await tenant_scope(s, ctx.merchant_id)
        a, _ = ctx.services(s)
        # Another tenant's merchant id: the trigger cannot even see that store under this tenant, and RLS WITH CHECK
        # would reject the row anyway. Either layer refusing is the required outcome.
        with pytest.raises(DBAPIError, match="row-level security|store does not belong to merchant"):
            await a.persist(merchant_id=other.merchant_id, store_id=other.store_id, addr=WEAK, source="api")
    # Even inside the maintenance bypass (RLS off), a store/merchant mismatch is refused by the trigger.
    async with ctx.session() as s, s.begin():
        a, _ = ctx.services(s)
        async with system_context(s, reason="test: trigger holds under bypass"):
            with pytest.raises(IntegrityError, match="store does not belong to merchant"):
                await a.persist(merchant_id=ctx.merchant_id, store_id=other.store_id, addr=WEAK, source="api")


async def test_review_rows_carry_merchant_and_store(ctx: Ctx) -> None:
    rid = await ctx.open_review()
    async with ctx.session() as s, s.begin():
        await tenant_scope(s, ctx.merchant_id)
        review = await s.get(AddressReview, rid)
        assessment = await s.get(AddressAssessment, review.origin_assessment_id)  # type: ignore[union-attr]
    assert review and assessment and review.merchant_id == assessment.merchant_id == ctx.merchant_id
    assert review.store_id == assessment.store_id == ctx.store_id and review.order_ref == assessment.order_ref


async def test_scoring_rules_are_read_only_reference_data(ctx: Ctx) -> None:
    async with ctx.session() as s, s.begin():
        await tenant_scope(s, ctx.merchant_id)
        rows = (await s.execute(text("SELECT version, definition->'weights'->>'pin' FROM address_scoring_rules"))).all()
        assert [tuple(r) for r in rows] == [("1.0.0", "20")]
        with pytest.raises(DBAPIError, match="row-level security"):
            async with s.begin_nested():
                await s.execute(text("INSERT INTO address_scoring_rules (version, status, definition) VALUES ('9.9.9', 'active', '{}')"))
        updated = await s.execute(text("UPDATE address_scoring_rules SET status = 'retired' WHERE version = '1.0.0'"))
        assert updated.rowcount == 0  # invisible to UPDATE without the maintenance bypass


async def test_key_rotation_rewraps_snapshots_and_notes_without_breaking_append_only(ctx: Ctx, owner_engine) -> None:  # type: ignore[no-untyped-def]
    import json

    from app.core.dependencies import Container
    from app.workers.customer_data import count_tokens_needing_rewrap, rewrap_customer_data
    from tests.conftest import b64key, build_settings

    rid = await ctx.open_review(FIXABLE)
    await ctx.act(rid, "request_improvement", note="Ask for the wing number")
    old = ctx.h.container.settings
    keks = json.loads(old.local_keks.get_secret_value())  # type: ignore[union-attr]
    rotated = build_settings(database_url=old.database_url.get_secret_value(), redis_url=old.redis_url.get_secret_value(),
                             token_pepper=old.token_pepper.get_secret_value(), local_keks=json.dumps({**keks, "kek-2": b64key()}),
                             active_kek_id="kek-2", blind_index_keys=old.blind_index_keys.get_secret_value())
    container = Container.build(rotated)
    try:
        async with container.session_factory() as s, s.begin():
            assert await count_tokens_needing_rewrap(s, container.cipher, merchant_id=ctx.merchant_id) >= 2
            result = await rewrap_customer_data(s, container.cipher, merchant_id=ctx.merchant_id)
            assert result.failed == 0 and result.rewrapped >= 2
        async with container.session_factory() as s, s.begin():
            assert await count_tokens_needing_rewrap(s, container.cipher, merchant_id=ctx.merchant_id) == 0
            await tenant_scope(s, ctx.merchant_id)
            a = AssessmentService(s, settings=rotated, cipher=container.cipher, pepper=container.pepper, providers=container.provider_registry)
            r = ReviewService(s, cipher=container.cipher, pepper=container.pepper, assessments=a)
            hist = await r.history(rid)
            review = await r.get(rid, merchant_id=ctx.merchant_id)
            snap = a.snapshot(await a.get(review.origin_assessment_id, merchant_id=ctx.merchant_id))
        assert hist[1]["note"] == "Ask for the wing number" and snap and snap["address"]["city"] == "Mumbay"
        async with owner_engine.connect() as c:
            notes = (await c.execute(text("SELECT note_enc FROM address_review_actions WHERE review_id = :r AND note_enc IS NOT NULL"), {"r": rid})).all()
        assert notes and all(n[0].startswith("bscenc1.kek-2.") for n in notes)
        # Re-wrap is the only UPDATE the bypass allows: changing any other column is still refused.
        async with container.session_factory() as s, s.begin():
            async with system_context(s, reason="test: append-only under bypass"):
                with pytest.raises(DBAPIError, match="append-only"):
                    async with s.begin_nested():
                        await s.execute(text("UPDATE address_review_actions SET to_state = 'RESOLVED' WHERE review_id = :r"), {"r": rid})
    finally:
        await container.close()
