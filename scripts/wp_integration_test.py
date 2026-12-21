"""Real WordPress <-> BigShip service integration test (local).

Drives the actual WordPress admin and storefront over HTTP, the way a merchant's browser would, against the actual
Python service in Docker. VaaS login and subscriptions are the service's DEVELOPMENT MOCKS. Everything else (ZIP
upload and install, PHP execution, server-to-server HTTP, PostgreSQL persistence, WooCommerce orders) is real.

Prerequisites:  docker compose up -d  (service)  +  bash scripts/wp_local_setup.sh  (WordPress)
Run:            python scripts/wp_integration_test.py
Output:         docs/phase2/wp_integration_results.json
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

import httpx
from cryptography.hazmat.primitives import serialization

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.core.security import sign_webhook  # noqa: E402
from app.integrations.bigship_vaas.mock_subscriptions import subscription_event  # noqa: E402
from app.modules.plugin_management.signing import release_message, verify  # noqa: E402

API = "http://localhost:18100"
WP = "http://localhost:18180"
MERCHANT = f"WPRUN{int(time.time())}"  # fresh mock merchant per run: assertions never depend on earlier runs
RESULTS: list[dict[str, Any]] = []


def env_file(path: Path) -> dict[str, str]:
    out = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip('"')
    return out


SVC = env_file(ROOT / ".env")
WPENV = env_file(ROOT / "connectors/woocommerce/local/.env")


def step(name: str, ok: bool, **detail: Any) -> None:
    RESULTS.append({"step": name, "ok": bool(ok), **detail})
    print(("PASS " if ok else "FAIL ") + name + (f"  {detail}" if detail and not ok else ""))
    if not ok:
        raise SystemExit(finish(failed=True))


def finish(failed: bool = False) -> int:
    out = ROOT / "docs" / "phase2" / "wp_integration_results.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"run_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "mocked": ["VaaS merchant login", "VaaS subscriptions"],
                               "passed": not failed, "steps": RESULTS}, indent=2), encoding="utf-8")
    print(f"\n{'FAILED' if failed else 'ALL PASSED'}: {sum(r['ok'] for r in RESULTS)}/{len(RESULTS)} steps -> {out.relative_to(ROOT)}")
    return 1 if failed else 0


def sql(query: str) -> str:
    return subprocess.run(["docker", "exec", "bsc-postgres-1", "psql", "-U", "bsc", "-d", "bsc", "-At", "-c", query],
                          capture_output=True, text=True, check=True).stdout.strip()


def wpcli(*args: str) -> str:
    r = subprocess.run(["docker", "compose", "-f", str(ROOT / "connectors/woocommerce/local/docker-compose.yml"), "--env-file",
                        str(ROOT / "connectors/woocommerce/local/.env"), "run", "--rm", "-T", "wpcli", "wp", *args],
                       capture_output=True, text=True, env={**__import__("os").environ, "MSYS_NO_PATHCONV": "1"})
    return r.stdout.strip()


def mock_vaas(product: str, status: str = "active") -> dict[str, Any]:
    secret = json.loads(SVC["BSC_VAAS_WEBHOOK_SECRETS"])[0].encode()
    event = subscription_event(merchant_ref=MERCHANT, product_code=product, status=status)
    body = json.dumps(event, separators=(",", ":")).encode()
    r = httpx.post(f"{API}/api/v1/webhooks/vaas", content=body, headers={"X-BSC-Signature": sign_webhook(body, secret), "Content-Type": "application/json"})
    return r.json()


def merchant_api(method: str, path: str, **kw: Any) -> httpx.Response:
    return httpx.request(method, f"{API}/api/v1{path}", headers={"Authorization": f"Bearer mock-merchant:{MERCHANT}"}, timeout=15, **kw)


def wp_login(client: httpx.Client, user: str, password: str) -> None:
    client.get(f"{WP}/wp-login.php")
    r = client.post(f"{WP}/wp-login.php", data={"log": user, "pwd": password, "wp-submit": "Log In", "testcookie": "1",
                                                "redirect_to": f"{WP}/wp-admin/"}, follow_redirects=False)
    assert r.status_code == 302, f"login failed for {user}: {r.status_code}"


def form_nonce(html: str, action: str) -> str:
    block = re.search(rf'value="bigship_checkout_{action}".*?name="_wpnonce" value="([0-9a-f]+)"', html, re.S)
    if not block:
        raise AssertionError(f"nonce for {action} not found")
    return block.group(1)


def admin_page(client: httpx.Client) -> str:
    return client.get(f"{WP}/wp-admin/admin.php?page=bigship-checkout").text


def place_store_api_order(label: str) -> dict[str, Any]:
    """Guest order through the WooCommerce Store API, the backend of the Checkout Block."""
    with httpx.Client(timeout=30) as shopper:
        cart = shopper.get(f"{WP}/?rest_route=/wc/store/v1/cart")
        nonce = cart.headers.get("Nonce") or cart.headers.get("nonce")
        product_id = int(wpcli("wc", "product", "list", "--user=admin", "--sku=BSC-TEST-1", "--field=id"))
        h = {"Nonce": nonce}
        add = shopper.post(f"{WP}/?rest_route=/wc/store/v1/cart/add-item", json={"id": product_id, "quantity": 1}, headers=h)
        assert add.status_code in (200, 201), add.text[:300]
        addr = {"first_name": "Test", "last_name": "Shopper", "address_1": "1 Test Street", "city": "Mumbai", "state": "MH",
                "postcode": "400001", "country": "IN", "email": "shopper@example.test", "phone": "9000000000"}
        t0 = time.perf_counter()
        r = shopper.post(f"{WP}/?rest_route=/wc/store/v1/checkout", json={"billing_address": addr, "shipping_address": addr,
                                                                          "payment_method": "cod"}, headers=h)
        elapsed = round((time.perf_counter() - t0) * 1000)
        body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
        return {"label": label, "status": r.status_code, "order_id": body.get("order_id"), "order_status": body.get("status"),
                "payment_method": body.get("payment_method"), "checkout_ms": elapsed}


def place_classic_order(label: str, classic_page: str) -> dict[str, Any]:
    """Guest order through the classic [woocommerce_checkout] shortcode form (wc-ajax=checkout)."""
    with httpx.Client(timeout=30, follow_redirects=True) as shopper:
        product_id = int(wpcli("wc", "product", "list", "--user=admin", "--sku=BSC-TEST-1", "--field=id"))
        shopper.get(f"{WP}/?add-to-cart={product_id}")
        page = shopper.get(f"{WP}/{classic_page}/").text
        nonce = re.search(r'name="woocommerce-process-checkout-nonce" value="([0-9a-f]+)"', page)
        assert nonce, "classic checkout nonce not found"
        gateways = sorted(set(re.findall(r'name="payment_method" value="([a-z_]+)"', page)))
        data = {"billing_first_name": "Classic", "billing_last_name": "Shopper", "billing_country": "IN", "billing_address_1": "1 Test Street",
                "billing_city": "Mumbai", "billing_state": "MH", "billing_postcode": "400001", "billing_phone": "9000000000",
                "billing_email": "classic@example.test", "payment_method": "cod", "terms": "1",
                "woocommerce-process-checkout-nonce": nonce.group(1), "_wp_http_referer": f"/{classic_page}/"}
        t0 = time.perf_counter()
        r = shopper.post(f"{WP}/?wc-ajax=checkout", data=data)
        elapsed = round((time.perf_counter() - t0) * 1000)
        body = r.json()
        return {"label": label, "result": body.get("result"), "gateways_offered": gateways, "checkout_ms": elapsed,
                "order_received": "order-received" in str(body.get("redirect", ""))}


def main() -> int:
    # ---- 0. preconditions --------------------------------------------------------------------------------------
    step("service ready", httpx.get(f"{API}/health/ready").json().get("status") == "ready")
    step("wordpress reachable", httpx.get(f"{WP}/wp-login.php").status_code == 200)
    if "bigship-checkout" in wpcli("plugin", "list", "--field=name"):
        # Real uninstall (runs uninstall.php, which revokes the BigShip connection) to start from a clean slate.
        connected_before = sql("select count(*) from stores where site_url = 'http://localhost:18180' and connection_status = 'connected'")
        wpcli("plugin", "uninstall", "bigship-checkout", "--deactivate")
        connected_after = sql("select count(*) from stores where site_url = 'http://localhost:18180' and connection_status = 'connected'")
        step("uninstall of previous copy revokes its BigShip connection", connected_after == "0",
             connected_before=connected_before, connected_after=connected_after)
    step("fresh state: plugin not installed", "bigship-checkout" not in wpcli("plugin", "list", "--field=name"))

    # ---- 1. mock purchase + authorised ZIP download ---------------------------------------------------------------
    step("MOCK VaaS: purchase ADDRESS_FILL", mock_vaas("ADDRESS_FILL")["status"] in ("processed", "ignored"))
    tok = merchant_api("POST", "/plugins/download-token", json={}).json()
    zip_resp = httpx.get(tok["download_url"], timeout=30)
    zip_bytes = zip_resp.content
    pub = base64.b64encode(serialization.load_pem_private_key(SVC["BSC_PLUGIN_SIGNING_PRIVATE_KEY"].replace("\\n", "\n").encode(), None)
                           .public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)).decode()
    verify(pub, release_message("bigship-checkout", "woocommerce", tok["version"], hashlib.sha256(zip_bytes).hexdigest()), tok["signature"])
    step("download ZIP via single-use token; SHA-256 + Ed25519 signature verified",
         zip_resp.status_code == 200 and hashlib.sha256(zip_bytes).hexdigest() == tok["sha256"], version=tok["version"], bytes=len(zip_bytes))
    step("download token is single-use", httpx.get(tok["download_url"]).status_code == 410)
    before = sql("select count(*) from plugin_installations where site_url = 'http://localhost:18180' and status <> 'DISCONNECTED'")
    step("download did not create or activate an installation", before == "0")

    admin = httpx.Client(timeout=30)
    wp_login(admin, "admin", WPENV["WP_ADMIN_PASSWORD"])

    # ---- 2. upload + install + activate through WP Admin ----------------------------------------------------------
    up_page = admin.get(f"{WP}/wp-admin/plugin-install.php?tab=upload").text
    nonce = re.search(r'id="_wpnonce" name="_wpnonce" value="([0-9a-f]+)"', up_page).group(1)
    r = admin.post(f"{WP}/wp-admin/update.php?action=upload-plugin",
                   data={"_wpnonce": nonce, "_wp_http_referer": "/wp-admin/plugin-install.php?tab=upload", "install-plugin-submit": "Install Now"},
                   files={"pluginzip": (f"bigship-checkout-v{tok['version']}.zip", zip_bytes, "application/zip")})
    step("upload ZIP through WP Admin and install", "Plugin installed successfully" in r.text)
    act = re.search(r'href="([^"]*action=activate[^"]*bigship-checkout[^"]*)"', r.text).group(1).replace("&amp;", "&")
    act_url = act if act.startswith("http") else f"{WP}/wp-admin/{act.lstrip('/')}"
    r = admin.get(act_url, follow_redirects=True)
    step("activate plugin (activation hook)", "Plugin activated" in r.text or "activate=true" in str(r.url))
    reg = sql("select status, plugin_version, supports_classic, supports_blocks, coalesce(hpos_enabled::text,'null') from plugin_installations "
              "where site_url = 'http://localhost:18180' order by created_at desc limit 1")
    step("activation registered the installation (REGISTERED, unbound)", reg.startswith(f"REGISTERED|{tok['version']}"), row=reg)

    page = admin_page(admin)
    compat_ok = all(m == "OK" for m in re.findall(r'data-check="[a-z_]+".*?bsc-badge bsc-(?:ok|bad)">([^<]+)<', page, re.S))
    step("compatibility checks pass in WP Admin", compat_ok and "Connect BigShip Account" in page)

    # ---- 3. CSRF and permission checks ----------------------------------------------------------------------------
    r = admin.post(f"{WP}/wp-admin/admin-post.php", data={"action": "bigship_checkout_connect"})
    step("CSRF: connect without nonce rejected", r.status_code in (400, 403) or "link you followed has expired" in r.text, status=r.status_code)
    sub = httpx.Client(timeout=30)
    wp_login(sub, "subscriber1", WPENV["WP_SUBSCRIBER_PASSWORD"])
    r = sub.get(f"{WP}/wp-admin/admin.php?page=bigship-checkout")
    step("permissions: subscriber cannot open BigShip settings", r.status_code == 403 or "not allowed" in r.text.lower())
    r = sub.post(f"{WP}/wp-admin/admin-post.php", data={"action": "bigship_checkout_disconnect", "_wpnonce": form_nonce(page, "connect")})
    step("permissions: subscriber cannot run BigShip actions", r.status_code in (400, 403))

    # ---- 4. connect -> MOCK VaaS consent -> callback -> token exchange -> sync -> heartbeat -> activation -------
    t0 = time.perf_counter()
    r = admin.post(f"{WP}/wp-admin/admin-post.php", data={"action": "bigship_checkout_connect", "_wpnonce": form_nonce(page, "connect"),
                                                         "_wp_http_referer": "/wp-admin/admin.php?page=bigship-checkout"}, follow_redirects=False)
    authorize_url = r.headers.get("location", "")
    step("Connect button redirects to the BigShip (mock VaaS) consent screen", r.status_code == 302 and authorize_url.startswith(f"{API}/dev/mock-vaas/connect"))
    browser = httpx.Client(timeout=30)
    consent = browser.get(authorize_url)
    csrf = re.search(r'name=csrf value="([^"]+)"', consent.text).group(1)
    req_id = re.search(r'name=connect_request_id value="([^"]+)"', consent.text).group(1)
    step("consent screen shows store and is labelled MOCK", "http://localhost:18180" in consent.text and "MOCK VaaS" in consent.text)
    r = browser.post(f"{API}/dev/mock-vaas/connect", data={"csrf": csrf, "connect_request_id": req_id, "merchant_ref": MERCHANT,
                                                          "store_name": "Local WooCommerce", "decision": "approve"}, follow_redirects=False)
    callback = r.headers.get("location", "")
    step("merchant authorises; browser redirected to WP callback with code+state",
         r.status_code == 303 and callback.startswith(f"{WP}/wp-admin/admin.php?page=bigship-checkout&code="))
    r = admin.get(callback, follow_redirects=True)
    connect_ms = round((time.perf_counter() - t0) * 1000)
    page = r.text
    step("WP exchanged the code server-side and shows Connected + ACTIVE",
         "Connected" in page and re.search(r'id="bsc-installation-state">ACTIVE<', page) is not None, connect_flow_ms=connect_ms)
    step("integration checklist passed (client + server checks)", "Integration test passed" in page or "integration test passed" in page)
    step("no credentials rendered in admin HTML", "bscr_" not in page and "eyJ" not in page)
    stored = wpcli("option", "get", "bigship_checkout_credentials")
    step("credentials stored encrypted in wp_options", bool(stored) and "bscr_" not in stored and "access_token" not in stored)
    cards = re.findall(r'data-product="([A-Z_]+)">.*?<p class="bsc-badges">(.*?)</p>', page, re.S)
    card = {code: re.sub(r"<[^>]+>", "|", html) for code, html in cards}
    # From v0.2.0 the plugin bundles Address Fill and the backend implements it ("Available"); it is not active on checkout
    # here because the merchant has not enabled it. v0.1.0 bundled nothing ("Implementation pending").
    expected_impl = "Implementation pending" if tok["version"] == "0.1.0" else "Available"
    step(f"product cards: Address Fill purchased + licence valid + {expected_impl.lower()} + not active on checkout",
         "Purchased" in card["ADDRESS_FILL"] and "Licence valid" in card["ADDRESS_FILL"] and expected_impl in card["ADDRESS_FILL"]
         and "Not active on checkout" in card["ADDRESS_FILL"])
    step("product cards: Address Intelligence and CX Risk not purchased",
         "Not purchased" in card["ADDRESS_INTELLIGENCE"] and "Not purchased" in card["CX_RISK"])

    stores = merchant_api("GET", "/stores").json()["items"]
    store = next(s for s in stores if s["site_url"] == "http://localhost:18180")
    store["id"] = str(uuid.UUID(store["id"]))  # validated before use in local inspection queries
    insts = merchant_api("GET", "/plugins/installations").json()
    inst = next(i for i in insts["items"] if i["site_url"] == "http://localhost:18180")
    step("backend: store connected, installation ACTIVE + healthy, capabilities recorded",
         store["connection_status"] == "connected" and inst["status"] == "ACTIVE" and inst["health"] == "healthy",
         capabilities=inst["capabilities"], wp=inst["wp_version"], wc=inst["wc_version"], php=inst["php_version"])
    hb_at = sql(f"select coalesce(last_heartbeat_at::text, '') from stores where id = '{store['id']}'")
    step("backend: heartbeat recorded", bool(hb_at.strip()), last_heartbeat_at=hb_at)
    audit = sql(f"select string_agg(action, ',' order by occurred_at) from audit_logs where store_id = '{store['id']}'")
    step("backend: audit trail recorded", "connect.token_issued" in audit and "plugin.activation" in audit, actions=audit)

    # ---- 5. new purchase reaches the plugin without reinstall -----------------------------------------------------
    mock_vaas("CX_RISK")
    page = admin_page(admin)
    r = admin.post(f"{WP}/wp-admin/admin-post.php", data={"action": "bigship_checkout_sync", "_wpnonce": form_nonce(page, "sync")}, follow_redirects=True)
    cx = re.search(r'data-product="CX_RISK">.*?<p class="bsc-badges">(.*?)</p>', r.text, re.S).group(1)
    step("MOCK VaaS purchase of CX Risk appears after sync (no reinstall)", "Purchased" in cx and "Synchronised" in r.text)

    # ---- 6. normal checkout keeps working (Blocks Store API + classic) ------------------------------------------
    classic_slug = "classic-checkout"
    if not wpcli("post", "list", "--post_type=page", f"--name={classic_slug}", "--field=ID"):
        wpcli("post", "create", "--post_type=page", "--post_status=publish", f"--post_name={classic_slug}", "--post_title=Classic Checkout",
              "--post_content=[woocommerce_checkout]")
    o1 = place_store_api_order("connected/blocks-store-api")
    step("checkout (Blocks / Store API) works while connected; COD unchanged", o1["status"] == 200 and o1["payment_method"] == "cod", **o1)
    o2 = place_classic_order("connected/classic", classic_slug)
    step("checkout (Classic) works while connected; COD offered", o2["result"] == "success" and "cod" in o2["gateways_offered"], **o2)

    subprocess.run(["docker", "stop", "bsc-api-1"], capture_output=True, check=True)
    try:
        o3 = place_store_api_order("bigship-down/blocks-store-api")
        step("BigShip API DOWN: Blocks checkout still completes", o3["status"] == 200, **o3)
        o4 = place_classic_order("bigship-down/classic", classic_slug)
        step("BigShip API DOWN: Classic checkout still completes", o4["result"] == "success", **o4)
        page = admin_page(admin)
        r = admin.post(f"{WP}/wp-admin/admin-post.php", data={"action": "bigship_checkout_sync", "_wpnonce": form_nonce(page, "sync")}, follow_redirects=True)
        step("BigShip API DOWN: admin shows graceful failure, still connected locally",
             "Synchronisation failed" in r.text and "Connected" in r.text)
    finally:
        subprocess.run(["docker", "start", "bsc-api-1"], capture_output=True, check=True)
        for _ in range(60):
            try:
                if httpx.get(f"{API}/health/ready", timeout=2).status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            time.sleep(1)

    # ---- 7. deactivate / reactivate -----------------------------------------------------------------------------
    plugins = admin.get(f"{WP}/wp-admin/plugins.php").text
    deact = re.search(r'href="(plugins\.php\?action=deactivate[^"]*bigship-checkout[^"]*)"', plugins).group(1).replace("&amp;", "&")
    admin.get(f"{WP}/wp-admin/{deact}", follow_redirects=True)
    st = sql(f"select status from plugin_installations where store_id = '{store['id']}'")
    step("WP deactivation -> backend INACTIVE (credentials kept)", st == "INACTIVE")
    plugins = admin.get(f"{WP}/wp-admin/plugins.php").text
    react = re.search(r'href="(plugins\.php\?action=activate[^"]*bigship-checkout[^"]*)"', plugins).group(1).replace("&amp;", "&")
    admin.get(f"{WP}/wp-admin/{react}", follow_redirects=True)
    st = sql(f"select status from plugin_installations where store_id = '{store['id']}'")
    step("WP reactivation -> authenticated heartbeat restores ACTIVE", st == "ACTIVE")

    # ---- 8. disconnect -> revoked ----------------------------------------------------------------------------------
    page = admin_page(admin)
    r = admin.post(f"{WP}/wp-admin/admin-post.php", data={"action": "bigship_checkout_disconnect", "_wpnonce": form_nonce(page, "disconnect")}, follow_redirects=True)
    step("Disconnect in WP Admin", "Disconnected" in r.text and "Connect BigShip Account" in r.text)
    store_after = merchant_api("GET", f"/stores/{store['id']}").json()
    fam = sql(f"select string_agg(status, ',') from refresh_token_families where store_id = '{store['id']}'")
    inst_status = sql(f"select status from plugin_installations where store_id = '{store['id']}'")
    step("backend: store disconnected, all credential families revoked, installation DISCONNECTED",
         store_after["connection_status"] == "disconnected" and set(fam.split(",")) == {"revoked"} and inst_status == "DISCONNECTED", families=fam)
    step("WP: credentials removed from wp_options", wpcli("option", "get", "bigship_checkout_credentials") == "")
    o5 = place_store_api_order("disconnected/blocks-store-api")
    step("checkout works after disconnect", o5["status"] == 200, **o5)
    return finish()


if __name__ == "__main__":
    sys.exit(main())
