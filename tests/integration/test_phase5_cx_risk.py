"""Phase 5: CX Risk end to end through the ASGI app (real PostgreSQL with RLS, real Redis; MOCK VaaS and MOCK ERP).

Covers idempotent events, verified-only logistics outcomes, neutral new customers, advisory default vs explicit COD
restriction, merchant isolation, entitlement and metering, the job-queue ERP path and analytics.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import text

from app.core.database import system_context
from app.integrations.bigship_erp import LogisticsOutcome, MockErpAdapter
from app.workers.jobs import run_due_jobs
from tests.integration.phase2 import V1, Harness, mock_merchant
from tests.integration.phase4 import AiStore, make_ai_store

CX = f"{V1}/cx-risk"
PHONE = "9876543210"


def ref() -> str:
    return f"CX{uuid.uuid4().hex[:8].upper()}"


async def store(h: Harness, r: str, *, quota: dict[str, int] | None = None, **settings: Any) -> AiStore:
    s = await make_ai_store(h, r, products=("CX_RISK",))
    if quota:
        assert (await h.mock_vaas_subscription(r, "CX_RISK", quota=quota)).status_code == 200
    if settings:
        assert (await s.configure("CX_RISK", **settings)).status_code == 200
    return s


async def post(s: AiStore, path: str, body: dict[str, Any]):  # type: ignore[no-untyped-def]
    return await s.h.c.post(f"{CX}{path}", json=body, headers=s.headers)


async def place(s: AiStore, order_ref: str, *, pm: str = "COD", phone: str = PHONE, **extra: Any):  # type: ignore[no-untyped-def]
    return await post(s, "/orders/events", {"event_id": f"ev-{order_ref}-placed", "event_type": "order_placed", "order_ref": order_ref,
                                            "payment_method": pm, "amount": "499.00", "customer": {"phone": phone}, **extra})


async def logistics(s: AiStore, order_ref: str, kind: str, event_id: str | None = None):  # type: ignore[no-untyped-def]
    return await s.h.c.post(f"{CX}/logistics/events", headers=s.merchant,
                            json={"store_id": str(s.conn.store_id), "event_id": event_id or f"lg-{order_ref}-{kind}", "event_type": kind,
                                  "order_ref": order_ref})


async def evaluate(s: AiStore, *, phone: str = PHONE, pm: str = "COD", eval_ref: str | None = None, **extra: Any):  # type: ignore[no-untyped-def]
    return await post(s, "/evaluate", {"eval_ref": eval_ref or f"co-{uuid.uuid4().hex[:12]}", "customer": {"phone": phone},
                                       "payment_method": pm, **extra})


async def history(s: AiStore, rtos: int, delivered: int, phone: str = PHONE) -> None:
    for i in range(rtos + delivered):
        o = f"h-{uuid.uuid4().hex[:8]}"
        assert (await place(s, o, phone=phone)).status_code == 202
        assert (await logistics(s, o, "rto" if i < rtos else "delivered")).status_code == 202


async def query(h: Harness, s: AiStore, sql: str, **params: Any) -> Any:
    async with h.container.session_factory() as db, db.begin(), system_context(db, reason="test: inspect rows"):
        return (await db.execute(text(sql), params)).all()


async def make_jobs_due(h: Harness, s: AiStore) -> None:
    async with h.container.session_factory() as db, db.begin(), system_context(db, reason="test: make the job due"):
        await db.execute(text("UPDATE jobs SET run_at = now() - interval '1 minute' WHERE dedupe_key LIKE :k"),
                         {"k": f"erp_outcome_check:{s.conn.store_id}:%"})


async def test_new_customer_is_neutral_and_advisory_by_default(harness: Harness) -> None:
    s = await store(harness, ref())
    body = (await evaluate(s)).json()
    assert body["risk_level"] == "INSUFFICIENT_DATA" and body["score"] is None and body["reasons"][0]["code"] == "NEW_CUSTOMER"
    assert body["decision"]["mode"] == "advisory" and body["decision"]["cod_allowed"] is True
    await history(s, rtos=2, delivered=0)
    high = (await evaluate(s)).json()
    assert high["risk_level"] == "HIGH" and "RTO_RATE_HIGH" in {r["code"] for r in high["reasons"]}
    assert high["decision"]["cod_allowed"] is True and high["decision"]["mode"] == "advisory"  # explicit opt-in required


async def test_cod_restriction_only_when_enabled_and_prepaid_never_restricted(harness: Harness) -> None:
    s = await store(harness, ref(), risk_based_cod_controls=True, prepaid_incentive_on_high_risk=True)
    await history(s, rtos=2, delivered=0)
    d = (await evaluate(s)).json()["decision"]
    assert d["mode"] == "enforced" and d["cod_allowed"] is False and d["prepaid_allowed"] is True and d["prepaid_incentive"]
    pol = (await s.h.c.get(f"{CX}/policy", headers=s.headers)).json()
    assert pol["mode"] == "enforced" and pol["network_order_history"] is False
    other = (await evaluate(s, phone="9123456780")).json()  # a different (new) customer is untouched
    assert other["risk_level"] == "INSUFFICIENT_DATA" and other["decision"]["cod_allowed"] is True


async def test_events_are_idempotent_and_logistics_only_from_verified_sources(harness: Harness) -> None:
    s = await store(harness, ref())
    o = "wc-1001"
    assert (await place(s, o)).json() == {"replayed": False, "applied": True}
    again = await place(s, o)
    assert again.status_code == 200 and again.json()["replayed"] is True
    # the plugin (store credential) cannot report delivery or RTO
    bad = await post(s, "/orders/events", {"event_id": "ev-x-delivered", "event_type": "delivered", "order_ref": o})
    assert bad.status_code == 422
    no_customer = await post(s, "/orders/events", {"event_id": "ev-x-placed", "event_type": "order_placed", "order_ref": "wc-2",
                                                   "payment_method": "COD"})
    assert no_customer.status_code == 422
    # out-of-order: a verified outcome before the order is known is kept and applied when the order arrives
    assert (await logistics(s, "wc-ooo", "rto")).json()["applied"] is False
    await place(s, "wc-ooo")
    assert (await query(harness, s, "SELECT status FROM cx_orders WHERE order_ref = 'wc-ooo'"))[0][0] == "RTO"
    assert (await logistics(s, "wc-ooo", "delivered", "lg-other-1")).status_code == 202
    assert (await query(harness, s, "SELECT status FROM cx_orders WHERE order_ref = 'wc-ooo'"))[0][0] == "RTO"  # final outcome kept


async def test_cancellation_counts_and_history_is_merchant_scoped(harness: Harness) -> None:
    a, b = await store(harness, ref()), await store(harness, ref())
    for i in range(2):
        o = f"c-{i}"
        await place(a, o)
        cancelled = await post(a, "/orders/events", {"event_id": f"cancel-{o}", "event_type": "order_cancelled", "order_ref": o})
        assert cancelled.status_code == 202
    assert (await evaluate(a)).json()["risk_level"] != "INSUFFICIENT_DATA"  # two cancellations are enough history
    assert (await evaluate(b)).json()["risk_level"] == "INSUFFICIENT_DATA"  # same phone at another merchant: no shared history
    foreign = await harness.c.post(f"{CX}/logistics/events", headers=mock_merchant(b.ref), json={
        "store_id": str(a.conn.store_id), "event_id": "lg-foreign-1", "event_type": "delivered", "order_ref": "c-0"})
    assert foreign.status_code == 404


async def test_address_quality_is_optional_and_not_required(harness: Harness) -> None:
    s = await store(harness, ref())
    await history(s, rtos=1, delivered=3)  # 25 % RTO -> MEDIUM
    base = (await evaluate(s)).json()
    with_addr = (await evaluate(s, address_quality="INCOMPLETE")).json()
    assert base["risk_level"] == "MEDIUM" and "ADDRESS_QUALITY_LOW" not in {r["code"] for r in base["reasons"]}
    assert "ADDRESS_QUALITY_LOW" in {r["code"] for r in with_addr["reasons"]} and with_addr["score"] > base["score"]


async def test_entitlement_and_metering(harness: Harness) -> None:
    s = await store(harness, ref(), quota={"risk_evaluation": 2})
    e1, e2, e3 = (f"co-{uuid.uuid4().hex[:10]}" for _ in range(3))
    assert (await evaluate(s, eval_ref=e1)).status_code == 200
    assert (await evaluate(s, eval_ref=e1)).status_code == 200  # re-evaluating the same checkout is not metered again
    assert (await evaluate(s, eval_ref=e2)).status_code == 200
    third = await evaluate(s, eval_ref=e3)
    assert third.status_code == 403 and third.json()["error"]["code"] == "quota_exceeded"
    plain = await make_ai_store(harness, ref())  # no CX_RISK subscription
    assert (await post(plain, "/evaluate", {"eval_ref": "co-abcdefgh", "customer": {"phone": PHONE}})).status_code == 403


async def test_erp_adapter_job_applies_verified_outcome(harness: Harness) -> None:
    s = await store(harness, ref())
    erp = MockErpAdapter()
    harness.container.erp_adapter = erp
    try:
        await place(s, "wc-erp-1")
        assert await run_due_jobs(harness.container) == 0  # the first check is scheduled one hour out
        await make_jobs_due(harness, s)
        assert await run_due_jobs(harness.container) == 1  # no outcome yet: rescheduled with backoff
        await make_jobs_due(harness, s)
        erp.outcomes[(uuid.UUID(str(s.conn.store_id)), "wc-erp-1")] = LogisticsOutcome("shp-1", "delivered", datetime.now(UTC) - timedelta(days=1))
        assert await run_due_jobs(harness.container) == 1
        row = (await query(harness, s, "SELECT status, outcome_source FROM cx_orders WHERE order_ref = 'wc-erp-1'"))[0]
        assert tuple(row) == ("DELIVERED", "erp")
        assert (await query(harness, s, "SELECT status FROM jobs WHERE dedupe_key LIKE :k", k=f"erp_outcome_check:{s.conn.store_id}:%"))[0][0] == "done"
    finally:
        harness.container.erp_adapter = None


async def test_analytics_from_persisted_data_and_isolation(harness: Harness) -> None:
    s = await store(harness, ref())
    empty = (await harness.c.get(f"{CX}/analytics/overview", headers=s.merchant)).json()
    assert empty["data_available"] is False and empty["orders"]["rto_rate"] is None
    await history(s, rtos=2, delivered=0)
    ev = (await evaluate(s)).json()
    await place(s, "wc-an-1", assessment_id=ev["assessment_id"])
    await logistics(s, "wc-an-1", "rto")
    b = (await harness.c.get(f"{CX}/analytics/overview", headers=s.merchant)).json()
    assert b["data_available"] is True and b["orders"]["orders"] == 3 and b["orders"]["rto"] == 3 and b["orders"]["rto_rate"] == 1.0
    assert b["by_payment_method"]["COD"]["orders"] == 3 and b["by_payment_method"]["PREPAID"]["rto_rate"] is None
    assert b["outcomes_by_risk_level"]["HIGH"]["rto"] == 1 and b["evaluations"]["by_level"]["HIGH"] == 1
    other = (await harness.c.get(f"{CX}/analytics/overview", headers=mock_merchant(ref()))).json()
    assert other["data_available"] is False
    foreign = await harness.c.get(f"{CX}/analytics/overview", params={"store_id": str(s.conn.store_id)}, headers=mock_merchant(ref()))
    assert foreign.status_code == 404
