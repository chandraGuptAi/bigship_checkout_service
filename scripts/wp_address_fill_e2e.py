"""Real end-to-end test of Address Fill (Phase 3) in the local WordPress + WooCommerce, driven by a real browser.

    python scripts/wp_address_fill_e2e.py   ->  docs/phase3/wp_address_fill_results.json, docs/phase3/screenshots/*.png

Real: WordPress 7.x, WooCommerce 11.x, the plugin ZIPs (v0.1.0 installed, then upgraded to v0.2.0 through WP Admin),
PHP execution, server-to-server HTTP to the Python service in Docker, PostgreSQL (RLS) persistence, Chromium running
the widget JavaScript on Checkout Blocks and Classic Checkout, real WooCommerce orders.
MOCKED: VaaS merchant login and subscriptions, and the OTP provider (codes are read from the service's dev-only inbox).
All data is synthetic.

Prerequisites: docker compose up -d (service) + bash scripts/wp_local_setup.sh (WordPress) + both ZIPs built and
v0.2.0 published (scripts/build_plugin_zip.py, scripts/publish_release.py).
"""

from __future__ import annotations

import json
import os
import re
import secrets
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(ROOT / ".playwright"))
from playwright.sync_api import Page, sync_playwright  # noqa: E402

import scripts.wp_integration_test as p2  # noqa: E402  (reuses the Phase 2 helpers: wpcli, sql, mock VaaS, login)

API, WP = p2.API, p2.WP
MERCHANT = f"AFRUN{int(time.time())}"  # fresh mock merchant per run
OUT = ROOT / "docs" / "phase3"
SHOTS = OUT / "screenshots"
RESULTS: list[dict[str, Any]] = []
NOTICE = "2026-11-v1"


class Recorder:
    """Browser-side evidence for a page: BigShip/WordPress REST responses with timings, failed requests, console messages.

    Kept in memory (last 300 events) and dumped only when a step fails, so a flaky failure arrives with the network trace
    instead of just a timeout.
    """

    def __init__(self, page: Page, label: str) -> None:
        self.label, self.events = label, []
        page.on("response", self._response)
        page.on("requestfailed", lambda r: self._add("requestfailed", url=r.url[:160], error=r.failure))
        page.on("console", lambda m: self._add("console", type=m.type, text=m.text[:200]) if m.type in ("error", "warning") else None)

    def _add(self, kind: str, **kw: Any) -> None:
        self.events.append({"t": round(time.time(), 2), "kind": kind, **kw})
        del self.events[:-300]

    def _response(self, r: Any) -> None:
        if "bigship-checkout/v1" in r.url or "wc/store" in r.url or "wc-ajax" in r.url:
            t = r.request.timing
            self._add("response", method=r.request.method, url=r.url.split("?")[0][-90:], status=r.status,
                      ms=round(t["responseEnd"]) if t.get("responseEnd", -1) > 0 else None)


RECORDERS: list[Recorder] = []
RUN_STARTED = time.time()


def attach(page: Page, label: str = "page") -> Page:
    RECORDERS.append(Recorder(page, f"{label}#{len(RECORDERS)}"))
    return page


def api_access_summary(since_s: float) -> dict[str, Any]:
    """Service-side view: 5xx/4xx and the slowest requests since ``since_s`` ago (access log, no payloads)."""
    r = subprocess.run(["docker", "logs", "bsc-api-1", "--since", f"{int(since_s)}s"], capture_output=True, text=True)
    rows = []
    for line in (r.stdout + r.stderr).splitlines():
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if d.get("logger") == "app.access":
            c = d.get("ctx", {})
            rows.append({"route": c.get("route"), "method": c.get("method"), "status": c.get("status"), "ms": c.get("duration_ms")})
    slow = sorted(rows, key=lambda x: -(x["ms"] or 0))[:8]
    return {"requests": len(rows), "5xx": [x for x in rows if (x["status"] or 0) >= 500], "slowest": slow,
            "max_ms": max((x["ms"] or 0 for x in rows), default=0)}


