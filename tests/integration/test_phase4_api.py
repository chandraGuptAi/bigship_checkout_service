"""Phase 4G: Address Intelligence APIs end to end through the ASGI app.

Real PostgreSQL (runtime role, RLS) and Redis. Mocked: VaaS (merchant login, subscriptions). Postal data: the
SYNTHETIC fixture. All addresses are synthetic.
"""

from __future__ import annotations

import secrets
import uuid

from tests.integration.phase2 import V1, Harness, mock_merchant
from tests.integration.phase4 import (
    FIXABLE_ADDRESS,
    GOOD_ADDRESS,
    WEAK_ADDRESS,
    AiStore,
    make_ai_store,
    postal_fixture,
)

__all__ = ["postal_fixture"]


def ref(prefix: str = "AI") -> str:
    return f"{prefix}{uuid.uuid4().hex[:8].upper()}"


def cs() -> str:
    return secrets.token_urlsafe(24)


async def usage(store: AiStore, metric: str) -> int:
    r = await store.h.c.get(f"{V1}/stores/{store.conn.store_id}/usage", headers=store.headers)
    assert r.status_code == 200, r.text
    return int(r.json()["products"].get("ADDRESS_INTELLIGENCE", {}).get("sandbox", {}).get(metric, {}).get("merchant_used", 0))


# ------------------------------------------------------------------------------------------------ checkout / API


async def test_score_contract_replay_and_checkout_metering(harness: Harness, postal_fixture) -> None:  # type: ignore[no-untyped-def]
    s = await make_ai_store(harness, ref())
    session = cs()
    r = await s.post("/score", {"address": FIXABLE_ADDRESS, "checkout_session": session})
    assert r.status_code == 201, r.text
    b = r.json()
    assert b["source"] == "checkout" and b["rule_version"] == b["ruleset_version"] == "1.0.0"
    assert b["reference_is_test_data"] is True and b["deliverability_guaranteed"] is False and b["provider"]["status"] == "not_configured"
    assert {x["field"] for x in b["suggestions"]} == {"city", "state", "pincode"}
    assert all(x["requires_customer_confirmation"] for x in b["suggestions"]) and b["snapshot_retained"] is False
    again = await s.post("/score", {"address": FIXABLE_ADDRESS, "checkout_session": session})
    assert again.status_code == 200 and again.json()["replayed"] is True and again.json()["assessment_id"] == b["assessment_id"]
    changed = await s.post("/score", {"address": GOOD_ADDRESS, "checkout_session": session})
    assert changed.status_code == 201 and changed.json()["quality_status"] == "HIGH_QUALITY"
    assert await usage(s, "checkout_assessment") == 1  # one checkout, however many edits


async def test_verify_normalize_suggest_contracts(harness: Harness, postal_fixture) -> None:  # type: ignore[no-untyped-def]
    s = await make_ai_store(harness, ref())
    v = await s.post("/verify", {"address": WEAK_ADDRESS})
    assert v.status_code == 200 and "quality_score" not in v.json()
    assert v.json()["quality_status"] == "NEEDS_ATTENTION" and {r["code"] for r in v.json()["reasons"]} >= {"HOUSE_IDENTIFIER_MISSING"}
    n = await s.post("/normalize", {"address": FIXABLE_ADDRESS})
    assert n.status_code == 200 and n.json()["normalized"]["pincode"] == "400050" and "pincode" in n.json()["changed_fields"]
    sg = await s.post("/suggest", {"address": GOOD_ADDRESS})
    assert sg.status_code == 200 and sg.json()["suggestions"] == []  # no evidence -> nothing invented
    sg2 = await s.post("/suggest", {"address": FIXABLE_ADDRESS})
    assert {x["field"] for x in sg2.json()["suggestions"]} == {"city", "state", "pincode"}
    assert await usage(s, "api_assessment") == 4


