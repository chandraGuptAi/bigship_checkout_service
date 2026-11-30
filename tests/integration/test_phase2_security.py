"""Phase 2 security tests (brief §18) against real PostgreSQL (runtime role, RLS) and Redis. VaaS is mocked."""

from __future__ import annotations

import asyncio
import json
import secrets
import time
import uuid

import pytest
from sqlalchemy import text

from app.core.security import AccessTokenService, JwtKeys
from app.modules.entitlement.dependencies import require_product
from app.modules.plugin_management.service import ReleaseService, ReleaseSpec
from app.modules.plugin_management.signing import SignatureInvalid, release_message, verify
from tests.integration.phase2 import V1, Harness, mock_merchant, plugin_zip

# --------------------------------------------------------------------------------------------------- connect flow


async def test_authorization_code_replay_revokes_issued_tokens(harness: Harness) -> None:
    h = harness
    await h.mock_vaas_subscription("SEC001", "ADDRESS_FILL")
    conn = await h.connect("SEC001")
    replay = await h.exchange(conn.extra["code"], conn.extra["verifier"], conn.installation_uid, conn.site_url)
    assert replay.status_code == 410 and replay.json()["error"]["code"] == "authorization_code_used"
    r = await h.c.get(f"{V1}/stores/{conn.store_id}/entitlements", headers=conn.headers)
    assert r.status_code == 401 and r.json()["error"]["code"] == "token_revoked"
    assert (await h.refresh(conn)).status_code == 401


async def test_pkce_failure_burns_the_code(harness: Harness) -> None:
    h = harness
    site = "https://pkce.example.in"
    g = await h.authorize_code("SEC002", site)
    bad = await h.exchange(g["code"], secrets.token_urlsafe(48), g["uid"], site)
    assert bad.status_code == 400 and {"field": "grant", "issue": "pkce_verification_failed"} in bad.json()["error"]["details"]
    retry = await h.exchange(g["code"], g["verifier"], g["uid"], site)  # correct verifier, but the code is spent
    assert retry.status_code == 410


@pytest.mark.parametrize(
    "redirect",
    [
        "https://evil.example.com/wp-admin/admin.php?page=bigship-checkout",
        "https://redir.example.in/wp-admin/admin.php?page=bigship-checkout&next=https://evil.example.com",
        "https://redir.example.in/wp-admin/other.php?page=bigship-checkout",
        "https://redir.example.in/wp-admin/admin.php?page=bigship-checkout#frag",
        "http://redir.example.in/wp-admin/admin.php?page=bigship-checkout",
        "https://user:pw@redir.example.in/wp-admin/admin.php?page=bigship-checkout",
        "javascript:alert(1)",
    ],
)
async def test_invalid_redirect_destinations_rejected(harness: Harness, redirect: str) -> None:
    uid = str(uuid.uuid4())
    await harness.register(uid, "https://redir.example.in")
    r = await harness.initiate(uid, "https://redir.example.in", secrets.token_urlsafe(48), secrets.token_urlsafe(24), redirect_uri=redirect)
    assert r.status_code == 400 and r.json()["error"]["code"] == "invalid_redirect_uri"


async def test_expired_authorization_code(harness: Harness, owner_engine) -> None:  # type: ignore[no-untyped-def]
    h = harness
    site = "https://expired.example.in"
    g = await h.authorize_code("SEC003", site)
    async with owner_engine.begin() as conn:  # simulate the 60-second expiry without sleeping
        await conn.execute(text("UPDATE authorization_codes SET expires_at = created_at + interval '1 millisecond' "
                                "WHERE request_id = :r"), {"r": uuid.UUID(g["request_id"])})
    r = await h.exchange(g["code"], g["verifier"], g["uid"], site)
    assert r.status_code == 400 and r.json()["error"]["code"] == "authorization_code_expired"


async def test_concurrent_code_consumption_yields_exactly_one_token(harness: Harness) -> None:
    h = harness
    site = "https://race.example.in"
    g = await h.authorize_code("SEC004", site)
    results = await asyncio.gather(*(h.exchange(g["code"], g["verifier"], g["uid"], site) for _ in range(8)))
    codes = sorted(r.status_code for r in results)
    assert codes.count(200) == 1, codes
    assert set(codes) - {200} <= {410}


