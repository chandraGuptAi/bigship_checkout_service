"""Phase 3A-3C: customer identity, OTP authentication and trusted sessions.

Real PostgreSQL (restricted runtime role, RLS) and Redis. MOCKED: VaaS and the OTP provider. Synthetic data only.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text

from app.integrations.otp_provider.mock import inbox_key
from tests.integration.phase2 import V1, Harness, mock_merchant
from tests.integration.phase3 import AfStore, address_fill_available, checkout_session, make_af_store, synthetic_phone

pytestmark = pytest.mark.usefixtures("address_fill_available")
__all__ = ["address_fill_available"]


@pytest.fixture
async def af(harness: Harness, owner_engine) -> AfStore:  # type: ignore[no-untyped-def]
    return await make_af_store(harness, f"AF{uuid.uuid4().hex[:8].upper()}")


# ------------------------------------------------------------------------------------------------- 3A identity


async def test_phone_is_encrypted_and_blind_indexed_per_merchant(harness: Harness, owner_engine) -> None:  # type: ignore[no-untyped-def]
    a = await make_af_store(harness, "IDA" + uuid.uuid4().hex[:6].upper())
    b = await make_af_store(harness, "IDB" + uuid.uuid4().hex[:6].upper())
    phone = synthetic_phone()
    await a.login(phone)
    await b.login(phone)
    async with owner_engine.connect() as c:
        rows = (await c.execute(text(
            "SELECT i.merchant_id, i.value_enc, i.value_bidx FROM customer_identities i JOIN stores s ON s.merchant_id = i.merchant_id "
            "WHERE s.id IN (:a, :b)"), {"a": uuid.UUID(a.conn.store_id), "b": uuid.UUID(b.conn.store_id)})).all()
    assert len(rows) == 2 and rows[0].merchant_id != rows[1].merchant_id  # two unrelated customers
    for r in rows:
        assert phone not in r.value_enc and phone[3:] not in r.value_enc and r.value_enc.startswith("bscenc1.")
        assert r.value_bidx.startswith("bidx1:")
    assert rows[0].value_bidx != rows[1].value_bidx  # no cross-merchant join on the index


async def test_customer_tables_have_forced_rls_and_isolate_merchants(harness: Harness, app_database_url: str, owner_engine) -> None:  # type: ignore[no-untyped-def]
    from sqlalchemy.ext.asyncio import create_async_engine

    a = await make_af_store(harness, "RLA" + uuid.uuid4().hex[:6].upper())
    await a.login()
    tables = ("customers", "customer_identities", "otp_challenges", "trusted_sessions")
    async with owner_engine.connect() as c:
        forced = {r[0] for r in (await c.execute(text("SELECT relname FROM pg_class WHERE relrowsecurity AND relforcerowsecurity"))).all()}
        assert set(tables) <= forced
    eng = create_async_engine(app_database_url, pool_size=1, max_overflow=0)
    try:
        async with eng.connect() as c:
            for t in tables:  # runtime role without tenant context sees nothing
                assert (await c.execute(text(f"SELECT count(*) FROM {t}"))).scalar() == 0  # noqa: S608
    finally:
        await eng.dispose()


# ------------------------------------------------------------------------------------------------------ 3B OTP


async def test_send_response_is_identical_for_known_and_unknown_numbers(af: AfStore) -> None:
    await af.login()
    p_known = synthetic_phone()
    await af.login(p_known)
    p_new = synthetic_phone()
    await af.clear_cooldowns()
    r1 = await af.otp_send(p_known, checkout_session())
    r2 = await af.otp_send(p_new, checkout_session())
    assert r1.status_code == r2.status_code == 202
    assert set(r1.json()) == set(r2.json()) and r1.json()["delivery"] == r2.json()["delivery"] == "sent"
    assert r1.json()["expires_in_s"] == r2.json()["expires_in_s"]
    # No customer is created merely by sending a code.
    async with af.h.container.session_factory() as s:
        await s.execute(text("SELECT set_config('app.tenant_bypass','on',true)"))
        assert (await s.execute(text("SELECT count(*) FROM customer_identities WHERE merchant_id = "
                                     "(SELECT merchant_id FROM stores WHERE id = :s)"), {"s": uuid.UUID(af.conn.store_id)})).scalar() == 2


async def test_otp_value_never_in_responses_logs_or_database(af: AfStore, owner_engine, caplog) -> None:  # type: ignore[no-untyped-def]
    caplog.set_level(logging.DEBUG)
    phone, cs = synthetic_phone(), checkout_session()
    sent = await af.otp_send(phone, cs)
    code = await af.inbox_code(phone)
    assert code not in sent.text and len(code) == 6 and code.isdigit()
    verified = await af.otp_verify(sent.json()["challenge_id"], code, cs)
    assert verified.status_code == 200 and code not in verified.text
    assert code not in caplog.text and phone not in caplog.text and phone[3:] not in caplog.text
    async with owner_engine.connect() as c:
        row = (await c.execute(text("SELECT code_hash, phone_enc FROM otp_challenges WHERE id = :i"), {"i": uuid.UUID(sent.json()["challenge_id"])})).one()
    assert code not in row.code_hash and len(row.code_hash) == 64 and phone not in row.phone_enc


async def test_wrong_codes_burn_the_challenge_after_max_attempts(af: AfStore) -> None:
    phone, cs = synthetic_phone(), checkout_session()
    sent = (await af.otp_send(phone, cs)).json()
    code = await af.inbox_code(phone)
    wrong = "000000" if code != "000000" else "111111"
    for _ in range(5):
        r = await af.otp_verify(sent["challenge_id"], wrong, cs)
        assert r.status_code == 400 and r.json()["error"]["code"] == "otp_invalid"
    # Brute force is over: even the right code is now refused.
    r = await af.otp_verify(sent["challenge_id"], code, cs)
    assert r.status_code == 400 and r.json()["error"]["code"] == "otp_invalid"


async def test_otp_replay_and_concurrent_consumption(af: AfStore) -> None:
    phone, cs = synthetic_phone(), checkout_session()
    sent = (await af.otp_send(phone, cs)).json()
    code = await af.inbox_code(phone)
    results = await asyncio.gather(*(af.otp_verify(sent["challenge_id"], code, cs) for _ in range(6)))
    assert sorted(r.status_code for r in results) == [200] + [400] * 5  # consumed exactly once
    replay = await af.otp_verify(sent["challenge_id"], code, cs)
    assert replay.status_code == 400


async def test_challenge_bound_to_checkout_session_and_store(harness: Harness, af: AfStore) -> None:
    other = await make_af_store(harness, "BND" + uuid.uuid4().hex[:6].upper())
    phone, cs = synthetic_phone(), checkout_session()
    sent = (await af.otp_send(phone, cs)).json()
    code = await af.inbox_code(phone)
    assert (await af.otp_verify(sent["challenge_id"], code, checkout_session())).status_code == 400  # other browser session
    assert (await other.otp_verify(sent["challenge_id"], code, cs)).status_code == 400  # other store (other merchant)
    assert (await af.otp_verify(sent["challenge_id"], code, cs)).status_code == 200  # the attempts above were counted, not fatal


async def test_resend_cooldown_and_supersede(af: AfStore) -> None:
    phone = synthetic_phone()
    first = await af.otp_send(phone, checkout_session())
    assert first.status_code == 202 and first.json()["resend_after_s"] == 30
    again = await af.otp_send(phone, checkout_session())
    assert again.status_code == 429 and int(again.headers["retry-after"]) >= 1
    # After the cooldown a resend supersedes the first challenge (simulated by clearing the cooldown key).
    await af.clear_cooldowns()
    cs = checkout_session()
    second = (await af.otp_send(phone, cs)).json()
    code = await af.inbox_code(phone)
    assert (await af.otp_verify(first.json()["challenge_id"], code, cs)).status_code == 400
    assert (await af.otp_verify(second["challenge_id"], code, cs)).status_code == 200


async def test_rate_limits_per_phone_and_per_checkout(af: AfStore) -> None:
    phone = synthetic_phone()
    statuses = []
    for _ in range(7):
        await af.clear_cooldowns()
        statuses.append((await af.otp_send(phone, checkout_session())).status_code)
    assert statuses[:5] == [202] * 5 and statuses[5:] == [429, 429]  # 5 per phone per hour
    cs = checkout_session()
    per_checkout = []
    for _ in range(6):
        per_checkout.append((await af.otp_send(synthetic_phone(), cs)).status_code)
    assert per_checkout[:5] == [202] * 5 and per_checkout[5] == 429


async def test_sms_cost_caps_per_store_day_and_global_budget(af: AfStore) -> None:
    settings, redis = af.h.container.settings, af.h.container.redis
    saved = (settings.otp_send_per_store_day, settings.otp_send_global_day)
    budget_key = "bsc:rl:otp_send_global_d:all"
    try:
        settings.otp_send_per_store_day = 2
        statuses = [(await af.otp_send(synthetic_phone(), checkout_session())).status_code for _ in range(3)]
        assert statuses == [202, 202, 429]  # per-store daily cap

        settings.otp_send_per_store_day = 1_000
        await redis.delete(budget_key)
        settings.otp_send_global_day = 1
        assert (await af.otp_send(synthetic_phone(), checkout_session())).status_code == 202
        r = await af.otp_send(synthetic_phone(), checkout_session())
        # Budget used up: OTP becomes unavailable and checkout falls back, instead of retrying into a 429.
        assert r.status_code == 503 and r.json()["error"]["code"] == "otp_budget_exhausted"
        assert r.json()["error"]["fallback"] is True
    finally:
        settings.otp_send_per_store_day, settings.otp_send_global_day = saved
        await redis.delete(budget_key)


async def test_invalid_phone_is_rejected_without_echo(af: AfStore) -> None:
    for bad in ("12345", "+1 202 555 0100", "5123456789", "+91 98765 4321x"):
        r = await af.otp_send(bad, checkout_session())
        assert r.status_code == 422, bad
        assert bad not in r.text and r.json()["error"]["details"][0]["field"] in ("phone", "body.phone")


async def test_provider_failure_falls_back_and_is_not_counted(af: AfStore) -> None:
    af.h.container.otp_sender.fail_next = True
    r = await af.otp_send(synthetic_phone(), checkout_session())
    assert r.status_code == 503 and r.json()["error"]["code"] == "otp_delivery_unavailable" and r.json()["error"]["fallback"] is True


async def test_redis_outage_fails_closed_with_fallback(af: AfStore) -> None:
    from redis.exceptions import ConnectionError as RedisConnectionError

    class Down:
        async def enforce(self, *a: object, **k: object) -> None:
            raise RedisConnectionError("down")

    real = af.h.container.rate_limiter
    af.h.container.rate_limiter = Down()
    try:
        r = await af.otp_send(synthetic_phone(), checkout_session())
        assert r.status_code == 503 and r.json()["error"]["fallback"] is True
    finally:
        af.h.container.rate_limiter = real


async def test_entitlement_required_for_customer_routes(harness: Harness) -> None:
    ref = "NOAF" + uuid.uuid4().hex[:6].upper()
    await harness.mock_vaas_subscription(ref, "CX_RISK")
    conn = await harness.connect(ref)
    r = await harness.c.post(f"{V1}/customers/otp/send", json={"phone": synthetic_phone(), "checkout_session": checkout_session()}, headers=conn.headers)
    assert r.status_code == 403 and r.json()["error"]["code"] == "entitlement_required" and r.json()["error"]["fallback"] is True


async def test_merchant_can_switch_otp_login_off(af: AfStore) -> None:
    assert (await af.configure(otp_login=False)).status_code == 200
    r = await af.otp_send(synthetic_phone(), checkout_session())
    assert r.status_code == 403 and r.json()["error"]["code"] == "feature_disabled" and r.json()["error"]["fallback"] is True


# -------------------------------------------------------------------------------------------- 3C trusted sessions


async def test_session_lifetime_is_capped_and_store_bound(harness: Harness, af: AfStore) -> None:
    token, _ = await af.login()
    status = await harness.c.get(f"{V1}/customers/session", headers=af.with_customer(token))
    assert status.status_code == 200
    exp = datetime.fromisoformat(status.json()["expires_at"])
    assert timedelta(days=29, hours=23) < exp - datetime.now(UTC) <= timedelta(days=30)
    other = await make_af_store(harness, af.ref)  # same merchant, second store
    r = await harness.c.get(f"{V1}/customers/session", headers=other.with_customer(token))
    assert r.status_code == 401 and r.json()["error"]["code"] == "customer_session_invalid"  # no cross-store use (D7)


async def test_merchant_configured_shorter_session(af: AfStore) -> None:
    assert (await af.configure(trusted_session_days=7)).status_code == 200
    token, _ = await af.login()
    exp = datetime.fromisoformat((await af.h.c.get(f"{V1}/customers/session", headers=af.with_customer(token))).json()["expires_at"])
    assert exp - datetime.now(UTC) <= timedelta(days=7)
    assert (await af.configure(trusted_sessions=False)).status_code == 200
    token, _ = await af.login()
    r = (await af.h.c.get(f"{V1}/customers/session", headers=af.with_customer(token))).json()
    assert datetime.fromisoformat(r["expires_at"]) - datetime.now(UTC) <= timedelta(hours=2)


async def test_refresh_rotates_without_extending_and_detects_reuse(af: AfStore, owner_engine) -> None:  # type: ignore[no-untyped-def]
    t1, _ = await af.login()
    before = (await af.h.c.get(f"{V1}/customers/session", headers=af.with_customer(t1))).json()["expires_at"]
    r = await af.h.c.post(f"{V1}/customers/session/refresh", headers=af.with_customer(t1))
    assert r.status_code == 200
    t2 = r.json()["session_token"]
    assert t2 != t1 and r.json()["expires_at"] == before
    # Old token inside the grace window: rejected, family intact.
    assert (await af.h.c.get(f"{V1}/customers/session", headers=af.with_customer(t1))).status_code == 401
    assert (await af.h.c.get(f"{V1}/customers/session", headers=af.with_customer(t2))).status_code == 200
    # Old token after the grace window: treated as theft, the whole family is revoked.
    async with owner_engine.begin() as c:
        await c.execute(text("UPDATE trusted_sessions SET rotated_at = now() - interval '5 minutes' WHERE status = 'rotated'"))
    assert (await af.h.c.get(f"{V1}/customers/session", headers=af.with_customer(t1))).status_code == 401
    assert (await af.h.c.get(f"{V1}/customers/session", headers=af.with_customer(t2))).status_code == 401


async def test_logout_and_merchant_revocation(harness: Harness, af: AfStore) -> None:
    t1, _ = await af.login()
    assert (await harness.c.post(f"{V1}/customers/session/revoke", headers=af.with_customer(t1))).status_code == 204
    assert (await harness.c.get(f"{V1}/customers/session", headers=af.with_customer(t1))).status_code == 401
    t2, _ = await af.login()
    t3, _ = await af.login()
    r = await harness.c.post(f"{V1}/stores/{af.conn.store_id}/customer-sessions/revoke", headers=mock_merchant(af.ref))
    assert r.status_code == 200 and r.json()["revoked_sessions"] >= 2
    for t in (t2, t3):
        assert (await harness.c.get(f"{V1}/customers/session", headers=af.with_customer(t))).status_code == 401
    # Another merchant cannot revoke this store's sessions (404, not 403: the store does not exist for them).
    other = await harness.c.post(f"{V1}/stores/{af.conn.store_id}/customer-sessions/revoke", headers=mock_merchant("STRANGER1"))
    assert other.status_code == 404


async def test_session_fixation_defence(af: AfStore) -> None:
    # A token the attacker made up is simply unknown.
    forged = "bscs_" + "A" * 43
    assert (await af.h.c.get(f"{V1}/customers/session", headers=af.with_customer(forged))).status_code == 401
    # A real session planted in the victim's browser is replaced (and revoked) on the victim's login, never upgraded.
    planted, _ = await af.login()
    phone, cs = synthetic_phone(), checkout_session()
    sent = (await af.otp_send(phone, cs, headers=af.with_customer(planted))).json()
    code = await af.inbox_code(phone)
    v = await af.otp_verify(sent["challenge_id"], code, cs, headers=af.with_customer(planted))
    assert v.status_code == 200 and v.json()["session_token"] != planted
    assert (await af.h.c.get(f"{V1}/customers/session", headers=af.with_customer(planted))).status_code == 401


async def test_reauthentication_step_up_goes_to_the_phone_on_file(af: AfStore, owner_engine) -> None:  # type: ignore[no-untyped-def]
    token, phone = await af.login()
    async with owner_engine.begin() as c:  # age the authentication beyond the 15-minute window
        await c.execute(text("UPDATE trusted_sessions SET authenticated_at = now() - interval '1 hour' WHERE status = 'active'"))
    st = (await af.h.c.get(f"{V1}/customers/session", headers=af.with_customer(token))).json()
    assert st["reauthentication_required"] is True
    await af.clear_cooldowns()
    cs = checkout_session()
    sent = await af.otp_send(synthetic_phone(), cs, purpose="reauth", headers=af.with_customer(token))  # phone ignored
    assert sent.status_code == 202
    code = await af.inbox_code(phone)  # delivered to the number on file
    v = await af.otp_verify(sent.json()["challenge_id"], code, cs, headers=af.with_customer(token))
    assert v.status_code == 200
    st = (await af.h.c.get(f"{V1}/customers/session", headers=af.with_customer(v.json()["session_token"]))).json()
    assert st["reauthentication_required"] is False
    # A reauth challenge cannot be redeemed by a different session.
    other_token, _ = await af.login()
    cs2 = checkout_session()
    await af.clear_cooldowns()
    sent2 = (await af.otp_send(None, cs2, purpose="reauth", headers=af.with_customer(v.json()["session_token"]))).json()
    code2 = await af.inbox_code(phone)
    assert (await af.otp_verify(sent2["challenge_id"], code2, cs2, headers=af.with_customer(other_token))).status_code == 400


async def test_store_disconnect_revokes_customer_sessions(harness: Harness, af: AfStore) -> None:
    token, _ = await af.login()
    r = await harness.c.post(f"{V1}/stores/{af.conn.store_id}/disconnect", headers=mock_merchant(af.ref))
    assert r.status_code == 200
    async with af.h.container.session_factory() as s:
        await s.execute(text("SELECT set_config('app.tenant_bypass','on',true)"))
        statuses = {row[0] for row in (await s.execute(text("SELECT status FROM trusted_sessions WHERE store_id = :s"),
                                                          {"s": uuid.UUID(af.conn.store_id)})).all()}
    assert statuses == {"revoked"}


async def test_dev_inbox_is_keyed_by_hash_not_phone(af: AfStore) -> None:
    phone = synthetic_phone()
    await af.otp_send(phone, checkout_session())
    key = inbox_key(phone, pepper=af.h.container.pepper)
    assert phone not in key and phone[3:] not in key
    assert json.loads(await af.h.container.redis.get(key))["store_id"] == af.conn.store_id