def diagnose(name: str) -> dict[str, Any]:
    diag: dict[str, Any] = {"failed_step": name, "af_backoff_transient": p2.wpcli("transient", "get", "bigship_checkout_af_backoff") or None,
                            "api": api_access_summary(time.time() - RUN_STARTED + 30),
                            "browser": {rec.label: rec.events[-40:] for rec in RECORDERS}}
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "wp_address_fill_failure_diagnostics.json").write_text(json.dumps(diag, indent=2), encoding="utf-8")
    return diag


def step(name: str, ok: bool, **detail: Any) -> None:
    RESULTS.append({"step": name, "ok": bool(ok), **detail})
    print(("PASS " if ok else "FAIL ") + name + (f"  {detail}" if detail and not ok else ""))
    if not ok:
        try:
            d = diagnose(name)
            print("DIAGNOSTICS", json.dumps({k: d[k] for k in ("af_backoff_transient", "api")}))
        except Exception as exc:  # noqa: BLE001  diagnostics must never mask the real failure
            print("diagnostics unavailable:", type(exc).__name__)
        raise SystemExit(finish(failed=True))


def finish(failed: bool = False) -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "wp_address_fill_results.json").write_text(json.dumps({
        "run_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "mocked": ["VaaS merchant login", "VaaS subscriptions", "OTP provider (dev inbox)"],
        "real": ["WordPress", "WooCommerce", "plugin ZIP install + upgrade", "Chromium", "PostgreSQL (RLS)", "WooCommerce orders"],
        "passed": not failed, "steps": RESULTS}, indent=2), encoding="utf-8")
    print(f"\n{'FAILED' if failed else 'ALL PASSED'}: {sum(r['ok'] for r in RESULTS)}/{len(RESULTS)} steps")
    return 1 if failed else 0


def mock_vaas(product: str, status: str = "active", **kw: Any) -> dict[str, Any]:
    from app.core.security import sign_webhook
    from app.integrations.bigship_vaas.mock_subscriptions import subscription_event

    secret = json.loads(p2.SVC["BSC_VAAS_WEBHOOK_SECRETS"])[0].encode()
    body = json.dumps(subscription_event(merchant_ref=MERCHANT, product_code=product, status=status, **kw), separators=(",", ":")).encode()
    return httpx.post(f"{API}/api/v1/webhooks/vaas", content=body, headers={"X-BSC-Signature": sign_webhook(body, secret), "Content-Type": "application/json"}).json()


def merchant_api(method: str, path: str, **kw: Any) -> httpx.Response:
    return httpx.request(method, f"{API}/api/v1{path}", headers={"Authorization": f"Bearer mock-merchant:{MERCHANT}", **kw.pop("headers", {})}, timeout=15, **kw)


def wp_eval(php: str) -> str:
    return p2.wpcli("eval", php)


def upload_zip(admin: httpx.Client, zip_path: Path) -> str:
    page = admin.get(f"{WP}/wp-admin/plugin-install.php?tab=upload").text
    nonce = re.search(r'id="_wpnonce" name="_wpnonce" value="([0-9a-f]+)"', page).group(1)
    r = admin.post(f"{WP}/wp-admin/update.php?action=upload-plugin",
                   data={"_wpnonce": nonce, "_wp_http_referer": "/wp-admin/plugin-install.php?tab=upload", "install-plugin-submit": "Install Now"},
                   files={"pluginzip": (zip_path.name, zip_path.read_bytes(), "application/zip")})
    return r.text