async def test_refresh_rotation_and_reuse_detection(harness: Harness) -> None:
    h = harness
    await h.mock_vaas_subscription("SEC005", "ADDRESS_FILL")
    conn = await h.connect("SEC005")
    first = await h.refresh(conn)
    assert first.status_code == 200
    new = first.json()
    assert new["refresh_token"] != conn.refresh_token
    reuse = await h.refresh(conn)  # the rotated (old) token presented again
    assert reuse.status_code == 401 and reuse.json()["error"]["code"] == "refresh_token_reused"
    # The whole family is revoked: the *new* refresh and access tokens die too; installation is SUSPENDED.
    assert (await h.refresh(conn, refresh_token=new["refresh_token"])).status_code == 401
    r = await h.c.get(f"{V1}/stores/{conn.store_id}/config", headers={"Authorization": f"Bearer {new['access_token']}", "X-BigShip-Site": conn.site_url})
    assert r.status_code == 401
    inst = (await h.c.get(f"{V1}/plugins/installations", headers=mock_merchant("SEC005"))).json()["items"][0]
    assert inst["status"] == "SUSPENDED"


async def test_connector_revoke(harness: Harness) -> None:
    h = harness
    conn = await h.connect("SEC006")
    assert (await h.c.post(f"{V1}/connect/revoke", headers=conn.headers)).status_code == 204
    r = await h.heartbeat(conn)
    assert r.status_code == 401 and r.json()["error"]["code"] == "token_revoked"


async def test_unauthorized_store_reassignment_blocked(harness: Harness) -> None:
    h = harness
    site = "https://owned.example.in"
    await h.connect("OWNER_A", site)
    # A second merchant tries to claim the same live store (e.g. using a fresh installation ID).
    uid = str(uuid.uuid4())
    await h.register(uid, site)
    init = await h.initiate(uid, site, secrets.token_urlsafe(48), secrets.token_urlsafe(24))
    r = await h.approve("ATTACKER_B", init.json()["connect_request_id"])
    assert r.status_code == 409 and r.json()["error"]["code"] == "store_owned_by_another_merchant"


async def test_only_owner_or_admin_may_authorize(harness: Harness) -> None:
    h = harness
    uid = str(uuid.uuid4())
    await h.register(uid, "https://roles.example.in")
    init = await h.initiate(uid, "https://roles.example.in", secrets.token_urlsafe(48), secrets.token_urlsafe(24))
    r = await h.c.post(f"{V1}/connect/authorize", headers=mock_merchant("ROLE01", "viewer"),
                       json={"connect_request_id": init.json()["connect_request_id"], "decision": "approve"})
    assert r.status_code == 403 and r.json()["error"]["code"] == "role_required"


# ------------------------------------------------------------------------------------------------------- clones


async def test_cloned_installation_cannot_take_over(harness: Harness) -> None:
    h = harness
    conn = await h.connect("CLONE01", "https://prod.example.in")
    clone_site = "https://staging.prod.example.in"
    # (a) Copied DB re-registers the same installation UID from another site.
    r = await h.register(conn.installation_uid, clone_site)
    assert r.status_code == 409 and r.json()["error"]["code"] == "installation_site_mismatch"
    # (b) Copied access token used from the clone's site.
    r = await h.c.get(f"{V1}/stores/{conn.store_id}/config", headers={**conn.headers, "X-BigShip-Site": clone_site})
    assert r.status_code == 403 and r.json()["error"]["code"] == "site_mismatch" and r.json()["error"]["fallback"] is True
    # (c) Copied refresh token used by the clone: rejected without rotating, so the original keeps working.
    r = await h.refresh(conn, site=clone_site)
    assert r.status_code == 403 and r.json()["error"]["code"] == "site_mismatch"
    assert (await h.refresh(conn)).status_code == 200


# ---------------------------------------------------------------------------------------------- tenant isolation


async def test_cross_tenant_access_is_not_found(harness: Harness) -> None:
    h = harness
    a = await h.connect("TEN_A")
    b = await h.connect("TEN_B")
    # Merchant B cannot see or disconnect A's store.
    assert (await h.c.get(f"{V1}/stores/{a.store_id}", headers=mock_merchant("TEN_B"))).status_code == 404
    assert (await h.c.post(f"{V1}/stores/{a.store_id}/disconnect", headers=mock_merchant("TEN_B"))).status_code == 404
    listed = (await h.c.get(f"{V1}/stores", headers=mock_merchant("TEN_B"))).json()["items"]
    assert [s["id"] for s in listed] == [b.store_id]
    # Store B's connector cannot read store A's config or entitlements.
    assert (await h.c.get(f"{V1}/stores/{a.store_id}/config", headers=b.headers)).status_code == 404
    assert (await h.c.get(f"{V1}/stores/{a.store_id}/entitlements", headers=b.headers)).status_code == 404


