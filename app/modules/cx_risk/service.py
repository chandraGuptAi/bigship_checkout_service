"""CX Risk evaluation: merchant-scoped history -> rule engine -> merchant policy, persisted once per reference."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.address_intelligence.models import AddressAssessment
from app.modules.configuration.schemas import CxRiskSettings
from app.modules.cx_risk.engine import RULE_VERSION, Assessment, History, assess, decide
from app.modules.cx_risk.models import CxAssessment
from app.modules.order_events.models import CxOrder
from app.shared.ids import uuid7


async def load_history(session: AsyncSession, merchant_id: uuid.UUID, customer: str, *, exclude_order: tuple[uuid.UUID, str] | None = None) -> History:
    """This customer's orders at this merchant only (never across merchants)."""
    o = CxOrder
    stmt = select(
        func.count(), func.count().filter(o.status == "DELIVERED"), func.count().filter(o.status == "RTO"),
        func.count().filter(o.status == "CANCELLED"), func.count().filter(o.payment_method == "COD"),
        func.count().filter(o.payment_method == "PREPAID"),
        func.count().filter((o.status == "RTO") & (o.payment_method == "COD")),
    ).where(o.merchant_id == merchant_id, o.customer_key == customer)
    if exclude_order:
        stmt = stmt.where((o.store_id != exclude_order[0]) | (o.order_ref != exclude_order[1]))
    total, delivered, rto, cancelled, cod, prepaid, cod_rto = (await session.execute(stmt)).one()
    return History(total, delivered, rto, cancelled, cod, prepaid, cod_rto)


async def address_quality(session: AsyncSession, store_id: uuid.UUID, order_ref: str | None, hint: str | None) -> str | None:
    """Optional signal: the stored Address Intelligence status of this order, else the caller's hint. Never required."""
    if order_ref:
        found = await session.scalar(select(AddressAssessment.quality_status).where(
            AddressAssessment.store_id == store_id, AddressAssessment.order_ref == order_ref)
            .order_by(AddressAssessment.created_at.desc()).limit(1))
        if found:
            return str(found)
    return hint


async def evaluate(
    session: AsyncSession, *, merchant_id: uuid.UUID, store_id: uuid.UUID, eval_ref: str, customer: str | None, payment_method: str | None,
    order_ref: str | None, quality_hint: str | None, settings: CxRiskSettings,
) -> tuple[CxAssessment, Assessment, dict[str, Any]]:
    if customer is None:
        result = Assessment("INSUFFICIENT_DATA", None, [{"code": "NO_CUSTOMER_IDENTIFIER", "points": 0}])
    else:
        quality = await address_quality(session, store_id, order_ref, quality_hint) if settings.use_address_quality else None
        history = await load_history(session, merchant_id, customer, exclude_order=(store_id, order_ref) if order_ref else None)
        result = assess(history, payment_method=payment_method, address_quality=quality)
    decision = decide(result.level, settings)
    now = datetime.now(UTC)
    values = {"risk_level": result.level, "score": result.score, "reasons": result.reasons, "decision": decision,
              "rule_version": RULE_VERSION, "updated_at": now}
    row = (await session.execute(
        insert(CxAssessment).values(id=uuid7(), merchant_id=merchant_id, store_id=store_id, eval_ref=eval_ref, **values)
        .on_conflict_do_update(index_elements=["store_id", "eval_ref"], set_=values).returning(CxAssessment)
    )).scalar_one()
    return row, result, decision


async def analytics(session: AsyncSession, merchant_id: uuid.UUID, *, start: datetime, end: datetime, store_id: uuid.UUID | None) -> dict[str, Any]:
    """Counts and rates over persisted rows only. A rate with no denominator is ``None``."""
    a, o = CxAssessment, CxOrder
    a_where = [a.merchant_id == merchant_id, a.created_at >= start, a.created_at < end]
    o_where = [o.merchant_id == merchant_id, o.placed_at >= start, o.placed_at < end]
    if store_id:
        a_where.append(a.store_id == store_id)
        o_where.append(o.store_id == store_id)

    levels = {lvl: 0 for lvl in ("LOW", "MEDIUM", "HIGH", "INSUFFICIENT_DATA")}
    for lvl, n in (await session.execute(select(a.risk_level, func.count()).where(*a_where).group_by(a.risk_level))).all():
        levels[lvl] = int(n)
    restricted = await session.scalar(select(func.count()).where(*a_where, a.decision["cod_allowed"].as_boolean().is_(False))) or 0

    def rate(num: int, den: int) -> float | None:
        return round(num / den, 4) if den else None

    def outcome(rows: list[Any]) -> dict[str, Any]:
        d = {s: 0 for s in ("PLACED", "CANCELLED", "DELIVERED", "RTO")}
        for status, n in rows:
            d[status] = int(n)
        total, resolved = sum(d.values()), d["DELIVERED"] + d["RTO"]
        return {"orders": total, "open": d["PLACED"], "cancelled": d["CANCELLED"], "delivered": d["DELIVERED"], "rto": d["RTO"],
                "rto_rate": rate(d["RTO"], resolved), "cancellation_rate": rate(d["CANCELLED"], total)}

    overall = outcome((await session.execute(select(o.status, func.count()).where(*o_where).group_by(o.status))).all())
    by_payment = {pm: outcome((await session.execute(select(o.status, func.count()).where(*o_where, o.payment_method == pm)
                                                     .group_by(o.status))).all()) for pm in ("COD", "PREPAID")}
    joined = (await session.execute(
        select(a.risk_level, o.status, func.count()).join(a, a.id == o.assessment_id).where(*o_where).group_by(a.risk_level, o.status)
    )).all()
    by_level: dict[str, list[Any]] = {}
    for lvl, status, n in joined:
        by_level.setdefault(lvl, []).append((status, n))
    return {
        "data_available": bool(sum(levels.values()) or overall["orders"]),
        "evaluations": {"total": sum(levels.values()), "by_level": levels, "cod_restricted": int(restricted)},
        "orders": overall, "by_payment_method": by_payment,
        "outcomes_by_risk_level": {lvl: outcome(rows) for lvl, rows in sorted(by_level.items())},
        "note": ("Rates use only verified delivered/RTO outcomes and recorded cancellations; open orders are excluded from the RTO rate. "
                 "Risk levels are rule-based and explainable, not a prediction guarantee."),
    }