def connect(admin: httpx.Client) -> None:
    page = p2.admin_page(admin)
    r = admin.post(f"{WP}/wp-admin/admin-post.php", data={"action": "bigship_checkout_connect", "_wpnonce": p2.form_nonce(page, "connect"),
                                                         "_wp_http_referer": "/wp-admin/admin.php?page=bigship-checkout"}, follow_redirects=False)
    browser = httpx.Client(timeout=30)
    consent = browser.get(r.headers["location"])
    csrf = re.search(r'name=csrf value="([^"]+)"', consent.text).group(1)
    req_id = re.search(r'name=connect_request_id value="([^"]+)"', consent.text).group(1)
    r = browser.post(f"{API}/dev/mock-vaas/connect", data={"csrf": csrf, "connect_request_id": req_id, "merchant_ref": MERCHANT,
                                                          "store_name": "Local WooCommerce", "decision": "approve"}, follow_redirects=False)
    admin.get(r.headers["location"], follow_redirects=True)


def admin_action(admin: httpx.Client, action: str) -> str:
    page = p2.admin_page(admin)
    return admin.post(f"{WP}/wp-admin/admin-post.php", data={"action": f"bigship_checkout_{action}", "_wpnonce": p2.form_nonce(page, action)},
                      follow_redirects=True).text


def otp_code(phone10: str) -> str:
    for _ in range(20):
        r = httpx.get(f"{API}/dev/mock-otp/inbox", params={"phone": phone10})
        if r.status_code == 200:
            return r.json()["code"]
        time.sleep(0.3)
    raise AssertionError("no code in the mock OTP inbox")


def product_id() -> int:
    return int(p2.wpcli("wc", "product", "list", "--user=admin", "--sku=BSC-TEST-1", "--field=id"))


def open_checkout(page: Page, path: str = "/checkout/") -> None:
    if not getattr(page, "_bs_recorded", False):
        attach(page)
        page._bs_recorded = True  # type: ignore[attr-defined]
    page.goto(f"{WP}/?add-to-cart={product_id()}")
    page.goto(f"{WP}{path}")


def otp_login(page: Page, phone10: str, shot: str | None = None) -> None:
    page.wait_for_selector("#bigship-af-phone", timeout=20000)
    page.fill("#bigship-af-phone", phone10)
    if shot:
        page.screenshot(path=str(SHOTS / f"{shot}-phone.png"), full_page=False)
    page.click("#bigship-af-send")
    page.wait_for_selector("#bigship-af-code", timeout=15000)
    page.fill("#bigship-af-code", otp_code(phone10))
    if shot:
        page.screenshot(path=str(SHOTS / f"{shot}-otp.png"), full_page=False)
    page.click("#bigship-af-verify")


def order_id_from(page: Page) -> int:
    try:
        page.wait_for_url(re.compile(r".*order-received.*"), timeout=30000)
    except Exception:
        page.screenshot(path=str(SHOTS / "zz-order-failure.png"), full_page=True)
        notices = page.eval_on_selector_all(".wc-block-components-notice-banner, .woocommerce-error, .wc-block-components-validation-error",
                                            "els => els.map(e => e.textContent.trim())")
        step("order placement", False, url=page.url, notices=notices)
    return int(re.search(r"order-received/(\d+)", page.url).group(1))


def order_meta(order_id: int) -> str:
    return wp_eval(f'echo (string) wc_get_order({int(order_id)})->get_meta("_bigship_address_fill");')


def place_blocks_order(page: Page) -> int:
    # Let the Blocks data store finish pushing customer data before submitting, as a real shopper's pace would.
    # The push is debounced (~1 s after the last edit), so "network idle" alone can return before it starts.
    page.wait_for_timeout(1500)
    page.wait_for_function(
        "() => { const s = window.wp && wp.data && wp.data.select; return !!s && !s('wc/store/cart').isCustomerDataUpdating()"
        " && s('wc/store/checkout').getCheckoutStatus() === 'idle'; }", timeout=15000)
    page.wait_for_load_state("networkidle")
    page.wait_for_selector(".wc-block-components-checkout-place-order-button:not([disabled])", timeout=15000)
    with page.expect_response(lambda r: "wc/store/v1/checkout" in r.url and r.request.method == "POST", timeout=30000) as resp:
        page.click(".wc-block-components-checkout-place-order-button")
    if resp.value.status != 200:
        step("Blocks Store API checkout", False, status=resp.value.status, body=resp.value.text()[:400])
    return order_id_from(page)