# ---------------------------------------------------------------------------------------------------- downloads


async def test_download_authorization(harness: Harness, owner_engine) -> None:  # type: ignore[no-untyped-def]
    h = harness
    await h.publish("0.1.0")
    assert (await h.c.post(f"{V1}/plugins/download-token", json={})).status_code == 401
    assert (await h.c.post(f"{V1}/plugins/download-token", json={}, headers=mock_merchant("DL001"))).status_code == 403
    assert (await h.c.get(f"{V1}/plugins/download/bscd_{secrets.token_urlsafe(32)}")).status_code == 404
    assert (await h.c.get(f"{V1}/plugins/download/../../etc/passwd")).status_code == 404
    await h.mock_vaas_subscription("DL001", "ADDRESS_INTELLIGENCE")
    tok = (await h.c.post(f"{V1}/plugins/download-token", json={}, headers=mock_merchant("DL001"))).json()
    async with owner_engine.begin() as conn:
        await conn.execute(text("UPDATE plugin_downloads SET expires_at = issued_at + interval '1 millisecond'"))
    r = await h.c.get(tok["download_url"].replace("http://localhost:18100", ""))
    assert r.status_code == 410 and r.json()["error"]["code"] == "download_token_expired_or_used"


async def test_release_signature_and_artifact_validation(harness: Harness) -> None:
    h = harness
    rel = await h.publish("0.3.0")
    msg = release_message("bigship-checkout", "woocommerce", "0.3.0", rel.sha256)
    verify(h.signing_pub, msg, rel.signature)
    with pytest.raises(SignatureInvalid):  # tampered checksum
        verify(h.signing_pub, release_message("bigship-checkout", "woocommerce", "0.3.0", "0" * 64), rel.signature)
    with pytest.raises(SignatureInvalid):  # signature from another key
        from tests.integration.phase2 import make_signing_key

        verify(make_signing_key()[1], msg, rel.signature)
    async with h.container.session_factory() as s:
        svc = ReleaseService(s, h.container.artifact_store)
        spec = ReleaseSpec(version="0.4.0", min_wp="6.2", min_php="7.4", min_wc="8.0", min_supported_connector_version="0.1.0")
        with pytest.raises(ValueError, match="header version"):
            await svc.publish(spec, plugin_zip("9.9.9"), signing_key_pem=h.signing_pem, signing_key_id="k")
        with pytest.raises(ValueError, match="not a ZIP"):
            await svc.publish(spec, b"<?php echo 1;", signing_key_pem=h.signing_pem, signing_key_id="k")


# ------------------------------------------------------------------------------------- entitlements and config


async def test_entitlement_enforcement_cannot_be_bypassed(harness: Harness) -> None:
    h = harness
    h.app.add_api_route("/_t/needs-af", lambda: {"ok": True}, dependencies=[__import__("fastapi").Depends(require_product("ADDRESS_FILL", operational=False))])  # type: ignore[attr-defined]
    conn = await h.connect("ENT001")
    # No subscription: denied even though the merchant enables the module in config.
    cfg = await h.c.get(f"{V1}/stores/{conn.store_id}/config", headers=conn.headers)
    await h.c.patch(f"{V1}/stores/{conn.store_id}/config", headers={**mock_merchant("ENT001"), "If-Match": cfg.headers["etag"]},
                    json={"modules": {"ADDRESS_FILL": {"enabled": True}}})
    r = await h.c.get("/_t/needs-af", headers=conn.headers)
    assert r.status_code == 403 and r.json()["error"]["fallback"] is True
    assert r.json()["error"]["details"] == [{"field": "product", "issue": "not_purchased"}]
    await h.mock_vaas_subscription("ENT001", "ADDRESS_FILL")
    assert (await h.c.get("/_t/needs-af", headers=conn.headers)).status_code == 200
    await h.mock_vaas_subscription("ENT001", "ADDRESS_FILL", status="expired")
    assert (await h.c.get("/_t/needs-af", headers=conn.headers)).status_code == 403
    # A module whose implementation is pending is never operational, even with a valid licence (CX Risk until Phase 5).
    h.app.add_api_route("/_t/needs-cx-op", lambda: {"ok": True}, dependencies=[__import__("fastapi").Depends(require_product("CX_RISK"))])  # type: ignore[attr-defined]
    await h.mock_vaas_subscription("ENT001", "CX_RISK", status="active")
    cfg = await h.c.get(f"{V1}/stores/{conn.store_id}/config", headers=conn.headers)
    await h.c.patch(f"{V1}/stores/{conn.store_id}/config", headers={**mock_merchant("ENT001"), "If-Match": cfg.headers["etag"]},
                    json={"modules": {"CX_RISK": {"enabled": True}}})
    assert (await h.c.get("/_t/needs-cx-op", headers=conn.headers)).json()["error"]["details"][0]["issue"] == "implementation_pending"
    # Phase 3: Address Fill is implemented, so a valid licence + merchant enablement makes it operational.
    h.app.add_api_route("/_t/needs-af-op", lambda: {"ok": True}, dependencies=[__import__("fastapi").Depends(require_product("ADDRESS_FILL"))])  # type: ignore[attr-defined]
    await h.mock_vaas_subscription("ENT001", "ADDRESS_FILL", status="active")
    assert (await h.c.get("/_t/needs-af-op", headers=conn.headers)).status_code == 200


