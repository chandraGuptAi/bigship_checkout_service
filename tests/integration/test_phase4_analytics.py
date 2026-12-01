"""Phase 4I: analytics are computed from persisted data only, filtered by store and date, and isolated per merchant.

Real PostgreSQL (runtime role, RLS) and Redis. Every number asserted here is derived from rows the test itself created.
"""

from __future__ import annotations

import secrets
import uuid
from datetime import UTC, datetime, timedelta

from tests.integration.phase2 import V1, Harness, mock_merchant
from tests.integration.phase4 import FIXABLE_ADDRESS, GOOD_ADDRESS, WEAK_ADDRESS, make_ai_store, postal_fixture

__all__ = ["postal_fixture"]
AN = f"{V1}/address-intelligence/analytics"


def ref() -> str:
    return f"AN{uuid.uuid4().hex[:8].upper()}"


async def overview(h: Harness, merchant_ref: str, **params: object):  # type: ignore[no-untyped-def]
    return await h.c.get(f"{AN}/overview", params=params, headers=mock_merchant(merchant_ref))


async def test_empty_merchant_reports_no_data_not_zero_rates(harness: Harness, postal_fixture) -> None:  # type: ignore[no-untyped-def]
    r = ref()
    await make_ai_store(harness, r)
    res = await overview(harness, r)
    assert res.status_code == 200
    b = res.json()
    assert b["data_available"] is False and b["assessments"]["total"] == 0 and b["assessments"]["average_quality_score"] is None
    assert b["orders"]["share_not_high_quality"] is None and b["orders"]["average_quality_score"] is None
    assert b["reviews"]["resolution_rate"] is None and b["reviews"]["median_hours_to_resolve"] is None
    assert b["suggestions"]["acceptance_rate"] is None and b["common_reasons"] == []
    daily = await harness.c.get(f"{AN}/daily", headers=mock_merchant(r))
    assert daily.status_code == 200 and daily.json()["days"] == []


async def test_figures_match_the_rows_the_test_created(harness: Harness, postal_fixture) -> None:  # type: ignore[no-untyped-def]
    r = ref()
    s = await make_ai_store(harness, r)
    scores: list[int] = []

    async def score(address: dict[str, object], **extra: object) -> dict[str, object]:
        res = await s.post("/score", {"address": address, **extra})
        assert res.status_code == 201, res.text
        scores.append(res.json()["quality_score"])
        return res.json()

    await score(GOOD_ADDRESS)
    await score(WEAK_ADDRESS)
    fixable = await score(FIXABLE_ADDRESS, checkout_session=secrets.token_urlsafe(24))
    assert (await s.post(f"/assessments/{fixable['assessment_id']}/suggestion-outcome", {"outcome": "accepted"})).status_code == 200
    fixable2 = await score(FIXABLE_ADDRESS, checkout_session=secrets.token_urlsafe(24))
    assert (await s.post(f"/assessments/{fixable2['assessment_id']}/suggestion-outcome", {"outcome": "dismissed"})).status_code == 200
    o1 = (await s.order(WEAK_ADDRESS, "wc-an-1")).json()
    o2 = (await s.order(GOOD_ADDRESS, "wc-an-2")).json()
    scores += [o1["quality_score"], o2["quality_score"]]
    assert o1["review_id"] and not o2["review_id"]
    assert (await s.post(f"/reviews/{o1['review_id']}/actions", {"action": "confirm"})).status_code == 200
    assert (await s.post(f"/reviews/{o1['review_id']}/actions", {"action": "resolve"})).status_code == 200
    o3 = (await s.order(WEAK_ADDRESS, "wc-an-3")).json()
    assert (await s.post(f"/reviews/{o3['review_id']}/actions", {"action": "cancel"})).status_code == 200
    o4 = (await s.order(WEAK_ADDRESS, "wc-an-4")).json()
    scores.append(o4["quality_score"])
    scores.append(o3["quality_score"])

    b = (await overview(harness, r)).json()
    a = b["assessments"]
    assert b["data_available"] is True and a["total"] == 8 and sum(a["by_status"].values()) == 8
    assert a["by_source"] == {"api": 2, "checkout": 2, "order": 4}
    assert a["average_quality_score"] == round(sum(scores) / len(scores), 1)
    # GOOD (api, order) + FIXABLE (2 checkouts, score 89) are HIGH_QUALITY; WEAK (api + 3 orders) needs attention.
    assert a["by_status"]["HIGH_QUALITY"] == 4 and a["by_status"]["NEEDS_ATTENTION"] == 4
    o = b["orders"]
    assert o["assessed"] == 4 and sum(o["by_status"].values()) == 4 and o["by_status"]["HIGH_QUALITY"] == 1
    assert o["share_not_high_quality"] == 0.75
    codes = {x["code"]: x for x in b["common_reasons"]}
    assert "HOUSE_IDENTIFIER_MISSING" in codes and codes["HOUSE_IDENTIFIER_MISSING"]["assessments"] == 4
    assert all(x["status"] in ("INVALID", "MISSING_INFORMATION", "AMBIGUOUS") for x in b["common_reasons"])
    assert b["common_reasons"] == sorted(b["common_reasons"], key=lambda x: (-x["assessments"], x["code"]))
    rv = b["reviews"]
    assert rv["opened"] == 3 and rv["resolved"] == 1 and rv["cancelled"] == 1 and rv["open"] == 1
    assert rv["by_state"]["RESOLVED"] == 1 and rv["by_state"]["CANCELLED"] == 1 and rv["by_state"]["PENDING_REVIEW"] == 1
    assert rv["resolution_rate"] == 0.5  # resolved / (opened - cancelled)
    assert rv["median_hours_to_resolve"] is not None and rv["median_hours_to_resolve"] >= 0
    sg = b["suggestions"]
    assert sg["assessments_with_suggestions"] == 2 and sg["outcomes_recorded"] == 2 and sg["accepted"] == 1 and sg["dismissed"] == 1
    assert sg["acceptance_rate"] == 0.5 and sg["full_acceptance_rate"] == 0.5
    u = b["usage"]["in_range"]
    assert u == {"checkout_assessment": 2, "order_assessment": 4, "api_assessment": 2}
    cur = b["usage"]["current_period"]["sandbox"]["order_assessment"]
    assert cur["used"] == 4 and cur["quota"] is None
    ref_kinds = b["reference_data"]
    assert ref_kinds["used_test_data"] == 8 and ref_kinds["without_reference"] == 0
    assert "delivery" in b["note"] and not any(k in b for k in ("rto", "rto_reduction", "revenue", "delivery_rate"))

    daily = (await harness.c.get(f"{AN}/daily", headers=mock_merchant(r))).json()
    assert len(daily["days"]) == 1 and daily["days"][0]["total"] == 8 and daily["days"][0]["average_quality_score"] == a["average_quality_score"]
    assert daily["days"][0]["date"] == datetime.now(UTC).date().isoformat()