def fill_blocks_manually(page: Page, a: dict[str, str]) -> None:
    page.fill("#email", "shopper.af@example.test")
    page.select_option("#billing-country", "IN")
    for k in ("first_name", "last_name", "address_1", "city", "postcode", "phone"):
        page.fill(f"#billing-{k}", a[k])
    page.select_option("#billing-state", a["state"])
    page.wait_for_timeout(800)


def bigship_jwts_in(html: str) -> list[str]:
    """JWTs in the page whose payload was issued by BigShip. WooCommerce's own Store API Cart-Token is ignored."""
    import base64
    from urllib.parse import unquote

    found = []
    for tok in re.findall(r"eyJ[A-Za-z0-9_-]+\.(eyJ[A-Za-z0-9_-]+)\.[A-Za-z0-9_-]*", unquote(html)):
        try:
            payload = base64.urlsafe_b64decode(tok + "=" * (-len(tok) % 4)).decode("utf-8", "replace")
        except ValueError:
            continue
        if "bigship-checkout-service" in payload or "bsc-connector" in payload:
            found.append(tok[:12])
    return found


def store_id_for_site() -> str:
    stores = merchant_api("GET", "/stores").json()["items"]
    return str(uuid.UUID(next(s for s in stores if s["site_url"] == WP and s["connection_status"] == "connected")["id"]))


