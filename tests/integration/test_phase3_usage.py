"""Phase 3F: usage metering, idempotency, atomic quota enforcement, aggregation, subscription enforcement.

Real PostgreSQL (restricted runtime role, RLS) and Redis. MOCKED: VaaS (quotas come from mock subscription events)
and the OTP provider. No prices or charging rules exist anywhere in this code (Q12).
"""

from __future__ import annotations

import asyncio
import uuid

from sqlalchemy import text

from app.core.database import tenant_scope
from app.core.principals import StorePrincipal
from app.modules.entitlement.usage import UsageMeter, count_counter_drift, period_key
from tests.integration.phase2 import V1, Harness, mock_merchant
from tests.integration.phase3 import checkout_session, make_af_store, synthetic_phone


def addr() -> dict[str, str]:
    return {"first_name": "Ravi", "line1": "House 7, Rose Lane", "city": "Pune", "state": "MH", "pincode": "411001"}


async def _principal(h: Harness, store_id: str) -> StorePrincipal:
    async with h.container.session_factory() as s:
        await s.execute(text("SELECT set_config('app.tenant_bypass','on',true)"))
        mid = (await s.execute(text("SELECT merchant_id FROM stores WHERE id = :s"), {"s": uuid.UUID(store_id)})).scalar()
    return StorePrincipal(store_id=uuid.UUID(store_id), merchant_id=mid, installation_id=uuid.uuid4(), family_id=uuid.uuid4(),
                          environment="sandbox", scopes=frozenset(), jti="t")


async def test_records_are_idempotent(harness: Harness) -> None:
    store = await make_af_store(harness, "USI" + uuid.uuid4().hex[:6].upper())
    p = await _principal(harness, store.conn.store_id)
    key = f"test:{uuid.uuid4()}"
    async with harness.container.session_factory() as s, s.begin():
        await tenant_scope(s, p.merchant_id)
        first = await UsageMeter(s).record(p, product="ADDRESS_FILL", metric="otp_send", idempotency_key=key)
        second = await UsageMeter(s).record(p, product="ADDRESS_FILL", metric="otp_send", idempotency_key=key)
    assert first.recorded is True and first.used == 1 and second.recorded is False


async def test_otp_quota_is_enforced_before_delivery(harness: Harness) -> None:
    store = await make_af_store(harness, "USQ" + uuid.uuid4().hex[:6].upper(), quota={"otp_send": 3})
    for _ in range(3):
        assert (await store.otp_send(synthetic_phone(), checkout_session())).status_code == 202
    phone = synthetic_phone()
    r = await store.otp_send(phone, checkout_session())
    assert r.status_code == 403 and r.json()["error"]["code"] == "quota_exceeded" and r.json()["error"]["fallback"] is True
    assert await harness.container.otp_sender.read_inbox(phone) is None  # nothing was sent
    usage = (await harness.c.get(f"{V1}/stores/{store.conn.store_id}/usage", headers=store.headers)).json()
    otp = usage["products"]["ADDRESS_FILL"]["sandbox"]["otp_send"]
    assert otp["merchant_used"] == 3 and otp["quota"] == 3 and otp["remaining"] == 0  # the rejected send left no record


async def test_quota_is_atomic_under_concurrency(harness: Harness) -> None:
    store = await make_af_store(harness, "USC" + uuid.uuid4().hex[:6].upper(), quota={"address_retrieval": 5})
    token, _ = await store.login()
    addr_id = (await harness.c.post(f"{V1}/address-fill/addresses", headers=store.with_customer(token),
                                    json={"address": addr(), "consent": {"address_save": True, "notice_version": "2026-11-v1"}})).json()["address"]["id"]

    async def select_once() -> int:
        r = await harness.c.post(f"{V1}/address-fill/addresses/{addr_id}/select", json={"checkout_session": checkout_session()},
                                 headers=store.with_customer(token))
        return r.status_code

    results = await asyncio.gather(*(select_once() for _ in range(20)))
    assert results.count(200) == 5 and results.count(403) == 15