async def test_api_idempotency_key(harness: Harness, postal_fixture) -> None:  # type: ignore[no-untyped-def]
    s = await make_ai_store(harness, ref())
    a = await s.post("/score", {"address": WEAK_ADDRESS}, **{"Idempotency-Key": "score-key-0001"})
    b = await s.post("/score", {"address": WEAK_ADDRESS}, **{"Idempotency-Key": "score-key-0001"})
    c = await s.post("/score", {"address": GOOD_ADDRESS}, **{"Idempotency-Key": "score-key-0001"})
    assert a.status_code == 201 and b.status_code == 200 and b.json()["assessment_id"] == a.json()["assessment_id"]
    assert c.status_code == 409 and c.json()["error"]["code"] == "idempotency_key_reused"
    assert await usage(s, "api_assessment") == 1


async def test_validation_errors_do_not_echo_input(harness: Harness, postal_fixture) -> None:  # type: ignore[no-untyped-def]
    s = await make_ai_store(harness, ref())
    secret = "Flat 99 Hidden Lane " + "x" * 300
    r = await s.post("/score", {"address": {**GOOD_ADDRESS, "line1": secret}})
    assert r.status_code == 422 and r.json()["error"]["code"] == "validation_failed" and "Hidden Lane" not in r.text
    r2 = await s.post("/score", {"address": GOOD_ADDRESS, "unexpected": True})
    assert r2.status_code == 422


# ------------------------------------------------------------------------------------------------ orders, reviews


async def test_order_assessment_opens_review_once_and_merchant_workflow(harness: Harness, postal_fixture) -> None:  # type: ignore[no-untyped-def]
    s = await make_ai_store(harness, ref())
    order = f"wc-{uuid.uuid4().hex[:6]}"
    r1 = await s.order(WEAK_ADDRESS, order)
    assert r1.status_code == 201 and r1.json()["review_id"] and r1.json()["snapshot_retained"] is True
    r2 = await s.order(WEAK_ADDRESS, order)
    assert r2.status_code == 200 and r2.json()["replayed"] and r2.json()["review_id"] == r1.json()["review_id"]
    good = await s.order(GOOD_ADDRESS)
    assert good.status_code == 201 and good.json()["review_id"] is None and good.json()["quality_status"] == "HIGH_QUALITY"
    assert await usage(s, "order_assessment") == 2

    view = await s.get(f"/orders/{order}")
    assert view.status_code == 200 and view.json()["review"]["state"] == "PENDING_REVIEW" and view.json()["stale"] is False
    assert view.json()["review"]["history"][0]["action"] == "open"
    rid = r1.json()["review_id"]

    lst = await s.get("/reviews", as_merchant=True, state="open", store_id=s.conn.store_id)
    assert lst.status_code == 200 and [i["review_id"] for i in lst.json()["items"]] == [rid]
    detail = await s.get(f"/reviews/{rid}", as_merchant=True)
    assert detail.status_code == 200 and detail.headers["etag"] == 'W/"rv-1"' and detail.json()["address"]["city"] == "Pune"
    assert "override" in detail.json()["allowed_actions"]  # mock merchant users are owners

    act = lambda body, **h: harness.c.post(f"{V1}/address-intelligence/reviews/{rid}/actions", json=body,  # noqa: E731
                                           headers={**s.merchant, **h})
    stale = await act({"action": "confirm"}, **{"If-Match": 'W/"rv-9"'})
    assert stale.status_code == 412
    ok = await act({"action": "request_improvement", "note": "Need flat number"}, **{"If-Match": 'W/"rv-1"', "Idempotency-Key": "rv-act-0001"})
    assert ok.status_code == 200 and ok.json()["notification_status"] == "not_sent" and ok.json()["review"]["version"] == 2
    replay = await act({"action": "request_improvement", "note": "Need flat number"}, **{"Idempotency-Key": "rv-act-0001"})
    assert replay.status_code == 200 and replay.json()["replayed"] is True and replay.json()["action_id"] == ok.json()["action_id"]
    corr = await act({"action": "record_correction", "customer_confirmed": True, "corrected_address": GOOD_ADDRESS})
    assert corr.status_code == 200 and corr.json()["review"]["state"] == "CORRECTED" and corr.json()["new_assessment_id"]
    assert corr.json()["review"]["current_quality_status"] == "HIGH_QUALITY"
    close = await act({"action": "close"})
    assert close.status_code == 200 and close.json()["review"]["state"] == "RESOLVED" and close.json()["review"]["allowed_actions"] == []
    again = await act({"action": "confirm"})
    assert again.status_code == 409 and again.json()["error"]["code"] == "invalid_state_transition"
    hist = (await s.get(f"/reviews/{rid}")).json()["history"]
    assert [h["action"] for h in hist] == ["open", "request_improvement", "record_correction", "resolve"]