async def test_grace_period_only_when_configured(harness: Harness) -> None:
    h = harness
    conn = await h.connect("GRACE01")
    await h.mock_vaas_subscription("GRACE01", "CX_RISK", period_days=-1)  # period ended, no grace configured
    ent = (await h.c.get(f"{V1}/stores/{conn.store_id}/entitlements", headers=conn.headers)).json()
    assert ent["products"]["CX_RISK"]["licence_valid"] is False
    await h.mock_vaas_subscription("GRACE01", "CX_RISK", period_days=-1, grace_days=3)
    ent = (await h.c.get(f"{V1}/stores/{conn.store_id}/entitlements", headers=conn.headers)).json()
    assert ent["products"]["CX_RISK"]["licence_valid"] is True


async def test_configuration_tampering_rejected(harness: Harness) -> None:
    h = harness
    conn = await h.connect("CFG001")
    url = f"{V1}/stores/{conn.store_id}/config"
    etag = (await h.c.get(url, headers=mock_merchant("CFG001"))).headers["etag"]
    m = {**mock_merchant("CFG001"), "If-Match": etag}
    cases = [
        ({"modules": {"ADDRESS_FILL": {"settings": {"cross_store_address_reuse": True}}}}, 422),
        ({"modules": {"ADDRESS_FILL": {"settings": {"manual_entry_fallback": False}}}}, 422),
        ({"modules": {"ADDRESS_FILL": {"settings": {"unknown_flag": True}}}}, 422),
        ({"modules": {"ADDRESS_FILL": {"settings": {"trusted_session_days": 90}}}}, 422),  # above platform max (30)
        ({"modules": {"CX_RISK": {"settings": {"network_order_history": True}}}}, 422),
        ({"modules": {"SHOPIFY_CHECKOUT": {"enabled": True}}}, 422),
        ({"fallback_policy": "block_checkout"}, 422),
    ]
    for body, status in cases:
        r = await h.c.patch(url, headers=m, json=body)
        assert r.status_code == status, (body, r.text)
    assert (await h.c.patch(url, headers=mock_merchant("CFG001"), json={})).status_code == 428
    assert (await h.c.patch(url, headers={**mock_merchant("CFG001"), "If-Match": 'W/"cv-1"'}, json={})).status_code == 412
    # The connector (WordPress settings) cannot change server configuration.
    r = await h.c.patch(url, headers={**conn.headers, "If-Match": etag}, json={"modules": {"ADDRESS_FILL": {"enabled": True}}})
    assert r.status_code == 403 and r.json()["error"]["code"] == "merchant_required"


# ------------------------------------------------------------------------------------------------ heartbeats


