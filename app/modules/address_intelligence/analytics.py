"""Merchant-facing Address Intelligence analytics (Phase 4I), computed only from persisted rows.

Nothing here is estimated or modelled. Every figure is a count or an average over `address_assessments`,
`address_assessment_reasons`, `address_reviews`, `address_review_actions` and `usage_records` for one merchant, an optional
store and a date range. A rate whose denominator is zero is ``null`` (never 0 %, never a guess). No delivery, return-to-origin
(RTO) or revenue figure exists in this data, so none is produced: the score measures address completeness and consistency.

Tenant isolation: every query filters on ``merchant_id`` taken from the authenticated principal, and forced RLS repeats the
filter in the database.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import and_, func, literal_column, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.address_intelligence.models import (
    QUALITY_STATUSES,
    REVIEW_STATES,
    AddressAssessment,
    AddressAssessmentReason,
    AddressReview,
    AddressReviewAction,
)
from app.modules.entitlement.usage import ADDRESS_INTELLIGENCE_METRICS, UsageMeter, period_key
from app.modules.entitlement.usage_models import UsageRecord

MAX_RANGE_DAYS = 366
ISSUE_STATUSES = ("INVALID", "MISSING_INFORMATION", "AMBIGUOUS")
NOTE = ("Scores describe address completeness and internal consistency. They are not delivery predictions, and no delivery, "
        "return-to-origin or revenue data is used or implied.")


def rate(numerator: int, denominator: int) -> float | None:
    return round(numerator / denominator, 4) if denominator else None


class AnalyticsService:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def overview(self, merchant_id: uuid.UUID, *, start: datetime, end: datetime, store_id: uuid.UUID | None = None,
                       top_reasons: int = 10) -> dict[str, Any]:
        a = AddressAssessment
        a_where = [a.merchant_id == merchant_id, a.created_at >= start, a.created_at < end]
        r_where = [AddressReview.merchant_id == merchant_id, AddressReview.opened_at >= start, AddressReview.opened_at < end]
        if store_id is not None:
            a_where.append(a.store_id == store_id)
            r_where.append(AddressReview.store_id == store_id)

        # ---- assessments (every persisted assessment, including checkout edits and reassessments)
        by_status = {s: 0 for s in QUALITY_STATUSES}
        for status, n in (await self._s.execute(select(a.quality_status, func.count()).where(*a_where).group_by(a.quality_status))).all():
            by_status[status] = int(n)
        total = sum(by_status.values())
        avg_score, scored = (await self._s.execute(select(func.avg(a.quality_score), func.count(a.quality_score)).where(*a_where))).one()
        by_source = {src: int(n) for src, n in (await self._s.execute(select(a.source, func.count()).where(*a_where).group_by(a.source))).all()}
        by_ref_kind = {(k or "none"): int(n) for k, n in (await self._s.execute(
            select(a.reference_dataset_kind, func.count()).where(*a_where).group_by(a.reference_dataset_kind))).all()}
        confidence = {k: int(n) for k, n in (await self._s.execute(select(a.evidence_confidence, func.count()).where(*a_where)
                                                                   .group_by(a.evidence_confidence))).all()}

        # ---- orders: the latest assessment of each order in the range
        latest = (select(a.store_id, a.order_ref, a.quality_status, a.quality_score)
                  .where(*a_where, a.order_ref.is_not(None))
                  .distinct(a.store_id, a.order_ref).order_by(a.store_id, a.order_ref, a.created_at.desc(), a.id.desc()).subquery())
        order_status = {s: 0 for s in QUALITY_STATUSES}
        for status, n in (await self._s.execute(select(latest.c.quality_status, func.count()).group_by(latest.c.quality_status))).all():
            order_status[status] = int(n)
        order_avg = await self._s.scalar(select(func.avg(latest.c.quality_score)))
        orders_total = sum(order_status.values())

        # ---- common validation reasons (issues only: INVALID, MISSING_INFORMATION, AMBIGUOUS)
        rr = AddressAssessmentReason
        reason_rows = (await self._s.execute(
            select(rr.code, rr.dimension, rr.severity, rr.status, func.max(rr.message), func.count(func.distinct(rr.assessment_id)))
            .join(a, a.id == rr.assessment_id)
            .where(*a_where, rr.merchant_id == merchant_id, rr.status.in_(ISSUE_STATUSES))
            .group_by(rr.code, rr.dimension, rr.severity, rr.status)
            .order_by(func.count(func.distinct(rr.assessment_id)).desc(), rr.code).limit(max(1, min(top_reasons, 25))))).all()
        reasons = [{"code": c, "dimension": d, "severity": sv, "status": st, "message": m, "assessments": int(n),
                    "share_of_assessments": rate(int(n), total)} for c, d, sv, st, m, n in reason_rows]

        # ---- reviews opened in the range (current state of each)
        review_by_state = {s: 0 for s in REVIEW_STATES}
        for state, n in (await self._s.execute(select(AddressReview.state, func.count()).where(*r_where).group_by(AddressReview.state))).all():
            review_by_state[state] = int(n)
        opened = sum(review_by_state.values())
        resolved, cancelled = review_by_state["RESOLVED"], review_by_state["CANCELLED"]
        overridden = int(await self._s.scalar(select(func.count()).where(*r_where, AddressReview.overridden.is_(True))) or 0)
        median_close = await self._s.scalar(
            select(func.percentile_cont(0.5).within_group(
                literal_column("extract(epoch from (address_reviews.closed_at - address_reviews.opened_at))")))
            .where(*r_where, AddressReview.state == "RESOLVED"))
        corrected = int(await self._s.scalar(
            select(func.count(func.distinct(AddressReviewAction.review_id)))
            .join(AddressReview, AddressReview.id == AddressReviewAction.review_id)
            .where(*r_where, AddressReviewAction.action == "record_correction")) or 0)

        # ---- correction suggestions at checkout and on orders
        with_sugg = int(await self._s.scalar(select(func.count()).where(*a_where, a.suggestion_count > 0)) or 0)
        outcomes = {k: int(n) for k, n in (await self._s.execute(
            select(a.suggestion_outcome, func.count()).where(*a_where, a.suggestion_outcome.is_not(None)).group_by(a.suggestion_outcome))).all()}
        recorded = sum(outcomes.values())
        accepted, partial = outcomes.get("accepted", 0), outcomes.get("partially_accepted", 0)

        # ---- product usage (durable, idempotent usage records) and the current period's quota position
        u = UsageRecord
        u_where = [u.merchant_id == merchant_id, u.product_code == "ADDRESS_INTELLIGENCE", u.occurred_at >= start, u.occurred_at < end]
        if store_id is not None:
            u_where.append(u.store_id == store_id)
        usage = {m: 0 for m in ADDRESS_INTELLIGENCE_METRICS}
        for metric, qty in (await self._s.execute(select(u.metric, func.sum(u.quantity)).where(*u_where).group_by(u.metric))).all():
            usage[metric] = int(qty)
        period = await UsageMeter(self._s).summary(merchant_id, period=period_key(end - timedelta(seconds=1)), store_id=store_id)
        quota = {env: {m: {"used": v["merchant_used"], "quota": v["quota"], "remaining": v["remaining"]} for m, v in metrics.items()}
                 for env, metrics in period.get("ADDRESS_INTELLIGENCE", {}).items()}

        return {
            "filters": {"from": start.isoformat(), "to": end.isoformat(), "store_id": str(store_id) if store_id else None},
            "data_available": total > 0,
            "assessments": {"total": total, "by_status": by_status, "average_quality_score": round(float(avg_score), 1) if avg_score is not None else None,
                            "scored": int(scored), "by_source": by_source, "by_evidence_confidence": confidence},
            "orders": {"assessed": orders_total, "by_status": order_status,
                       "average_quality_score": round(float(order_avg), 1) if order_avg is not None else None,
                       "share_not_high_quality": rate(orders_total - order_status["HIGH_QUALITY"], orders_total)},
            "common_reasons": reasons,
            "reviews": {"opened": opened, "by_state": review_by_state, "open": opened - resolved - cancelled, "resolved": resolved,
                        "cancelled": cancelled, "overridden": overridden, "with_customer_confirmed_correction": corrected,
                        "resolution_rate": rate(resolved, opened - cancelled),
                        "median_hours_to_resolve": round(float(median_close) / 3600, 2) if median_close is not None else None},
            "suggestions": {"assessments_with_suggestions": with_sugg, "outcomes_recorded": recorded, "accepted": accepted,
                            "partially_accepted": partial, "dismissed": outcomes.get("dismissed", 0),
                            "acceptance_rate": rate(accepted + partial, recorded), "full_acceptance_rate": rate(accepted, recorded)},
            "usage": {"in_range": usage, "current_period": quota},
            "reference_data": {"assessments_by_dataset_kind": by_ref_kind, "used_test_data": by_ref_kind.get("synthetic_fixture", 0),
                               "without_reference": by_ref_kind.get("none", 0)},
            "note": NOTE,
        }

    async def daily(self, merchant_id: uuid.UUID, *, start: datetime, end: datetime, store_id: uuid.UUID | None = None) -> list[dict[str, Any]]:
        """One row per UTC day that has assessments (days without data are simply absent, never zero-filled with invented values)."""
        a = AddressAssessment
        day = func.date_trunc("day", a.created_at)
        where = [a.merchant_id == merchant_id, a.created_at >= start, a.created_at < end]
        if store_id is not None:
            where.append(a.store_id == store_id)
        stmt = select(day.label("day"), a.quality_status, func.count(), func.avg(a.quality_score)).where(and_(*where)).group_by(day, a.quality_status)
        days: dict[str, dict[str, Any]] = {}
        sums: dict[str, tuple[float, int]] = {}
        for d, status, n, avg in (await self._s.execute(stmt.order_by(day))).all():
            key = d.date().isoformat()
            row = days.setdefault(key, {"date": key, "total": 0, "by_status": {s: 0 for s in QUALITY_STATUSES}, "average_quality_score": None})
            row["total"] += int(n)
            row["by_status"][status] = int(n)
            if avg is not None:
                s, c = sums.get(key, (0.0, 0))
                sums[key] = (s + float(avg) * int(n), c + int(n))
        # weighted average per day over rows that have a score (UNABLE_TO_ASSESS has none)
        scored = {k: await self._scored_count(merchant_id, k, store_id) for k in sums}
        for k, (s, _c) in sums.items():
            if scored[k]:
                days[k]["average_quality_score"] = round(s / scored[k], 1)
        return list(days.values())

    async def _scored_count(self, merchant_id: uuid.UUID, day_iso: str, store_id: uuid.UUID | None) -> int:
        a = AddressAssessment
        start = datetime.fromisoformat(day_iso + "T00:00:00+00:00")
        where = [a.merchant_id == merchant_id, a.created_at >= start, a.created_at < start + timedelta(days=1), a.quality_score.is_not(None)]
        if store_id is not None:
            where.append(a.store_id == store_id)
        return int(await self._s.scalar(select(func.count()).where(*where)) or 0)


__all__ = ["AnalyticsService", "MAX_RANGE_DAYS", "NOTE", "rate", "text"]