async def test_store_may_act_but_never_override(harness: Harness, postal_fixture) -> None:  # type: ignore[no-untyped-def]
    s = await make_ai_store(harness, ref())
    rid = (await s.order()).json()["review_id"]
    detail = await s.get(f"/reviews/{rid}")
    assert "override" not in detail.json()["allowed_actions"]
    r = await s.post(f"/reviews/{rid}/actions", {"action": "override", "reason": "store tries to override"})
    assert r.status_code == 403 and r.json()["error"]["code"] == "role_required"
    staff = await harness.c.post(f"{V1}/address-intelligence/reviews/{rid}/actions", json={"action": "override", "reason": "staff tries override"},
                                 headers=mock_merchant(s.ref, "staff"))
    assert staff.status_code == 403
    owner = await harness.c.post(f"{V1}/address-intelligence/reviews/{rid}/actions", json={"action": "override", "reason": "Verified by phone call"},
                                 headers=s.merchant)
    assert owner.status_code == 200 and owner.json()["review"]["overridden"] is True
    ok = await s.post(f"/reviews/{(await s.order()).json()['review_id']}/actions", {"action": "confirm"})
    assert ok.status_code == 200 and ok.json()["review"]["state"] == "CONFIRMED"


async def test_suggestion_outcome_endpoint(harness: Harness, postal_fixture) -> None:  # type: ignore[no-untyped-def]
    s = await make_ai_store(harness, ref())
    aid = (await s.post("/score", {"address": FIXABLE_ADDRESS, "checkout_session": cs()})).json()["assessment_id"]
    r = await s.post(f"/assessments/{aid}/suggestion-outcome", {"outcome": "accepted"})
    assert r.status_code == 200 and r.json()["suggestion_outcome"] == "accepted"
    assert (await s.post(f"/assessments/{aid}/suggestion-outcome", {"outcome": "dismissed"})).status_code == 409


async def test_assessment_listing_filters_and_pagination(harness: Harness, postal_fixture) -> None:  # type: ignore[no-untyped-def]
    s = await make_ai_store(harness, ref())
    for addr in (GOOD_ADDRESS, WEAK_ADDRESS, WEAK_ADDRESS):
        assert (await s.post("/score", {"address": addr})).status_code == 201
    page1 = await s.get("/assessments", limit=2)
    assert page1.status_code == 200 and len(page1.json()["items"]) == 2 and page1.json()["next_cursor"]
    page2 = await s.get("/assessments", limit=2, cursor=page1.json()["next_cursor"])
    assert len(page2.json()["items"]) == 1 and page2.json()["next_cursor"] is None
    weak = await s.get("/assessments", as_merchant=True, quality_status="NEEDS_ATTENTION", store_id=s.conn.store_id)
    assert len(weak.json()["items"]) == 2
    one = await s.get(f"/assessments/{weak.json()['items'][0]['assessment_id']}", as_merchant=True)
    assert one.status_code == 200 and one.json()["reasons"]