def main() -> int:
    SHOTS.mkdir(parents=True, exist_ok=True)
    step("service ready", httpx.get(f"{API}/health/ready").json().get("status") == "ready")
    step("wordpress reachable", httpx.get(f"{WP}/wp-login.php").status_code == 200)
    v1, v2 = ROOT / "dist/bigship-checkout-v0.1.0.zip", ROOT / "dist/bigship-checkout-v0.2.0.zip"
    step("both release artifacts present (v0.1.0 preserved)", v1.exists() and v2.exists())

    # ---- 1. clean slate, install v0.1.0, connect ------------------------------------------------------------------
    if "bigship-checkout" in p2.wpcli("plugin", "list", "--field=name"):
        p2.wpcli("plugin", "uninstall", "bigship-checkout", "--deactivate")
    step("MOCK VaaS: purchase ADDRESS_FILL", mock_vaas("ADDRESS_FILL")["status"] in ("processed", "ignored"))
    admin = httpx.Client(timeout=30)
    p2.wp_login(admin, "admin", p2.WPENV["WP_ADMIN_PASSWORD"])
    html = upload_zip(admin, v1)
    act = re.search(r'href="([^"]*action=activate[^"]*bigship-checkout[^"]*)"', html).group(1).replace("&amp;", "&")
    admin.get(act if act.startswith("http") else f"{WP}/wp-admin/{act.lstrip('/')}", follow_redirects=True)
    connect(admin)
    sid = store_id_for_site()
    st = p2.sql(f"select status, plugin_version from plugin_installations where store_id = '{sid}'")
    step("v0.1.0 installed, connected and ACTIVE", st == "ACTIVE|0.1.0", row=st)
    upd = httpx.get(f"{API}/api/v1/plugins/update-check", params={"current_version": "0.1.0"}).status_code
    step("update metadata endpoint requires the store credential", upd == 401)

    # ---- 2. upgrade to v0.2.0 through WP Admin (replace current with uploaded) -----------------------------------
    html = upload_zip(admin, v2)
    m = re.search(r'href="([^"]*overwrite=update-plugin[^"]*)"', html)
    step("WP Admin offers 'replace current with uploaded' for the upgrade", m is not None)
    r = admin.get(f"{WP}/wp-admin/{m.group(1).replace('&amp;', '&').lstrip('/')}", follow_redirects=True)
    step("upgrade applied in WordPress", "Plugin updated successfully" in r.text or "updated successfully" in r.text.lower())
    if p2.wpcli("plugin", "get", "bigship-checkout", "--field=status") != "active":
        p2.wpcli("plugin", "activate", "bigship-checkout")
    step("plugin now reports v0.2.0", p2.wpcli("plugin", "get", "bigship-checkout", "--field=version") == "0.2.0")
    admin_action(admin, "heartbeat")
    st = p2.sql(f"select status, plugin_version from plugin_installations where store_id = '{sid}'")
    step("connection survived the upgrade; backend sees v0.2.0 and ACTIVE", st == "ACTIVE|0.2.0", row=st)

    # ---- 3. merchant enables Address Fill; plugin syncs ------------------------------------------------------------
    cfg = merchant_api("GET", f"/stores/{sid}/config")
    r = merchant_api("PATCH", f"/stores/{sid}/config", headers={"If-Match": cfg.headers["etag"]},
                     json={"modules": {"ADDRESS_FILL": {"enabled": True}}})
    step("merchant enables Address Fill (server-side config)", r.status_code == 200 and r.json()["modules"]["ADDRESS_FILL"]["operational"] is True)
    page_html = admin_action(admin, "sync")
    card = re.search(r'data-product="ADDRESS_FILL">.*?<p class="bsc-badges">(.*?)</p>', page_html, re.S).group(1)
    ai = re.search(r'data-product="ADDRESS_INTELLIGENCE">.*?<p class="bsc-badges">(.*?)</p>', page_html, re.S).group(1)
    step("admin: Address Fill Available + Active on checkout; Address Intelligence still pending",
         "Available" in card and "Active on checkout" in card and "Implementation pending" in ai)
    step("activation checklist still passes with Address Fill hooks (checkout_unaffected semantics)",
         "Integration test passed" in admin_action(admin, "test") or "Integration test passed" in p2.admin_page(admin))

    phone = "99" + f"{secrets.randbelow(10**8):08d}"
    manual = {"first_name": "Meera", "last_name": "Iyer", "address_1": "Flat 21, Sea Breeze Apartments", "city": "Mumbai",
              "postcode": "400050", "phone": phone, "state": "MH"}

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        # ---- 4. Checkout Blocks: new customer, OTP, manual entry, opt-in save, real order ----------------------
        ctx = browser.new_context(viewport={"width": 1280, "height": 1000})
        page = ctx.new_page()
        open_checkout(page)
        page.wait_for_selector("#bigship-af:not([hidden])", timeout=20000)
        html = page.content()
        cfg_keys = set(page.evaluate("Object.keys(window.BigShipAF)"))
        step("Blocks: widget rendered; no BigShip token or session in page source or JS config",
             "bscs_" not in html and "bscr_" not in html and not bigship_jwts_in(html)
             and cfg_keys == {"rest", "token", "mode", "hasSession", "retrieval", "store", "i18n"}, config_keys=sorted(cfg_keys))
        otp_login(page, phone, shot="01-blocks")
        page.wait_for_selector("#bigship-af-save", timeout=15000)
        step("Blocks: OTP verified via mock provider; new customer has no saved addresses", "No saved addresses" in page.inner_text("#bigship-af"))
        cookies = {c["name"]: c for c in ctx.cookies()}
        step("session cookie is HttpOnly + SameSite=Lax and invisible to JavaScript",
             cookies["bigship_af"]["httpOnly"] and cookies["bigship_af"]["sameSite"] == "Lax" and cookies["bigship_af_cs"]["httpOnly"]
             and "bigship_af" not in page.evaluate("document.cookie"))
        step("save checkbox is unticked by default (explicit consent)", page.is_checked("#bigship-af-save") is False)
        with page.expect_response(lambda r: "/af/save" in r.url):
            page.check("#bigship-af-save")
        fill_blocks_manually(page, manual)
        oid1 = place_blocks_order(page)
        meta1 = order_meta(oid1)
        step("Blocks: real order placed with manual address; saved with consent", meta1 == "manual+saved", order_id=oid1, meta=meta1)
        n_addr = p2.sql(f"select count(*) from customer_addresses where origin_store_id = '{sid}' and status = 'active'")
        n_cons = p2.sql(f"select count(*) from customer_consents where store_id = '{sid}' and status = 'active' and notice_version = '{NOTICE}'")
        line1_plain = p2.sql(f"select count(*) from customer_addresses where origin_store_id = '{sid}' and line1_enc like '%Sea Breeze%'")
        step("backend: address stored encrypted, consent recorded", n_addr == "1" and n_cons == "1" and line1_plain == "0")

        # ---- 5. Blocks: returning customer via trusted session (no OTP), autofill, order ----------------------
        session_cookie = [c for c in ctx.cookies() if c["name"] == "bigship_af"]
        ctx2 = browser.new_context(viewport={"width": 1280, "height": 1000})
        ctx2.add_cookies(session_cookie)  # same browser identity for BigShip, fresh WooCommerce session (empty form)
        page2 = ctx2.new_page()
        open_checkout(page2)
        page2.wait_for_selector("#bigship-af-use", timeout=20000)
        page2.screenshot(path=str(SHOTS / "02-blocks-saved-addresses.png"))
        step("Blocks: trusted session recognised without OTP; saved address listed (masked)",
             "Sea Breeze" not in page2.inner_text("#bigship-af") and "400050" in page2.inner_text("#bigship-af"))
        step("Blocks: form empty before autofill", page2.input_value("#billing-address_1") == "")
        page2.click("#bigship-af-use")
        page2.wait_for_function("document.querySelector('#billing-address_1') && document.querySelector('#billing-address_1').value !== ''", timeout=15000)
        page2.wait_for_timeout(800)
        filled = {k: page2.input_value(f"#billing-{k}") for k in ("first_name", "last_name", "address_1", "city", "postcode", "phone")}
        filled["state"] = page2.input_value("#billing-state")
        page2.screenshot(path=str(SHOTS / "03-blocks-autofilled.png"))
        step("Blocks: billing fields autofilled from the vault via wc/store/cart",
             filled["address_1"] == manual["address_1"] and filled["postcode"] == "400050" and filled["state"] == "MH" and filled["first_name"] == "Meera",
             filled=filled)
        page2.fill("#email", "shopper.af@example.test")
        oid2 = place_blocks_order(page2)
        meta2 = order_meta(oid2)
        billing = wp_eval(f'$o = wc_get_order({oid2}); echo $o->get_billing_address_1() . "|" . $o->get_billing_postcode();')
        step("Blocks: real order placed with the autofilled saved address", meta2 == "saved" and billing == f"{manual['address_1']}|400050",
             order_id=oid2, meta=meta2)

        # ---- 6. Classic Checkout: OTP at this store, autofill, edit, save, order -------------------------------
        blocks_page = p2.wpcli("option", "get", "woocommerce_checkout_page_id")
        classic_id = p2.wpcli("post", "list", "--post_type=page", "--name=classic-checkout", "--field=ID")
        if not classic_id:
            classic_id = p2.wpcli("post", "create", "--post_type=page", "--post_status=publish", "--post_name=classic-checkout",
                                  "--post_title=Classic Checkout", "--post_content=[woocommerce_checkout]", "--porcelain")
        p2.wpcli("option", "update", "woocommerce_checkout_page_id", classic_id)
        try:
            ctx3 = browser.new_context(viewport={"width": 1280, "height": 1100})
            page3 = ctx3.new_page()
            open_checkout(page3, "/classic-checkout/")
            page3.wait_for_selector("#bigship-af:not([hidden])", timeout=20000)
            time.sleep(31)  # the per-phone resend cooldown (30 s) applies across checkouts of the same store
            otp_login(page3, phone, shot="04-classic")
            page3.wait_for_selector("#bigship-af-use", timeout=15000)
            page3.click("#bigship-af-use")
            page3.wait_for_function("document.querySelector('#billing_address_1').value !== ''", timeout=15000)
            page3.wait_for_timeout(1500)
            classic = {k: page3.input_value(f"#billing_{k}") for k in ("first_name", "address_1", "city", "postcode", "state", "country")}
            page3.screenshot(path=str(SHOTS / "05-classic-autofilled.png"), full_page=True)
            step("Classic: billing fields autofilled (country + state select + text fields)",
                 classic["address_1"] == manual["address_1"] and classic["state"] == "MH" and classic["country"] == "IN" and classic["postcode"] == "400050",
                 filled=classic)
            page3.fill("#billing_address_2", "Tower B, Gate 2")  # customer edits the filled address
            page3.fill("#billing_email", "classic.af@example.test")
            with page3.expect_response(lambda r: "/af/save" in r.url):
                page3.check("#bigship-af-save")
            page3.wait_for_timeout(1500)  # let update_checkout settle
            terms = page3.query_selector("#terms")
            if terms:
                terms.check()
            page3.click("#place_order")
            oid3 = order_id_from(page3)
            meta3 = order_meta(oid3)
            n_addr = p2.sql(f"select count(*) from customer_addresses where origin_store_id = '{sid}' and status = 'active'")
            step("Classic: real order with edited address; source 'edited', edited version saved as a second address",
                 meta3 == "edited+saved" and n_addr == "2", order_id=oid3, meta=meta3, addresses=n_addr)
        finally:
            p2.wpcli("option", "update", "woocommerce_checkout_page_id", blocks_page)

        # ---- 7. CSRF and isolation in the real WordPress REST routes --------------------------------------------
        rest = f"{WP}/wp-json/bigship-checkout/v1/af/otp/send"
        no_token = httpx.post(rest, json={"phone": phone})
        cs_cookie = {c["name"]: c["value"] for c in ctx.cookies() if c["name"] == "bigship_af_cs"}
        wrong_token = httpx.post(rest, json={"phone": phone}, cookies=cs_cookie, headers={"X-BigShip-AF-Token": "0" * 64})
        step("CSRF: REST proxy rejects missing or forged tokens", no_token.status_code == 403 and wrong_token.status_code == 403)
        page.goto(f"{WP}/checkout/")
        token = page.evaluate("window.BigShipAF && window.BigShipAF.token")
        evil = httpx.post(rest, json={"phone": phone}, cookies=cs_cookie, headers={"X-BigShip-AF-Token": token or "", "Origin": "https://evil.example"})
        step("CSRF: cross-origin request with a valid token is rejected", evil.status_code == 403)
        other = browser.new_context()
        po = other.new_page()
        open_checkout(po)
        otp_login(po, "98" + f"{secrets.randbelow(10**8):08d}")
        po.wait_for_selector("#bigship-af-save", timeout=15000)
        step("isolation: a different verified phone sees none of this customer's addresses", "No saved addresses" in po.inner_text("#bigship-af"))
        other.close()

        # ---- 8. consent revocation from checkout ("forget my saved addresses") ---------------------------------
        # Deterministic: the widget must have finished loading the customer's addresses (the list request completed) before
        # the button exists; the click is bound to the /af/forget response; only then is the confirmation text awaited.
        page2.goto(f"{WP}/?add-to-cart={product_id()}")
        with page2.expect_response(lambda r: "/af/addresses" in r.url and r.request.method == "GET", timeout=30000) as listing:
            page2.goto(f"{WP}/checkout/")
        step("consent revocation precondition: saved addresses loaded with an active consent",
             listing.value.status == 200 and listing.value.json().get("has_consent") is True, status=listing.value.status)
        page2.wait_for_selector("#bigship-af-forget", state="visible", timeout=20000)
        with page2.expect_response(lambda r: "/af/forget" in r.url, timeout=30000) as forget:
            page2.click("#bigship-af-forget")
        step("consent revocation request accepted by the store REST proxy",
             forget.value.status == 200 and forget.value.json().get("ok") is True, status=forget.value.status)
        page2.wait_for_selector("text=Your saved addresses were removed", timeout=15000)
        n_addr = p2.sql(f"select count(*) from customer_addresses where origin_store_id = '{sid}' and status = 'active'")
        wiped = p2.sql(f"select count(*) from customer_addresses where origin_store_id = '{sid}' and status = 'deleted' and line1_enc is null")
        step("consent revocation erases the saved addresses (wiped tombstones)", n_addr == "0" and wiped == "2", active=n_addr, wiped=wiped)

        # ---- 9. usage metering ----------------------------------------------------------------------------------
        usage = merchant_api("GET", f"/stores/{sid}/usage").json()["products"]["ADDRESS_FILL"]["sandbox"]
        counts = {k: v["merchant_used"] for k, v in usage.items()}
        step("usage metered: otp_send, customer_login, address_retrieval, address_confirmation",
             counts.get("otp_send", 0) >= 3 and counts.get("customer_login", 0) >= 3 and counts.get("address_retrieval", 0) >= 2
             and counts.get("address_confirmation", 0) >= 3, counts=counts)

        # ---- 10. entitlement expiry: widget disappears, checkout continues -------------------------------------
        mock_vaas("ADDRESS_FILL", status="expired")
        admin_action(admin, "sync")
        ctx4 = browser.new_context()
        p4 = ctx4.new_page()
        open_checkout(p4)
        p4.wait_for_selector(".wc-block-checkout", timeout=20000)
        p4.wait_for_timeout(1000)
        step("subscription expired: no Address Fill widget on checkout", p4.query_selector("#bigship-af") is None)
        fill_blocks_manually(p4, {**manual, "phone": "9000000000"})
        oid4 = place_blocks_order(p4)
        step("subscription expired: normal order still completes", oid4 > 0 and order_meta(oid4) == "", order_id=oid4)
        ctx4.close()
        mock_vaas("ADDRESS_FILL", status="active")
        admin_action(admin, "sync")

        # ---- 11. backend outage: fail-open on both checkouts --------------------------------------------------
        p2.wpcli("transient", "delete", "bigship_checkout_af_backoff")
        subprocess.run(["docker", "stop", "bsc-api-1"], capture_output=True, check=True)
        try:
            ctx5 = browser.new_context()
            p5 = ctx5.new_page()
            open_checkout(p5)
            p5.wait_for_selector("#bigship-af-phone", timeout=20000)
            p5.fill("#bigship-af-phone", "9" + f"{secrets.randbelow(10**9):09d}")
            p5.click("#bigship-af-send")
            p5.wait_for_selector("text=Quick address fill is unavailable", timeout=20000)
            p5.screenshot(path=str(SHOTS / "06-blocks-backend-down-fallback.png"))
            fill_blocks_manually(p5, {**manual, "phone": "9000000001"})
            oid5 = place_blocks_order(p5)
            step("BigShip API DOWN: widget falls back, Blocks order completes", oid5 > 0, order_id=oid5)
            o6 = p2.place_classic_order("af/bigship-down/classic", "classic-checkout")
            step("BigShip API DOWN: Classic order completes", o6["result"] == "success", **o6)
            backoff = p2.wpcli("transient", "get", "bigship_checkout_af_backoff")
            step("circuit breaker set: widget hidden on following page loads while BigShip is down", backoff == "1")
        finally:
            subprocess.run(["docker", "start", "bsc-api-1"], capture_output=True, check=True)
            for _ in range(60):
                try:
                    if httpx.get(f"{API}/health/ready", timeout=2).status_code == 200:
                        break
                except httpx.HTTPError:
                    pass
                time.sleep(1)
        browser.close()

    # ---- 12. admin screenshot and final state ------------------------------------------------------------------
    p2.wpcli("transient", "delete", "bigship_checkout_af_backoff")
    n_orders = int(p2.wpcli("wc", "shop_order", "list", "--user=admin", "--format=count"))
    step("real WooCommerce orders exist", n_orders >= 5, orders=n_orders)
    return finish()


if __name__ == "__main__":
    sys.exit(main())