async def test_retrieval_and_confirmation_count_once_per_checkout(harness: Harness) -> None:
    store = await make_af_store(harness, "USO" + uuid.uuid4().hex[:6].upper())
    token, _ = await store.login()
    addr_id = (await harness.c.post(f"{V1}/address-fill/addresses", headers=store.with_customer(token),
                                    json={"address": addr(), "consent": {"address_save": True, "notice_version": "2026-11-v1"}})).json()["address"]["id"]
    cs = checkout_session()
    for _ in range(3):  # the shopper re-picks the same address in one checkout
        assert (await harness.c.post(f"{V1}/address-fill/addresses/{addr_id}/select", json={"checkout_session": cs},
                                     headers=store.with_customer(token))).status_code == 200
    for _ in range(2):
        await harness.c.post(f"{V1}/address-fill/confirm", headers=store.with_customer(token),
                             json={"checkout_session": cs, "source": "saved", "address_id": addr_id, "address": addr()})
    m = (await harness.c.get(f"{V1}/stores/{store.conn.store_id}/usage", headers=store.headers)).json()["products"]["ADDRESS_FILL"]["sandbox"]
    assert m["address_retrieval"]["merchant_used"] == 1 and m["address_confirmation"]["merchant_used"] == 1
    assert m["customer_login"]["merchant_used"] == 1 and m["otp_send"]["merchant_used"] == 1
    assert m["otp_send"]["quota"] is None  # no quota in the subscription: recorded, not limited


async def test_merchant_and_store_aggregation_and_isolation(harness: Harness) -> None:
    ref = "USA" + uuid.uuid4().hex[:6].upper()
    a = await make_af_store(harness, ref)
    b = await make_af_store(harness, ref)
    await a.otp_send(synthetic_phone(), checkout_session())
    await a.otp_send(synthetic_phone(), checkout_session())
    await b.otp_send(synthetic_phone(), checkout_session())
    total = (await harness.c.get(f"{V1}/usage", headers=mock_merchant(ref))).json()
    otp = total["products"]["ADDRESS_FILL"]["sandbox"]["otp_send"]
    assert otp["merchant_used"] == 3 and otp["stores"] == {a.conn.store_id: 2, b.conn.store_id: 1}
    assert total["period"] == period_key() and "Prices" in total["billing_note"]
    only_a = (await harness.c.get(f"{V1}/stores/{a.conn.store_id}/usage", headers=a.headers)).json()
    assert only_a["products"]["ADDRESS_FILL"]["sandbox"]["otp_send"]["stores"] == {a.conn.store_id: 2}
    # A store credential cannot read another store; another merchant cannot read this one.
    assert (await harness.c.get(f"{V1}/stores/{b.conn.store_id}/usage", headers=a.headers)).status_code == 404
    assert (await harness.c.get(f"{V1}/stores/{a.conn.store_id}/usage", headers=mock_merchant("OTHER" + ref))).status_code == 404
    assert (await harness.c.get(f"{V1}/usage", params={"period": "2026-13"}, headers=mock_merchant(ref))).status_code == 422
    p = await _principal(harness, a.conn.store_id)
    async with harness.container.session_factory() as s, s.begin():
        await tenant_scope(s, p.merchant_id)
        assert await count_counter_drift(s, p.merchant_id, period_key()) == 0


async def test_subscription_expiry_stops_address_fill(harness: Harness) -> None:
    ref = "USX" + uuid.uuid4().hex[:6].upper()
    store = await make_af_store(harness, ref)
    token, _ = await store.login()
    await harness.mock_vaas_subscription(ref, "ADDRESS_FILL", status="expired")
    for r in (
        await store.otp_send(synthetic_phone(), checkout_session()),
        await harness.c.get(f"{V1}/address-fill/addresses", headers=store.with_customer(token)),
        await harness.c.get(f"{V1}/customers/session", headers=store.with_customer(token)),
    ):
        assert r.status_code == 403 and r.json()["error"]["code"] == "entitlement_required" and r.json()["error"]["fallback"] is True
    # Usage history stays readable for the merchant after expiry.
    assert (await harness.c.get(f"{V1}/usage", headers=mock_merchant(ref))).status_code == 200