async def test_store_and_date_filters(harness: Harness, postal_fixture) -> None:  # type: ignore[no-untyped-def]
    r = ref()
    s1 = await make_ai_store(harness, r)
    s2 = await make_ai_store(harness, r)  # a second store of the same merchant
    assert s1.conn.store_id != s2.conn.store_id
    for _ in range(3):
        assert (await s1.post("/score", {"address": WEAK_ADDRESS})).status_code == 201
    assert (await s2.post("/score", {"address": GOOD_ADDRESS})).status_code == 201
    assert (await overview(harness, r)).json()["assessments"]["total"] == 4
    one = (await overview(harness, r, store_id=s1.conn.store_id)).json()
    two = (await overview(harness, r, store_id=s2.conn.store_id)).json()
    assert one["assessments"]["total"] == 3 and one["assessments"]["by_status"]["HIGH_QUALITY"] == 0 and one["filters"]["store_id"] == s1.conn.store_id
    assert two["assessments"]["total"] == 1 and two["assessments"]["by_status"]["HIGH_QUALITY"] == 1
    assert one["usage"]["in_range"]["api_assessment"] == 3 and two["usage"]["in_range"]["api_assessment"] == 1

    now = datetime.now(UTC)
    future = await overview(harness, r, **{"from": (now + timedelta(days=1)).isoformat(), "to": (now + timedelta(days=2)).isoformat()})
    assert future.json()["data_available"] is False and future.json()["assessments"]["total"] == 0
    past = await overview(harness, r, **{"from": (now - timedelta(days=10)).isoformat(), "to": (now - timedelta(days=5)).isoformat()})
    assert past.json()["assessments"]["total"] == 0
    today = await overview(harness, r, **{"from": (now - timedelta(hours=1)).isoformat(), "to": (now + timedelta(hours=1)).isoformat()})
    assert today.json()["assessments"]["total"] == 4
    assert (await overview(harness, r, **{"from": now.isoformat(), "to": (now - timedelta(days=1)).isoformat()})).status_code == 422
    assert (await overview(harness, r, **{"from": (now - timedelta(days=400)).isoformat(), "to": now.isoformat()})).status_code == 422
    assert (await overview(harness, r, top_reasons=0)).status_code == 422


async def test_analytics_never_expose_another_merchant(harness: Harness, postal_fixture) -> None:  # type: ignore[no-untyped-def]
    ra, rb = ref(), ref()
    a = await make_ai_store(harness, ra)
    b = await make_ai_store(harness, rb)
    for _ in range(2):
        assert (await a.post("/score", {"address": WEAK_ADDRESS})).status_code == 201
    assert (await a.order(WEAK_ADDRESS)).status_code == 201
    other = (await overview(harness, rb)).json()
    assert other["data_available"] is False and other["assessments"]["total"] == 0 and other["reviews"]["opened"] == 0
    assert other["usage"]["in_range"] == {"checkout_assessment": 0, "order_assessment": 0, "api_assessment": 0}
    assert (await overview(harness, rb, store_id=a.conn.store_id)).status_code == 404
    assert (await harness.c.get(f"{AN}/daily", params={"store_id": a.conn.store_id}, headers=mock_merchant(rb))).status_code == 404
    assert (await overview(harness, ra)).json()["assessments"]["total"] == 3
    # Credentials: analytics are merchant-facing; a store credential and no credential are refused.
    assert (await harness.c.get(f"{AN}/overview", headers=b.headers)).status_code in (401, 403)
    assert (await harness.c.get(f"{AN}/overview")).status_code == 401


async def test_analytics_contain_no_customer_text(harness: Harness, postal_fixture) -> None:  # type: ignore[no-untyped-def]
    r = ref()
    s = await make_ai_store(harness, r)
    assert (await s.post("/score", {"address": {**WEAK_ADDRESS, "line1": "Zzyzx Unique Marker Lane 77"}})).status_code == 201
    assert (await s.order({**WEAK_ADDRESS, "line1": "Qwertyuiop Unique Marker Road 88"}, "wc-an-leak")).status_code == 201
    text = (await overview(harness, r)).text + (await harness.c.get(f"{AN}/daily", headers=mock_merchant(r))).text
    assert "Marker" not in text and "Zzyzx" not in text and "Qwertyuiop" not in text and "Pune" not in text