async def test_seller_sees_order_address_in_listing_store_does_not(harness: Harness, postal_fixture) -> None:  # type: ignore[no-untyped-def]
    s = await make_ai_store(harness, ref())
    assert (await s.order(GOOD_ADDRESS)).status_code == 201
    assert (await s.post("/score", {"address": WEAK_ADDRESS})).status_code == 201  # API check: address is not kept
    seller = (await s.get("/assessments", as_merchant=True)).json()["items"]
    by_source = {x["source"]: x for x in seller}
    assert by_source["order"]["address"]["line1"] == GOOD_ADDRESS["line1"] and by_source["order"]["address"]["pincode"] == "400050"
    assert by_source["api"]["address"] is None
    store_view = (await s.get("/assessments")).json()["items"]
    assert all(x["address"] is None for x in store_view)  # the plugin's store token never gets addresses back


async def test_status_reports_reference_and_disabled_providers(harness: Harness, postal_fixture) -> None:  # type: ignore[no-untyped-def]
    s = await make_ai_store(harness, ref())
    st = await s.get("/status")
    assert st.status_code == 200
    b = st.json()
    assert b["advisory_only"] is True and b["external_evidence_enabled"] is False and b["providers"] == []
    assert b["reference_available"] is True and b["reference_is_test_data"] is True and b["production_reference_available"] is False


# ------------------------------------------------------------------------------------------------ entitlement


async def test_address_intelligence_and_address_fill_are_independent(harness: Harness, postal_fixture) -> None:  # type: ignore[no-untyped-def]
    ai_only = await make_ai_store(harness, ref("AIONLY"))
    assert (await ai_only.post("/score", {"address": GOOD_ADDRESS})).status_code == 201
    af = await harness.c.post(f"{V1}/address-fill/assist", json={"address": GOOD_ADDRESS}, headers=ai_only.headers)
    assert af.status_code == 403 and af.json()["error"]["code"] == "entitlement_required"

    af_only = await make_ai_store(harness, ref("AFONLY"), products=("ADDRESS_FILL",))
    assert (await harness.c.post(f"{V1}/address-fill/assist", json={"address": GOOD_ADDRESS}, headers=af_only.headers)).status_code == 200
    denied = await af_only.post("/score", {"address": GOOD_ADDRESS})
    assert denied.status_code == 403 and denied.json()["error"]["code"] == "entitlement_required"
    assert denied.json()["error"]["details"][0]["issue"] == "not_purchased" and denied.json()["error"]["fallback"] is True

    both = await make_ai_store(harness, ref("BOTH"), products=("ADDRESS_FILL", "ADDRESS_INTELLIGENCE"))
    assert (await both.post("/score", {"address": GOOD_ADDRESS})).status_code == 201
    assert (await harness.c.post(f"{V1}/address-fill/assist", json={"address": GOOD_ADDRESS}, headers=both.headers)).status_code == 200


async def test_module_switches_and_settings(harness: Harness, postal_fixture) -> None:  # type: ignore[no-untyped-def]
    s = await make_ai_store(harness, ref(), checkout_assistance=False, order_review=False)
    r = await s.post("/score", {"address": GOOD_ADDRESS, "checkout_session": cs()})
    assert r.status_code == 403 and r.json()["error"]["code"] == "feature_disabled"
    assert (await s.post("/score", {"address": GOOD_ADDRESS})).status_code == 201  # plain API use is not checkout assistance
    assert (await s.order()).json()["error"]["code"] == "feature_disabled"
    bad = await s.configure(block_checkout_on_low_quality=True)
    assert bad.status_code == 422  # strict enforcement cannot be switched on
    assert (await s.configure(enabled=False)).status_code == 200
    off = await s.post("/score", {"address": GOOD_ADDRESS})
    assert off.status_code == 403 and off.json()["error"]["details"][0]["issue"] == "disabled_by_merchant"