async def test_forged_heartbeats_rejected(harness: Harness) -> None:
    h = harness
    conn = await h.connect("HB001")
    no_auth = await h.c.post(f"{V1}/plugins/heartbeat", json={})
    assert no_auth.status_code in (401, 422)
    foreign_key = secrets.token_bytes(32)
    forged, _, _ = AccessTokenService(JwtKeys("HS256", foreign_key, foreign_key), issuer="bigship-checkout-service").issue(
        subject="store:x", audience="bsc-connector", ttl_s=300, token_type="at+jwt",
        claims={"store_id": conn.store_id, "merchant_id": str(uuid.uuid4()), "installation_id": str(uuid.uuid4()),
                "fam": str(uuid.uuid4()), "env": "sandbox", "scope": "connector", "site": conn.site_url},
    )
    r = await h.c.post(f"{V1}/plugins/heartbeat", headers={"Authorization": f"Bearer {forged}", "X-BigShip-Site": conn.site_url},
                       json={"plugin_version": "0.1.0", "capabilities": {"classic_checkout": True, "checkout_blocks": True, "hpos": True},
                             "operational_status": "ok"})
    assert r.status_code == 401 and r.json()["error"]["code"] == "invalid_token"
    # PII smuggling attempts are rejected by the strict schema.
    r = await h.heartbeat(conn, error_code="Customer phone 9820012345 failed")
    assert r.status_code == 422 and "9820012345" not in r.text
    r = await h.heartbeat(conn, customer_email="x@example.com")
    assert r.status_code == 422


# ---------------------------------------------------------------------------------------------------- webhooks


async def test_vaas_webhook_signature_replay_and_ordering(harness: Harness) -> None:
    from app.integrations.bigship_vaas.mock_subscriptions import subscription_event

    h = harness
    event = subscription_event(merchant_ref="WH001", product_code="ADDRESS_FILL", status="active", version=100)
    assert (await h.post_vaas_webhook(event)).json() == {"status": "processed"}
    assert (await h.post_vaas_webhook(event)).json() == {"status": "duplicate"}  # replay inside the window
    assert (await h.post_vaas_webhook(event, secret=secrets.token_urlsafe(48))).status_code == 401  # wrong key
    stale = subscription_event(merchant_ref="WH001", product_code="ADDRESS_FILL", status="expired", version=1)
    assert (await h.post_vaas_webhook(stale, timestamp=int(time.time()) - 3600)).status_code == 401  # old signature
    assert (await h.post_vaas_webhook(stale)).json() == {"status": "ignored"}  # out-of-order (older version)
    unsigned = await h.c.post(f"{V1}/webhooks/vaas", content=json.dumps(event).encode())
    assert unsigned.status_code == 401


# ------------------------------------------------------------------------------------------------ input safety


@pytest.mark.parametrize(
    "site",
    ["http://plain.example.in", "https://user:pw@x.example.in", "https://x.example.in/?q=1", "https://x.example.in:22",
     "javascript:alert(1)", "https://x.example.in/../../etc"],
)
async def test_store_url_validation_ssrf_and_injection(harness: Harness, site: str) -> None:
    r = await harness.register(str(uuid.uuid4()), site)
    assert r.status_code in (400, 422), r.text


async def test_installation_registration_rate_limited(harness: Harness) -> None:
    statuses = [(await harness.register(str(uuid.uuid4()), f"https://rl{i}.example.in")).status_code for i in range(22)]
    assert 429 in statuses and statuses.count(201) <= 20


async def test_registration_reveals_no_merchant_data(harness: Harness) -> None:
    h = harness
    conn = await h.connect("PRIV01")
    r = await h.register(conn.installation_uid, conn.site_url)  # anyone knowing the UID re-registers
    assert r.status_code == 201
    assert set(r.json()) == {"installation_uid", "status", "registered_at", "min_supported_version"}


# ---------------------------------------------------------------------------------------------- outage behaviour


async def test_redis_outage_fails_closed_with_checkout_fallback(harness: Harness) -> None:
    """If revocation state cannot be checked, store calls fail closed and tell the connector to keep normal checkout."""
    import httpx
    from pydantic import SecretStr

    from app.core.dependencies import Container
    from app.main import create_app

    conn = await harness.connect("OUT001")
    broken = harness.container.settings.model_copy(update={"redis_url": SecretStr("redis://127.0.0.1:1/0"), "redis_socket_timeout_s": 0.3})
    container = Container.build(broken)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(broken, container=container)), base_url="http://t")
    try:
        r = await client.get(f"{V1}/stores/{conn.store_id}/entitlements", headers=conn.headers)
        assert r.status_code == 503
        assert r.json()["error"]["code"] == "dependency_unavailable" and r.json()["error"]["fallback"] is True
        assert "127.0.0.1" not in r.text
    finally:
        await client.aclose()
        await container.close()
