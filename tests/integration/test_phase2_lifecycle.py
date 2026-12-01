"""End-to-end connector lifecycle over HTTP against real PostgreSQL (runtime role, RLS) and Redis.

VaaS identity and subscriptions are MOCKED (development adapters). Everything else is the real implementation.
"""

from __future__ import annotations

from app.modules.plugin_management.signing import release_message, verify
from tests.integration.phase2 import V1, Harness, mock_merchant, sha256_hex


async def test_full_plugin_lifecycle(harness: Harness) -> None:
    h, ref = harness, "LIFE001"
    release = await h.publish("0.1.0")

    # Merchant without a subscription cannot obtain the connector.
    r = await h.c.post(f"{V1}/plugins/download-token", json={}, headers=mock_merchant(ref))
    assert r.status_code == 403 and r.json()["error"]["code"] == "entitlement_required"

    # MOCK VaaS: merchant purchases Address Fill.
    assert (await h.mock_vaas_subscription(ref, "ADDRESS_FILL")).json() == {"status": "processed"}
    me = (await h.c.get(f"{V1}/merchants/me", headers=mock_merchant(ref))).json()
    assert me["bigship_merchant_ref"] == ref and me["identity_is_mock"] is True

    # Authorised, single-use download; checksum and signature verify.
    tok = (await h.c.post(f"{V1}/plugins/download-token", json={}, headers=mock_merchant(ref))).json()
    url = tok["download_url"].replace("http://localhost:18100", "")
    zip_resp = await h.c.get(url)
    assert zip_resp.status_code == 200 and zip_resp.headers["content-type"] == "application/zip"
    assert sha256_hex(zip_resp.content) == tok["sha256"] == release.sha256
    verify(h.signing_pub, release_message("bigship-checkout", "woocommerce", "0.1.0", tok["sha256"]), tok["signature"])
    assert (await h.c.get(url)).status_code == 410  # single use

    # Downloading does not create or activate an installation.
    inst_list = (await h.c.get(f"{V1}/plugins/installations", headers=mock_merchant(ref))).json()
    assert inst_list["items"] == []

    # Plugin registers, connects (PKCE), merchant authorises, server exchanges the code.
    conn = await h.connect(ref)
    inst_list = (await h.c.get(f"{V1}/plugins/installations", headers=mock_merchant(ref))).json()
    assert [i["status"] for i in inst_list["items"]] == ["AUTHORIZED"]
    assert inst_list["items"][0]["health"] == "awaiting_first_heartbeat"

    # Entitlements: purchased and licensed. Since Phase 3 Address Fill is implemented, but it stays non-operational
    # until the merchant enables it. Address Intelligence (Phase 4) is implemented too but not purchased here; CX Risk is
    # implementation-pending.
    ent = await h.c.get(f"{V1}/stores/{conn.store_id}/entitlements", headers=conn.headers)
    assert ent.status_code == 200
    af = ent.json()["products"]["ADDRESS_FILL"]
    assert af["purchased"] and af["licence_valid"] and af["assigned"] and af["licensed"]
    assert af["implementation_ready"] is True and af["operational"] is False and af["reason"] == "disabled_by_merchant"
    assert ent.json()["products"]["ADDRESS_INTELLIGENCE"]["implementation_ready"] is True
    assert ent.json()["products"]["ADDRESS_INTELLIGENCE"]["reason"] == "not_purchased"
    assert ent.json()["products"]["CX_RISK"]["implementation_ready"] is False
    assert ent.json()["products"]["CX_RISK"]["reason"] == "not_purchased"
    assert ent.json()["subscription_source_is_mock"] is True
    etag = ent.headers["etag"]

    # Config fetch moves AUTHORIZED -> CONFIGURING; checkout hooks stay inactive.
    cfg = await h.c.get(f"{V1}/stores/{conn.store_id}/config", headers=conn.headers)
    assert cfg.status_code == 200 and cfg.json()["checkout_hooks_active"] is False
    cfg_etag = cfg.headers["etag"]
    assert (await h.c.get(f"{V1}/stores/{conn.store_id}/config", headers={**conn.headers, "If-None-Match": cfg_etag})).status_code == 304

    # Merchant updates configuration (optimistic concurrency).
    patch = await h.c.patch(
        f"{V1}/stores/{conn.store_id}/config", headers={**mock_merchant(ref), "If-Match": cfg_etag},
        json={"modules": {"ADDRESS_FILL": {"enabled": True, "settings": {"trusted_session_days": 14}}}},
    )
    assert patch.status_code == 200, patch.text
    assert patch.json()["modules"]["ADDRESS_FILL"]["settings"]["trusted_session_days"] == 14
    # Operational only because the licence is valid; enabling never grants a licence (test_entitlement_enforcement...).
    assert patch.json()["modules"]["ADDRESS_FILL"]["operational"] is True and patch.json()["checkout_hooks_active"] is True

    # Heartbeat, then activation (client checklist plus server checks).
    hb = await h.heartbeat(conn, config_revision=patch.json()["revision"])
    assert hb.status_code == 200, hb.text
    assert hb.json()["health"] == "healthy" and hb.json()["config_stale"] is False
    act = await h.activate(conn)
    assert act.status_code == 200 and act.json()["activated"] is True and act.json()["installation_status"] == "ACTIVE"

    checklist = (await h.c.get(f"{V1}/stores/{conn.store_id}/activation-checklist", headers=mock_merchant(ref))).json()
    assert checklist["complete"] is True, checklist

    # A newly purchased module reaches the installed plugin without reinstalling (ETag changes).
    await h.mock_vaas_subscription(ref, "CX_RISK")
    ent2 = await h.c.get(f"{V1}/stores/{conn.store_id}/entitlements", headers={**conn.headers, "If-None-Match": etag})
    assert ent2.status_code == 200 and ent2.json()["products"]["CX_RISK"]["licensed"] is True

    # Subscription expiry removes the licence server-side.
    await h.mock_vaas_subscription(ref, "ADDRESS_FILL", status="expired")
    ent3 = (await h.c.get(f"{V1}/stores/{conn.store_id}/entitlements", headers=conn.headers)).json()
    assert ent3["products"]["ADDRESS_FILL"]["licensed"] is False and ent3["products"]["ADDRESS_FILL"]["reason"].startswith("subscription_")

    # Deactivate (credentials kept) -> heartbeat reactivates to the previous state.
    d = await h.c.post(f"{V1}/plugins/deactivation", headers=conn.headers)
    assert d.json() == {"installation_status": "INACTIVE"}
    assert (await h.heartbeat(conn)).json()["installation_status"] == "ACTIVE"

    # Update metadata: no newer release yet; publish 0.2.0 and the update check offers a signed single-use package.
    assert (await h.c.get(f"{V1}/plugins/update-check", params={"current_version": "0.1.0"}, headers=conn.headers)).json()["update_available"] is False
    await h.publish("0.2.0", min_supported="0.1.0")
    upd = (await h.c.get(f"{V1}/plugins/update-check", params={"current_version": "0.1.0"}, headers=conn.headers)).json()
    assert upd["update_available"] is True and upd["latest_version"] == "0.2.0" and upd["package_url"]
    verify(h.signing_pub, release_message("bigship-checkout", "woocommerce", "0.2.0", upd["sha256"]), upd["signature"])

    # Merchant disconnects: credentials revoked immediately, installation DISCONNECTED.
    disc = await h.c.post(f"{V1}/stores/{conn.store_id}/disconnect", headers=mock_merchant(ref))
    assert disc.status_code == 200 and disc.json()["connection_status"] == "disconnected"
    denied = await h.c.get(f"{V1}/stores/{conn.store_id}/entitlements", headers=conn.headers)
    assert denied.status_code == 401 and denied.json()["error"]["code"] == "token_revoked"
    assert (await h.refresh(conn)).status_code == 401
    final = (await h.c.get(f"{V1}/plugins/installations", headers=mock_merchant(ref))).json()["items"][0]
    assert final["status"] == "DISCONNECTED" and final["health"] == "disconnected"