async def test_no_review_when_flagging_is_off(harness: Harness, postal_fixture) -> None:  # type: ignore[no-untyped-def]
    s = await make_ai_store(harness, ref(), flag_low_quality_addresses=False)
    r = await s.order(WEAK_ADDRESS)
    assert r.status_code == 201 and r.json()["review_id"] is None and r.json()["quality_status"] == "NEEDS_ATTENTION"


async def test_subscription_expiry_is_enforced(harness: Harness, postal_fixture) -> None:  # type: ignore[no-untyped-def]
    s = await make_ai_store(harness, ref())
    rid = (await s.order()).json()["review_id"]
    assert (await harness.mock_vaas_subscription(s.ref, "ADDRESS_INTELLIGENCE", status="expired")).status_code == 200
    r = await s.post("/score", {"address": GOOD_ADDRESS})
    assert r.status_code == 403 and r.json()["error"]["details"][0]["issue"] == "subscription_expired"
    assert (await s.get(f"/reviews/{rid}")).status_code == 403  # the connector loses access with the licence
    act = await harness.c.post(f"{V1}/address-intelligence/reviews/{rid}/actions", json={"action": "confirm"}, headers=s.merchant)
    assert act.status_code == 403
    assert (await s.get(f"/reviews/{rid}", as_merchant=True)).status_code == 200  # the merchant can still read its own history


async def test_quota_is_atomic_and_replays_are_free(harness: Harness, postal_fixture) -> None:  # type: ignore[no-untyped-def]
    s = await make_ai_store(harness, ref(), quota={"api_assessment": 2})
    assert (await s.post("/verify", {"address": GOOD_ADDRESS}, **{"Idempotency-Key": "quota-key-01"})).status_code == 200
    assert (await s.post("/verify", {"address": GOOD_ADDRESS}, **{"Idempotency-Key": "quota-key-01"})).status_code == 200  # replay
    assert (await s.post("/verify", {"address": GOOD_ADDRESS})).status_code == 200
    third = await s.post("/verify", {"address": GOOD_ADDRESS})
    assert third.status_code == 403 and third.json()["error"]["code"] == "quota_exceeded" and third.json()["error"]["fallback"] is True
    assert await usage(s, "api_assessment") == 2


# ------------------------------------------------------------------------------------------------ authorization


async def test_cross_merchant_and_cross_store_access(harness: Harness, postal_fixture) -> None:  # type: ignore[no-untyped-def]
    a = await make_ai_store(harness, ref("A"))
    b = await make_ai_store(harness, ref("B"))
    order = await a.order()
    aid, rid = order.json()["assessment_id"], order.json()["review_id"]
    for path in (f"/assessments/{aid}", f"/reviews/{rid}"):
        assert (await b.get(path)).status_code == 404  # other merchant's store credential
        assert (await b.get(path, as_merchant=True)).status_code == 404  # other merchant's user
    assert (await b.post(f"/reviews/{rid}/actions", {"action": "confirm"})).status_code == 404
    assert (await b.post(f"/assessments/{aid}/suggestion-outcome", {"outcome": "accepted"})).status_code == 404
    assert (await b.get("/assessments", as_merchant=True, store_id=a.conn.store_id)).status_code == 404
    assert (await b.get("/reviews", as_merchant=True)).json()["items"] == []
    # Same merchant, second store: the store credential cannot reach the first store's data.
    a2_conn = await harness.connect(a.ref)
    a2 = AiStore(harness, a.ref, a2_conn)
    assert (await harness.c.get(f"{V1}/address-intelligence/assessments/{aid}", headers=a2.headers)).status_code in (403, 404)
    assert (await harness.c.get(f"{V1}/address-intelligence/reviews", params={"store_id": a.conn.store_id}, headers=a2.headers)).status_code == 404
    # No credential at all.
    assert (await harness.c.post(f"{V1}/address-intelligence/score", json={"address": GOOD_ADDRESS})).status_code == 401
    assert (await harness.c.get(f"{V1}/address-intelligence/reviews")).status_code == 401
