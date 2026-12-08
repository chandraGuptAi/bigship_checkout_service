"""Phase 3D-3E: consent, encrypted address vault and Address Fill APIs.

Real PostgreSQL (restricted runtime role, RLS) and Redis. MOCKED: VaaS and the OTP provider. Synthetic data only.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from sqlalchemy import text

from tests.integration.phase2 import V1, Harness, mock_merchant
from tests.integration.phase3 import AfStore, address_fill_available, checkout_session, make_af_store, synthetic_phone

pytestmark = pytest.mark.usefixtures("address_fill_available")
__all__ = ["address_fill_available"]

NOTICE = "2026-11-v1"


def addr(**over: Any) -> dict[str, Any]:
    base = {"first_name": "Asha", "last_name": "Verma", "line1": "Flat 12, Lotus Residency", "line2": "Linking Road",
            "landmark": "Near City Park", "city": "Mumbai", "state": "Maharashtra", "pincode": "400050", "country": "IN"}
    base.update(over)
    return base


def save_body(address: dict[str, Any] | None = None, *, consent: bool = True, notice: str = NOTICE, default: bool = False) -> dict[str, Any]:
    return {"address": address or addr(), "consent": {"address_save": consent, "notice_version": notice}, "make_default": default}


@pytest.fixture
async def af(harness: Harness) -> AfStore:
    return await make_af_store(harness, f"AV{uuid.uuid4().hex[:8].upper()}")


async def save(af: AfStore, token: str, **kw: Any) -> Any:
    return await af.h.c.post(f"{V1}/address-fill/addresses", json=save_body(**kw), headers=af.with_customer(token))


async def listing(af: AfStore, token: str) -> Any:
    return await af.h.c.get(f"{V1}/address-fill/addresses", headers=af.with_customer(token))


async def select(af: AfStore, token: str, address_id: str) -> Any:
    return await af.h.c.post(f"{V1}/address-fill/addresses/{address_id}/select", json={"checkout_session": checkout_session()},
                             headers=af.with_customer(token))


# --------------------------------------------------------------------------------------------- consent + vault


async def test_saving_requires_explicit_current_consent(af: AfStore) -> None:
    token, _ = await af.login()
    r = await save(af, token, consent=False)
    assert r.status_code == 403 and r.json()["error"]["code"] == "consent_required"
    r = await save(af, token, notice="2025-01-v0")
    assert r.status_code == 422 and r.json()["error"]["details"] == [{"field": "consent.notice_version", "issue": "notice_outdated"}]
    assert (await listing(af, token)).json()["items"] == []


async def test_save_list_select_and_encryption_at_rest(af: AfStore, owner_engine) -> None:  # type: ignore[no-untyped-def]
    token, _ = await af.login()
    r = await save(af, token, address=addr(phone="98765 43210", state="maharashtra"))
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["created"] is True and body["consent"]["notice_version"] == NOTICE and body["address"]["is_default"] is True
    lst = (await listing(af, token)).json()
    assert len(lst["items"]) == 1 and lst["consent"]["status"] == "active" and lst["current_notice_version"] == NOTICE
    preview = lst["items"][0]
    assert preview["city"] == "Mumbai" and preview["state_code"] == "MH" and preview["pincode"] == "400050"
    # The verified customer sees their own addresses in full, so they can pick the right one (no phone in the list).
    assert preview["line1"] == "Flat 12, Lotus Residency" and preview["name"].endswith("Verma") and preview["state_name"] == "Maharashtra"
    assert "+919876543210" not in json.dumps(lst)
    full = (await select(af, token, preview["id"])).json()
    assert full["line1"] == "Flat 12, Lotus Residency" and full["last_name"] == "Verma" and full["phone"] == "+919876543210"
    assert full["state_code"] == "MH" and full["state_name"] == "Maharashtra"
    async with owner_engine.connect() as c:
        row = (await c.execute(text("SELECT * FROM customer_addresses WHERE id = :i"), {"i": uuid.UUID(preview["id"])})).mappings().one()
    dump = json.dumps({k: str(v) for k, v in row.items()})
    for secret in ("Asha", "Verma", "Lotus", "Linking", "City Park", "9876543210"):
        assert secret not in dump
    assert row["line1_enc"].startswith("bscenc1.")


async def test_duplicate_save_is_idempotent_and_default_moves(af: AfStore) -> None:
    token, _ = await af.login()
    first = (await save(af, token)).json()
    again = await save(af, token, address=addr(line1="  flat 12,  lotus residency "))  # same address, other spacing/case
    assert again.status_code == 200 and again.json()["created"] is False and again.json()["address"]["id"] == first["address"]["id"]
    second = (await save(af, token, address=addr(line1="House 4, Palm Grove", pincode="400049"), default=True)).json()
    items = (await listing(af, token)).json()["items"]
    assert [i["id"] for i in items][0] == second["address"]["id"] and [i["is_default"] for i in items] == [True, False]
    r = await af.h.c.post(f"{V1}/address-fill/addresses/{first['address']['id']}/default", headers=af.with_customer(token))
    assert r.status_code == 200 and r.json()["is_default"] is True
    assert [i["is_default"] for i in (await listing(af, token)).json()["items"]] == [True, False]


async def test_address_limit(harness: Harness) -> None:
    store = await make_af_store(harness, "LIM" + uuid.uuid4().hex[:6].upper())
    store.h.container.settings.max_saved_addresses = 2
    try:
        token, _ = await store.login()
        assert (await save(store, token, address=addr(line1="House 1, A Street"))).status_code == 201
        assert (await save(store, token, address=addr(line1="House 2, B Street"))).status_code == 201
        r = await save(store, token, address=addr(line1="House 3, C Street"))
        assert r.status_code == 409 and r.json()["error"]["code"] == "address_limit_reached"
    finally:
        store.h.container.settings.max_saved_addresses = 10


async def test_incomplete_address_is_rejected_without_echo(af: AfStore) -> None:
    token, _ = await af.login()
    r = await save(af, token, address=addr(line1=None, pincode="40005X", city="Zzzcity<script>"))
    assert r.status_code == 422
    details = r.json()["error"]["details"]
    assert {"field": "address.line1", "issue": "required"} in details and {"field": "address.pincode", "issue": "invalid_format"} in details
    assert "Zzzcity" not in r.text and "40005X" not in r.text


# ------------------------------------------------------------------------------------------------- isolation


async def test_other_customer_cannot_touch_an_address_idor(af: AfStore) -> None:
    owner, _ = await af.login()
    addr_id = (await save(af, owner)).json()["address"]["id"]
    intruder, _ = await af.login()
    for r in (
        await select(af, intruder, addr_id),
        await af.h.c.patch(f"{V1}/address-fill/addresses/{addr_id}", json={"address": addr()}, headers=af.with_customer(intruder)),
        await af.h.c.delete(f"{V1}/address-fill/addresses/{addr_id}", headers=af.with_customer(intruder)),
        await af.h.c.post(f"{V1}/address-fill/addresses/{addr_id}/default", headers=af.with_customer(intruder)),
        await af.h.c.post(f"{V1}/address-fill/confirm", headers=af.with_customer(intruder),
                          json={"checkout_session": checkout_session(), "source": "saved", "address_id": addr_id, "address": addr()}),
    ):
        assert r.status_code == 404, r.text
    assert (await select(af, intruder, str(uuid.uuid4()))).status_code == 404  # same answer as a random id
    assert (await listing(af, intruder)).json()["items"] == []
    assert (await select(af, owner, addr_id)).status_code == 200


async def test_phone_verification_alone_never_unlocks_addresses_at_another_store(harness: Harness) -> None:
    ref = "XST" + uuid.uuid4().hex[:6].upper()
    store_a = await make_af_store(harness, ref)
    store_b = await make_af_store(harness, ref)  # same merchant, second store
    phone = synthetic_phone()
    token_a, _ = await store_a.login(phone)
    addr_id = (await save(store_a, token_a)).json()["address"]["id"]
    await store_a.clear_cooldowns()
    token_b, _ = await store_b.login(phone)  # same verified phone, same customer, other store
    assert (await listing(store_b, token_b)).json()["items"] == []
    assert (await select(store_b, token_b, addr_id)).status_code == 404
    # A store-A session is useless at store B, and store B's token cannot read through store A.
    assert (await listing(store_b, token_a)).status_code == 401
    assert (await store_a.h.c.get(f"{V1}/address-fill/addresses", headers={**store_a.headers, "X-BigShip-Customer-Session": token_b})).status_code == 401


async def test_cross_merchant_isolation(harness: Harness) -> None:
    m1 = await make_af_store(harness, "XM1" + uuid.uuid4().hex[:6].upper())
    m2 = await make_af_store(harness, "XM2" + uuid.uuid4().hex[:6].upper())
    phone = synthetic_phone()
    t1, _ = await m1.login(phone)
    addr_id = (await save(m1, t1)).json()["address"]["id"]
    await m1.clear_cooldowns()
    t2, _ = await m2.login(phone)
    assert (await listing(m2, t2)).json()["items"] == []
    assert (await select(m2, t2, addr_id)).status_code == 404


# ------------------------------------------------------------------------------------- edit, delete, re-auth


async def test_edit_and_delete_require_fresh_otp(af: AfStore, owner_engine) -> None:  # type: ignore[no-untyped-def]
    token, phone = await af.login()
    addr_id = (await save(af, token)).json()["address"]["id"]
    r = await af.h.c.patch(f"{V1}/address-fill/addresses/{addr_id}", json={"address": addr(line2="Hill Road")}, headers=af.with_customer(token))
    assert r.status_code == 200
    async with owner_engine.begin() as c:
        await c.execute(text("UPDATE trusted_sessions SET authenticated_at = now() - interval '1 hour'"))
    r = await af.h.c.patch(f"{V1}/address-fill/addresses/{addr_id}", json={"address": addr(line2="Carter Road")}, headers=af.with_customer(token))
    assert r.status_code == 403 and r.json()["error"]["code"] == "reauthentication_required"
    assert (await af.h.c.delete(f"{V1}/address-fill/addresses/{addr_id}", headers=af.with_customer(token))).status_code == 403
    # Foreign ids still answer 404 first: the re-auth check is not an existence oracle.
    assert (await af.h.c.delete(f"{V1}/address-fill/addresses/{uuid.uuid4()}", headers=af.with_customer(token))).status_code == 404
    # Step up, then delete: the row is erased in place.
    await af.clear_cooldowns()
    cs = checkout_session()
    sent = (await af.otp_send(None, cs, purpose="reauth", headers=af.with_customer(token))).json()
    v = await af.otp_verify(sent["challenge_id"], await af.inbox_code(phone), cs, headers=af.with_customer(token))
    token = v.json()["session_token"]
    assert (await af.h.c.delete(f"{V1}/address-fill/addresses/{addr_id}", headers=af.with_customer(token))).status_code == 204
    assert (await listing(af, token)).json()["items"] == []
    async with owner_engine.connect() as c:
        row = (await c.execute(text("SELECT * FROM customer_addresses WHERE id = :i"), {"i": uuid.UUID(addr_id)})).mappings().one()
        grants = (await c.execute(text("SELECT status FROM address_grants WHERE address_id = :i"), {"i": uuid.UUID(addr_id)})).scalars().all()
    assert row["status"] == "deleted" and row["line1_enc"] is None and row["first_name_enc"] is None and row["pincode"] is None
    assert set(grants) == {"revoked"}


# ----------------------------------------------------------------------------------------------- consents


async def test_consent_revocation_erases_addresses(af: AfStore, owner_engine) -> None:  # type: ignore[no-untyped-def]
    token, _ = await af.login()
    a1 = (await save(af, token)).json()
    await save(af, token, address=addr(line1="House 4, Palm Grove"))
    consent_id = a1["consent"]["id"]
    other, _ = await af.login()
    assert (await af.h.c.delete(f"{V1}/consents/{consent_id}", headers=af.with_customer(other))).status_code == 404  # not theirs
    r = await af.h.c.delete(f"{V1}/consents/{consent_id}", headers=af.with_customer(token))
    assert r.status_code == 200 and r.json()["addresses_erased"] == 2
    lst = (await listing(af, token)).json()
    assert lst["items"] == [] and lst["consent"] is None
    consents = (await af.h.c.get(f"{V1}/consents", headers=af.with_customer(token))).json()
    assert consents[0]["status"] == "revoked" and consents[0]["revoked_at"]
    async with owner_engine.connect() as c:
        live = (await c.execute(text("SELECT count(*) FROM customer_addresses WHERE id = :i AND status = 'active'"),
                                {"i": uuid.UUID(a1["address"]["id"])})).scalar()
    assert live == 0


async def test_consent_versioning(af: AfStore) -> None:
    token, _ = await af.login()
    first = (await save(af, token)).json()
    settings = af.h.container.settings
    settings.address_save_notice_version = "2026-12-v2"
    try:
        lst = (await listing(af, token)).json()
        assert len(lst["items"]) == 1 and lst["consent"]["notice_version"] == NOTICE and lst["current_notice_version"] == "2026-12-v2"
        r = await save(af, token, address=addr(line1="House 9, New Lane"))  # old notice: refused
        assert r.status_code == 422
        r = await af.h.c.post(f"{V1}/consents", json={"purpose": "address_save", "notice_version": "2026-12-v2"}, headers=af.with_customer(token))
        assert r.status_code == 201 and r.json()["notice_version"] == "2026-12-v2"
        lst = (await listing(af, token)).json()
        assert [i["id"] for i in lst["items"]] == [first["address"]["id"]]  # grant moved to the new consent
        history = (await af.h.c.get(f"{V1}/consents", headers=af.with_customer(token))).json()
        assert [c["status"] for c in history] == ["active", "revoked"]
        assert (await save(af, token, address=addr(line1="House 9, New Lane"), notice="2026-12-v2")).status_code == 201
    finally:
        settings.address_save_notice_version = NOTICE


async def test_merchant_can_switch_retrieval_off(af: AfStore) -> None:
    token, _ = await af.login()
    assert (await af.configure(saved_address_retrieval=False)).status_code == 200
    r = await listing(af, token)
    assert r.status_code == 403 and r.json()["error"]["code"] == "feature_disabled" and r.json()["error"]["fallback"] is True


# --------------------------------------------------------------------------------------------- assist, confirm


async def test_assist_normalises_and_flags_without_correcting(af: AfStore) -> None:
    r = await af.h.c.post(f"{V1}/address-fill/assist", json={"address": addr(state="orissa", pincode="400 050", city="  Mumbai ")}, headers=af.headers)
    body = r.json()
    assert r.status_code == 200 and body["normalized"]["state"] == "OD" and body["normalized"]["pincode"] == "400050"
    assert body["normalized"]["city"] == "Mumbai" and set(body["changed_fields"]) >= {"state", "pincode", "city"}
    assert body["status"] == "needs_attention" and {"field": "pincode", "code": "pincode_state_mismatch"} in body["issues"]
    assert body["provider_status"] == "unavailable" and body["suggestion"] is None and body["deliverability_guaranteed"] is False
    ok = (await af.h.c.post(f"{V1}/address-fill/assist", json={"address": addr()}, headers=af.headers)).json()
    assert ok["status"] == "ok" and ok["issues"] == []
    bad = (await af.h.c.post(f"{V1}/address-fill/assist", json={"address": addr(city=None, state="Atlantis")}, headers=af.headers)).json()
    assert bad["status"] == "incomplete" and {"field": "state", "code": "unknown_state"} in bad["issues"]


async def test_confirm_manual_saved_and_idempotent(af: AfStore) -> None:
    cs = checkout_session()
    manual = await af.h.c.post(f"{V1}/address-fill/confirm", json={"checkout_session": cs, "source": "manual", "address": addr()}, headers=af.headers)
    assert manual.status_code == 200 and manual.json()["validation"]["status"] == "ok"
    token, _ = await af.login()
    addr_id = (await save(af, token)).json()["address"]["id"]
    saved = await af.h.c.post(f"{V1}/address-fill/confirm", headers=af.with_customer(token),
                              json={"checkout_session": cs, "source": "saved", "address_id": addr_id, "address": addr()})
    assert saved.status_code == 200 and saved.json()["confirmation_id"] == manual.json()["confirmation_id"]  # one per checkout
    no_customer = await af.h.c.post(f"{V1}/address-fill/confirm", headers=af.headers,
                                    json={"checkout_session": cs, "source": "saved", "address_id": addr_id, "address": addr()})
    assert no_customer.status_code == 404


async def test_merchant_activity_lists_orders_with_their_address(harness: Harness, owner_engine) -> None:  # type: ignore[no-untyped-def]
    af = await make_af_store(harness, "ACT" + uuid.uuid4().hex[:6].upper())
    other = await make_af_store(harness, "ACO" + uuid.uuid4().hex[:6].upper())
    await af.h.c.post(f"{V1}/address-fill/confirm", headers=af.headers,
                      json={"checkout_session": checkout_session(), "source": "manual", "address": addr(), "order_ref": "WC-1001"})
    token, _ = await af.login()
    addr_id = (await save(af, token)).json()["address"]["id"]
    await af.h.c.post(f"{V1}/address-fill/confirm", headers=af.with_customer(token),
                      json={"checkout_session": checkout_session(), "source": "saved", "address_id": addr_id, "address": addr(pincode="12")})
    await other.h.c.post(f"{V1}/address-fill/confirm", json={"checkout_session": checkout_session(), "source": "manual", "address": addr()}, headers=other.headers)
    r = await af.h.c.get(f"{V1}/address-fill/activity", headers=mock_merchant(af.ref))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["total"] == 2 and body["by_source"] == {"manual": 1, "saved": 1}  # the other merchant's checkout is not here
    first = body["items"][0]
    assert first["source"] == "saved" and first["returning_customer"] is True and first["store_id"] == af.conn.store_id
    # The seller sees the address each order used (decrypted from the expiring snapshot) and the order number.
    assert first["address"]["line1"] == "Flat 12, Lotus Residency" and first["address"]["pincode"] == "12"
    manual_row = body["items"][1]
    assert manual_row["order_ref"] == "WC-1001" and manual_row["address"]["first_name"] == "Asha"
    only_manual = (await af.h.c.get(f"{V1}/address-fill/activity", params={"source": "manual"}, headers=mock_merchant(af.ref))).json()
    assert only_manual["total"] == 1 and only_manual["items"][0]["returning_customer"] is False
    assert (await af.h.c.get(f"{V1}/address-fill/activity", headers=af.headers)).status_code == 401  # a store token is not a seller
    async with owner_engine.begin() as conn:  # encrypted at rest
        raw = (await conn.execute(text("SELECT address_snapshot_enc FROM address_confirmations WHERE order_ref = 'WC-1001'"))).scalar_one()
        assert raw and "Lotus" not in raw
        await conn.execute(text("UPDATE address_confirmations SET snapshot_expires_at = now() - interval '1 minute' WHERE order_ref = 'WC-1001'"))
    expired = (await af.h.c.get(f"{V1}/address-fill/activity", params={"source": "manual"}, headers=mock_merchant(af.ref))).json()
    assert expired["items"][0]["address"] is None  # past retention the address is no longer shown


async def test_markup_is_stored_as_text_and_returned_as_json_only(af: AfStore) -> None:
    token, _ = await af.login()
    payload = '<img src=x onerror=alert(1)>'
    addr_id = (await save(af, token, address=addr(line2=payload))).json()["address"]["id"]
    r = await select(af, token, addr_id)
    assert r.headers["content-type"].startswith("application/json") and r.json()["line2"] == payload
    assert r.headers["x-content-type-options"] == "nosniff"
    bad_label = await save(af, token, address=addr(label="<b>home</b>"))
    assert bad_label.status_code == 422


# ------------------------------------------------------------------------------------------------ key rotation


async def test_kek_and_blind_index_rotation(harness: Harness, owner_engine) -> None:  # type: ignore[no-untyped-def]
    import httpx

    from app.core.dependencies import Container
    from app.main import create_app
    from app.workers.customer_data import count_tokens_needing_rewrap, rewrap_customer_data
    from tests.conftest import b64key, build_settings

    store = await make_af_store(harness, "ROT" + uuid.uuid4().hex[:6].upper())
    token, phone = await store.login()
    addr_id = (await save(store, token)).json()["address"]["id"]

    old = harness.container.settings
    keks = json.loads(old.local_keks.get_secret_value())  # type: ignore[union-attr]
    bidx = json.loads(old.blind_index_keys.get_secret_value())
    rotated = build_settings(
        database_url=old.database_url.get_secret_value(), redis_url=old.redis_url.get_secret_value(),
        token_pepper=old.token_pepper.get_secret_value(), jwt_signing_key=old.jwt_signing_key.get_secret_value(),
        vaas_webhook_secrets=old.vaas_webhook_secrets.get_secret_value(),  # type: ignore[union-attr]
        local_keks=json.dumps({**keks, "kek-2": b64key()}), active_kek_id="kek-2",
        blind_index_keys=json.dumps({**bidx, "2": b64key()}), active_blind_index_version="2",
        plugin_artifact_dir=old.plugin_artifact_dir, identity_cache_ttl_s=0,
    )
    container = Container.build(rotated)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(rotated, container=container)), base_url="http://testserver")
    try:
        # Old data still decrypts under the new active key.
        r = await client.post(f"{V1}/address-fill/addresses/{addr_id}/select", json={"checkout_session": checkout_session()},
                              headers=store.with_customer(token))
        assert r.status_code == 200 and r.json()["line1"] == "Flat 12, Lotus Residency"
        # Staged rotation for this merchant (the shared test database also holds other tests' keys).
        async with owner_engine.connect() as c:
            mid = (await c.execute(text("SELECT merchant_id FROM stores WHERE id = :s"), {"s": uuid.UUID(store.conn.store_id)})).scalar()
        async with container.session_factory() as s, s.begin():
            assert await count_tokens_needing_rewrap(s, container.cipher, merchant_id=mid) > 0
            result = await rewrap_customer_data(s, container.cipher, merchant_id=mid)
            assert result.rewrapped > 0 and result.failed == 0
        async with container.session_factory() as s, s.begin():
            assert await count_tokens_needing_rewrap(s, container.cipher, merchant_id=mid) == 0
        async with owner_engine.connect() as c:
            line1 = (await c.execute(text("SELECT line1_enc FROM customer_addresses WHERE id = :i"), {"i": uuid.UUID(addr_id)})).scalar()
        assert line1.startswith("bscenc1.kek-2.")
        r = await client.post(f"{V1}/address-fill/addresses/{addr_id}/select", json={"checkout_session": checkout_session()},
                              headers=store.with_customer(token))
        assert r.json()["line1"] == "Flat 12, Lotus Residency"
        # Blind-index rotation: the same phone is still recognised, and its index is upgraded to version 2.
        await store.clear_cooldowns()
        cs = checkout_session()
        sent = (await client.post(f"{V1}/customers/otp/send", json={"phone": phone, "checkout_session": cs}, headers=store.headers)).json()
        code = (await container.otp_sender.read_inbox(phone))["code"]
        v = await client.post(f"{V1}/customers/otp/verify", json={"challenge_id": sent["challenge_id"], "code": code, "checkout_session": cs},
                              headers=store.headers)
        assert v.status_code == 200 and v.json()["returning_customer"] is True
        lst = await client.get(f"{V1}/address-fill/addresses", headers=store.with_customer(v.json()["session_token"]))
        assert [i["id"] for i in lst.json()["items"]] == [addr_id]
        async with owner_engine.connect() as c:
            versions = (await c.execute(text("SELECT bidx_key_version FROM customer_identities WHERE merchant_id = "
                                             "(SELECT merchant_id FROM stores WHERE id = :s)"), {"s": uuid.UUID(store.conn.store_id)})).scalars().all()
        assert versions == ["2"]
    finally:
        await client.aclose()
        await container.close()


async def test_retention_purge(af: AfStore, owner_engine) -> None:  # type: ignore[no-untyped-def]
    from datetime import UTC, datetime, timedelta

    from app.workers.customer_data import purge_expired_customer_data

    token, _ = await af.login()
    addr_id = (await save(af, token)).json()["address"]["id"]
    async with owner_engine.begin() as c:
        await c.execute(text("UPDATE customer_addresses SET last_used_at = now() - interval '400 days', created_at = now() - interval '400 days' "
                             "WHERE id = :i"), {"i": uuid.UUID(addr_id)})
    async with af.h.container.session_factory() as s, s.begin():
        result = await purge_expired_customer_data(s, address_retention_days=365, now=datetime.now(UTC) + timedelta(days=2))
    assert result.addresses_erased >= 1 and result.otp_challenges_deleted >= 1
    assert (await listing(af, token)).json()["items"] == []
