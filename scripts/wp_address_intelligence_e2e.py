"""Real end-to-end test of Address Intelligence (Phase 4H) in the local WordPress + WooCommerce, driven by Chromium.

    python scripts/wp_address_intelligence_e2e.py   ->  docs/phase4/wp_address_intelligence_results.json, docs/phase4/screenshots/*.png

Real: WordPress, WooCommerce (HPOS on, then off), the plugin ZIPs (v0.2.0 installed with Address Fill data, then upgraded
to v0.3.0 through WP Admin), PHP, server-to-server HTTP to the Python service in Docker, PostgreSQL (RLS), Chromium
running the checkout JavaScript on Checkout Blocks and Classic Checkout, wp-admin order screens, real WooCommerce orders.
MOCKED: VaaS merchant login and subscriptions, and the OTP provider (dev inbox). Postal reference = the SYNTHETIC fixture
(never official data). External address providers stay disabled. All data is synthetic.

Prerequisites: docker compose up -d (service, migrated to 0008) + bash scripts/wp_local_setup.sh + dist/*.zip for v0.2.0
and v0.3.0 + the synthetic dataset active (python -m scripts.postal_dataset import ... --activate).
"""

from __future__ import annotations

import json
import re
import secrets
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import httpx
from playwright.sync_api import Page, sync_playwright

import scripts.wp_address_fill_e2e as af
import scripts.wp_integration_test as p2

ROOT = Path(__file__).resolve().parents[1]
API, WP = p2.API, p2.WP
MERCHANT = f"AIRUN{int(time.time())}"
OTHER_MERCHANT = f"AIOTHER{int(time.time())}"
OUT = ROOT / "docs" / "phase4"
SHOTS = OUT / "screenshots"
RESULTS: list[dict[str, Any]] = []
INSTALLED_VERSION = "0.3.0"


def finish(failed: bool = False) -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    passed = sum(r["ok"] for r in RESULTS)
    (OUT / "wp_address_intelligence_results.json").write_text(json.dumps({
        "run_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "mocked": ["VaaS merchant login", "VaaS subscriptions", "OTP provider (dev inbox)", "postal reference = synthetic fixture"],
        "real": ["WordPress", "WooCommerce (HPOS on and off)", "plugin ZIP install + upgrade", "Chromium", "PostgreSQL (RLS)", "WooCommerce orders"],
        "passed": not failed, "passed_steps": passed, "total_steps": len(RESULTS), "steps": RESULTS}, indent=2), encoding="utf-8")
    print(f"\n{'FAILED' if failed else 'ALL PASSED'}: {passed}/{len(RESULTS)} steps")
    return 1 if failed else 0


def step(name: str, ok: bool, **detail: Any) -> None:
    RESULTS.append({"step": name, "ok": bool(ok), **detail})
    print(("PASS " if ok else "FAIL ") + name + (f"  {detail}" if detail and not ok else ""))
    if not ok:
        raise SystemExit(finish(failed=True))


# The Address Fill helpers report through these module globals; point them at this run.
af.step, af.finish, af.RESULTS, af.MERCHANT, af.SHOTS, af.OUT = step, finish, RESULTS, MERCHANT, SHOTS, OUT


def merchant_api(method: str, path: str, merchant: str | None = None, **kw: Any) -> httpx.Response:
    return httpx.request(method, f"{API}/api/v1{path}", headers={"Authorization": f"Bearer mock-merchant:{merchant or MERCHANT}",
                                                                 **kw.pop("headers", {})}, timeout=20, **kw)


def eval_php(php: str) -> str:
    return p2.wpcli("eval", php)


def sql(q: str) -> str:
    return p2.sql(q)


def ai_meta(order_id: int) -> dict[str, Any]:
    raw = eval_php(f'echo wp_json_encode( wc_get_order({int(order_id)})->get_meta("_bigship_address_intelligence") );')
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def enable(sid: str, product: str, settings: dict[str, Any] | None = None, enabled: bool = True) -> httpx.Response:
    cfg = merchant_api("GET", f"/stores/{sid}/config")
    body: dict[str, Any] = {"enabled": enabled}
    if settings:
        body["settings"] = settings
    return merchant_api("PATCH", f"/stores/{sid}/config", headers={"If-Match": cfg.headers["etag"]}, json={"modules": {product: body}})


def product_card(html: str, code: str) -> str:
    m = re.search(rf'data-product="{code}">.*?<p class="bsc-badges">(.*?)</p>', html, re.S)
    return m.group(1) if m else ""


def clear_backoffs() -> None:
    for t in ("bigship_checkout_ai_backoff", "bigship_checkout_af_backoff"):
        p2.wpcli("transient", "delete", t)


def sync_and_wait(admin: httpx.Client) -> str:
    return af.admin_action(admin, "sync")


def ai_panel_status(page: Page, timeout: int = 25000) -> str:
    page.wait_for_selector("#bigship-ai-status", timeout=timeout)
    return page.get_attribute("#bigship-ai-status", "data-status") or ""


def blocks_fill(page: Page, a: dict[str, str]) -> None:
    af.fill_blocks_manually(page, a)


def blocks_order(page: Page) -> int:
    return af.place_blocks_order(page)


def admin_browser_login(page: Page) -> None:
    page.goto(f"{WP}/wp-login.php")
    page.fill("#user_login", "admin")
    page.fill("#user_pass", p2.WPENV["WP_ADMIN_PASSWORD"])
    page.click("#wp-submit")
    page.wait_for_url(re.compile(r".*/wp-admin/.*"), timeout=20000)


def order_edit_url(order_id: int, hpos: bool = True) -> str:
    return f"{WP}/wp-admin/admin.php?page=wc-orders&action=edit&id={order_id}" if hpos else f"{WP}/wp-admin/post.php?post={order_id}&action=edit"


def classic_checkout_fill(page: Page, a: dict[str, str]) -> None:
    page.select_option("#billing_country", "IN")
    for k in ("first_name", "last_name", "address_1", "address_2", "city", "postcode", "phone"):
        page.fill(f"#billing_{k}", a.get(k, ""))
    page.select_option("#billing_state", a["state"])
    page.fill("#billing_email", "ai.shopper@example.test")


def place_classic(page: Page) -> int:
    page.wait_for_timeout(1500)
    terms = page.query_selector("#terms")
    if terms:
        terms.check()
    page.click("#place_order")
    return af.order_id_from(page)


def main() -> int:  # noqa: C901, PLR0915  (one linear scenario, kept in order on purpose)
    SHOTS.mkdir(parents=True, exist_ok=True)
    step("service ready", httpx.get(f"{API}/health/ready").json().get("status") == "ready")
    step("wordpress reachable", httpx.get(f"{WP}/wp-login.php").status_code == 200)
    zips = {v: ROOT / f"dist/bigship-checkout-v{v}.zip" for v in ("0.1.0", "0.2.0", "0.3.0")}
    step("v0.1.0, v0.2.0 and v0.3.0 artifacts present (older ones preserved)", all(z.exists() for z in zips.values()))
    rel = sql("select version, production_ready, signature is not null from plugin_releases where version = '0.3.0'")
    step("v0.3.0 registered locally, signed, NOT production-ready", rel == "0.3.0|f|t", row=rel)
    import hashlib

    zip_sha = hashlib.sha256(zips["0.3.0"].read_bytes()).hexdigest()
    step("the registered v0.3.0 artifact is exactly the ZIP being installed (checksum equal)",
         sql("select sha256 from plugin_releases where version = '0.3.0'") == zip_sha == zips["0.3.0"].with_name(zips["0.3.0"].name + ".sha256").read_text().split()[0],
         sha256=zip_sha)
    ds = sql("select kind from postal_datasets where status = 'active'")
    step("postal reference: only the SYNTHETIC fixture is active (no official dataset exists)", ds == "synthetic_fixture", kind=ds)

    # ---- 1. install v0.2.0 with Address Fill data ------------------------------------------------------------------
    if "bigship-checkout" in p2.wpcli("plugin", "list", "--field=name"):
        p2.wpcli("plugin", "uninstall", "bigship-checkout", "--deactivate")
    clear_backoffs()
    step("MOCK VaaS: purchase ADDRESS_FILL only", af.mock_vaas("ADDRESS_FILL")["status"] in ("processed", "ignored"))
    admin = httpx.Client(timeout=30)
    p2.wp_login(admin, "admin", p2.WPENV["WP_ADMIN_PASSWORD"])
    html = af.upload_zip(admin, zips["0.2.0"])
    act = re.search(r'href="([^"]*action=activate[^"]*bigship-checkout[^"]*)"', html).group(1).replace("&amp;", "&")
    admin.get(act if act.startswith("http") else f"{WP}/wp-admin/{act.lstrip('/')}", follow_redirects=True)
    af.connect(admin)
    sid = af.store_id_for_site()
    step("v0.2.0 installed, connected", p2.wpcli("plugin", "get", "bigship-checkout", "--field=version") == "0.2.0")
    step("merchant enables Address Fill", enable(sid, "ADDRESS_FILL").status_code == 200)
    af.admin_action(admin, "sync")
    af.admin_action(admin, "heartbeat")
    phone = "99" + f"{secrets.randbelow(10**8):08d}"
    manual = {"first_name": "Meera", "last_name": "Iyer", "address_1": "Flat 21, Sea Breeze Apartments", "address_2": "Hill Road",
              "city": "Mumbai", "postcode": "400050", "phone": phone, "state": "MH"}
    hpos = eval_php('echo \\Automattic\\WooCommerce\\Utilities\\OrderUtil::custom_orders_table_usage_is_enabled() ? "yes" : "no";')
    step("HPOS (custom order tables) is ON for the main run", hpos == "yes", hpos=hpos)

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        ctx = browser.new_context(viewport={"width": 1280, "height": 1000})
        page = ctx.new_page()
        af.open_checkout(page)
        page.wait_for_selector("#bigship-af:not([hidden])", timeout=20000)
        af.otp_login(page, phone)
        page.wait_for_selector("#bigship-af-save", timeout=15000)
        with page.expect_response(lambda r: "/af/save" in r.url):
            page.check("#bigship-af-save")
        af.fill_blocks_manually(page, manual)
        oid0 = af.place_blocks_order(page)
        step("v0.2.0: Address Fill order placed, address saved with consent", af.order_meta(oid0) == "manual+saved", order_id=oid0)
        before = sql(f"select count(*), md5(string_agg(line1_enc, '|' order by id)), min(status) from customer_addresses where origin_store_id = '{sid}'")
        consents_before = sql(f"select count(*) from customer_consents where store_id = '{sid}' and status = 'active'")
        inst_before = sql(f"select installation_uid, status from plugin_installations where store_id = '{sid}'")
        cfg_before = merchant_api("GET", f"/stores/{sid}/config").json()
        af_cookie = [c for c in ctx.cookies() if c["name"] == "bigship_af"]
        ctx.close()
        step("pre-upgrade snapshot recorded (address, consent, installation, configuration)", before.startswith("1|") and consents_before == "1")

        # ---- 2. upgrade v0.2.0 -> v0.3.0 through WP Admin ----------------------------------------------------------
        html = af.upload_zip(admin, zips["0.3.0"])
        m = re.search(r'href="([^"]*overwrite=update-plugin[^"]*)"', html)
        step("WP Admin offers 'replace current with uploaded' for the upgrade", m is not None)
        r = admin.get(f"{WP}/wp-admin/{m.group(1).replace('&amp;', '&').lstrip('/')}", follow_redirects=True)
        step("upgrade applied in WordPress", "updated successfully" in r.text.lower())
        if p2.wpcli("plugin", "get", "bigship-checkout", "--field=status") != "active":
            p2.wpcli("plugin", "activate", "bigship-checkout")
        step("plugin now reports v0.3.0", p2.wpcli("plugin", "get", "bigship-checkout", "--field=version") == INSTALLED_VERSION)
        af.admin_action(admin, "heartbeat")
        af.admin_action(admin, "sync")
        st = sql(f"select status, plugin_version from plugin_installations where store_id = '{sid}'")
        step("connection preserved: same store, backend sees v0.3.0 and ACTIVE", st == f"ACTIVE|{INSTALLED_VERSION}" and af.store_id_for_site() == sid, row=st)
        step("installation identity preserved", sql(f"select installation_uid, status from plugin_installations where store_id = '{sid}'")
             .split("|")[0] == inst_before.split("|")[0])
        ents = merchant_api("GET", f"/stores/{sid}/entitlements").json()["products"]
        step("entitlements preserved: Address Fill still operational; Address Intelligence available but not purchased",
             ents["ADDRESS_FILL"]["operational"] is True and ents["ADDRESS_INTELLIGENCE"]["implementation_ready"] is True
             and ents["ADDRESS_INTELLIGENCE"]["reason"] == "not_purchased")
        cfg_after = merchant_api("GET", f"/stores/{sid}/config").json()
        step("Address Fill configuration preserved",
             cfg_after["modules"]["ADDRESS_FILL"]["settings"] == cfg_before["modules"]["ADDRESS_FILL"]["settings"]
             and cfg_after["modules"]["ADDRESS_FILL"]["enabled"] is True)
        step("customer addresses and consent preserved (ciphertext unchanged)",
             sql(f"select count(*), md5(string_agg(line1_enc, '|' order by id)), min(status) from customer_addresses where origin_store_id = '{sid}'") == before
             and sql(f"select count(*) from customer_consents where store_id = '{sid}' and status = 'active'") == consents_before)
        card = product_card(p2.admin_page(admin), "ADDRESS_INTELLIGENCE")
        step("admin: Address Intelligence is Available (no longer 'Implementation pending') but Not purchased",
             "Available" in card and "Not purchased" in card and "Implementation pending" not in card, card=re.sub(r"<[^>]+>", " ", card)[:200])

        # ---- 3. Address Fill without Address Intelligence ---------------------------------------------------------
        ctx = browser.new_context(viewport={"width": 1280, "height": 1000})
        ctx.add_cookies(af_cookie)
        page = ctx.new_page()
        af.open_checkout(page)
        page.wait_for_selector("#bigship-af-use", timeout=20000)
        page.wait_for_timeout(1500)
        step("Address Fill WITHOUT Address Intelligence: AF widget works after the upgrade (trusted session), no AI panel",
             page.query_selector("#bigship-ai") is None and "400050" in page.inner_text("#bigship-af"))
        page.click("#bigship-af-use")
        page.wait_for_function("document.querySelector('#billing-address_1') && document.querySelector('#billing-address_1').value !== ''", timeout=15000)
        step("saved address autofills on v0.3.0", page.input_value("#billing-address_1") == manual["address_1"])
        ctx.close()

        # ---- 4. purchase + enable Address Intelligence ------------------------------------------------------------
        step("MOCK VaaS: purchase ADDRESS_INTELLIGENCE", af.mock_vaas("ADDRESS_INTELLIGENCE")["status"] in ("processed", "ignored"))
        r = enable(sid, "ADDRESS_INTELLIGENCE")
        step("merchant enables Address Intelligence (advisory settings only)",
             r.status_code == 200 and r.json()["modules"]["ADDRESS_INTELLIGENCE"]["operational"] is True
             and r.json()["modules"]["ADDRESS_INTELLIGENCE"]["settings"]["block_checkout_on_low_quality"] is False)
        bad = enable(sid, "ADDRESS_INTELLIGENCE", {"block_checkout_on_low_quality": True})
        step("strict blocking cannot be enabled (advisory mode is pinned)", bad.status_code == 422)
        page_html = sync_and_wait(admin)
        card_ai, card_af, card_cx = (product_card(page_html, c) for c in ("ADDRESS_INTELLIGENCE", "ADDRESS_FILL", "CX_RISK"))
        step("admin: Address Intelligence + Address Fill Active on checkout; CX Risk still pending",
             "Active on checkout" in card_ai and "Active on checkout" in card_af and "Implementation pending" in card_cx)
        step("activation checklist passes with both modules' hooks (AI never hooks checkout validation)",
             "Integration test passed" in af.admin_action(admin, "test") or "Integration test passed" in p2.admin_page(admin))
        usage0 = merchant_api("GET", f"/stores/{sid}/usage").json()["products"].get("ADDRESS_INTELLIGENCE", {})

        # ---- 5. Checkout Blocks: advisory feedback, suggestion applied only on click ------------------------------
        ctx = browser.new_context(viewport={"width": 1280, "height": 1100})
        page = ctx.new_page()
        af.open_checkout(page)
        page.wait_for_selector("#bigship-af:not([hidden])", timeout=20000)
        html = page.content()
        cfg_keys = set(page.evaluate("Object.keys(window.BigShipAI)"))
        step("Blocks: BOTH products on one checkout; no BigShip token/session in page source or either JS config",
             "bscs_" not in html and "bscr_" not in html and not af.bigship_jwts_in(html) and cfg_keys == {"rest", "token", "mode", "debounce", "i18n"}
             and "aria-live" in html, config_keys=sorted(cfg_keys))
        weak = {**manual, "address_1": "Flat 21, Sea Breeze Apartments", "address_2": "Hill Road", "city": "Mumbay", "phone": "9000000011"}
        blocks_fill(page, weak)
        status = ai_panel_status(page)
        suggestions = page.eval_on_selector_all("#bigship-ai-suggestions .bigship-ai__use", "els => els.map(e => e.dataset.field)")
        step("Blocks: panel shows an advisory status and a city suggestion; the typed city is NOT changed",
             status in ("NEEDS_ATTENTION", "INCOMPLETE", "HIGH_QUALITY") and "city" in suggestions and page.input_value("#billing-city") == "Mumbay",
             status=status, suggestions=suggestions)
        page.screenshot(path=str(SHOTS / "10-blocks-ai-suggestion.png"), full_page=False)
        page.focus('.bigship-ai__use[data-field="city"]')
        page.keyboard.press("Enter")  # keyboard-operable
        page.wait_for_function("document.querySelector('#billing-city').value === 'Mumbai'", timeout=10000)
        step("Blocks: suggestion applied only after the customer's (keyboard) click; others untouched",
             page.input_value("#billing-address_1") == weak["address_1"] and page.input_value("#billing-postcode") == "400050")
        page.screenshot(path=str(SHOTS / "11-blocks-ai-applied.png"), full_page=False)
        page.wait_for_timeout(2500)  # the next debounced check first reports what the customer did with the suggestions
        outcome = sql(f"select suggestion_outcome from address_assessments where store_id = '{sid}' and source = 'checkout' "
                      f"and suggestion_outcome is not null order by created_at desc limit 1")
        step("Blocks: the customer's choice is reported to BigShip (partially_accepted/accepted) before the next check",
             outcome in ("accepted", "partially_accepted"), outcome=outcome)

        # stale-response protection: the first request is held back 4 s, a newer one is made, the newer result wins
        page.evaluate("""() => { const orig = window.fetch; let n = 0;
            window.fetch = function (u) { const p = orig.apply(this, arguments);
              if (String(u).includes('/ai/assess') && n++ === 0) { return p.then(r => new Promise(res => setTimeout(() => res(r), 4000))); }
              return p; }; window.__aiCalls = () => n; }""")
        page.fill("#billing-address_1", "near temple")
        page.fill("#billing-address_2", "")
        page.fill("#billing-city", "Pune")
        page.wait_for_timeout(2600)
        page.fill("#billing-address_1", manual["address_1"])
        page.fill("#billing-address_2", "Hill Road, Bandra West")
        page.fill("#billing-city", "Mumbai")
        page.wait_for_timeout(7500)
        final = page.get_attribute("#bigship-ai-status", "data-status") if page.query_selector("#bigship-ai-status") else None
        step("Blocks: stale response ignored; the panel reflects the LATEST address", final == "HIGH_QUALITY",
             final=final, calls=page.evaluate("window.__aiCalls()"))
        page.screenshot(path=str(SHOTS / "12-blocks-ai-latest-wins.png"), full_page=False)

        # a deliberately weak order for the merchant workflow, then a normal order with the applied suggestion
        page.fill("#billing-address_1", "near temple")
        page.fill("#billing-address_2", "")
        page.fill("#billing-city", "Pune")
        page.wait_for_function("document.querySelector('#bigship-ai-status') && document.querySelector('#bigship-ai-status').dataset.status !== 'HIGH_QUALITY'",
                               timeout=25000)
        page.fill("#email", "ai.shopper@example.test")
        weak_order = blocks_order(page)
        meta = ai_meta(weak_order)
        step("Blocks: real order placed even though the address is weak (advisory only, never blocks); result stored via WC_Order meta",
             weak_order > 0 and meta.get("status") in ("needs_attention", "incomplete") and meta.get("review_id"), order_id=weak_order, meta=meta)
        row = sql(f"select quality_status, source, rule_version, reference_dataset_version, provider_status from address_assessments "
                  f"where store_id = '{sid}' and order_ref = '{weak_order}'")
        step("backend: order assessment persisted with rule version, PIN dataset version, provider status 'not_configured'",
             row.split("|")[1:] == ["order", "1.0.0", "synthetic-fixture-v2", "not_configured"], row=row)
        step("backend: address snapshot is encrypted at rest",
             sql(f"select count(*) from address_assessments where order_ref = '{weak_order}' and address_snapshot_enc like '%temple%'") == "0")
        ctx.close()

        # ---- 6. Classic Checkout ------------------------------------------------------------------------------------
        blocks_page = p2.wpcli("option", "get", "woocommerce_checkout_page_id")
        classic_id = p2.wpcli("post", "list", "--post_type=page", "--name=classic-checkout", "--field=ID")
        if not classic_id:
            classic_id = p2.wpcli("post", "create", "--post_type=page", "--post_status=publish", "--post_name=classic-checkout",
                                  "--post_title=Classic Checkout", "--post_content=[woocommerce_checkout]", "--porcelain")
        p2.wpcli("option", "update", "woocommerce_checkout_page_id", classic_id)
        try:
            ctx = browser.new_context(viewport={"width": 1280, "height": 1100})
            page = ctx.new_page()
            af.open_checkout(page, "/classic-checkout/")
            page.wait_for_selector("#bigship-af:not([hidden])", timeout=20000)
            classic_fill = {**manual, "address_1": "Flat 21, Sea Breeze Apartments", "address_2": "Hill Road", "city": "Mumbay", "phone": "9000000022"}
            classic_checkout_fill(page, classic_fill)
            status = ai_panel_status(page)
            sugg = page.eval_on_selector_all("#bigship-ai-suggestions .bigship-ai__use", "els => els.map(e => e.dataset.field)")
            step("Classic: panel shows advisory status + city suggestion; typed city unchanged until the customer clicks",
                 "city" in sugg and page.input_value("#billing_city") == "Mumbay", status=status, suggestions=sugg)
            page.screenshot(path=str(SHOTS / "13-classic-ai-suggestion.png"), full_page=True)
            page.click('.bigship-ai__use[data-field="city"]')
            page.wait_for_function("document.querySelector('#billing_city').value === 'Mumbai'", timeout=10000)
            page.click("#bigship-ai-keep")
            step("Classic: suggestion applied on click; 'keep as entered' available", page.input_value("#billing_postcode") == "400050")
            classic_order = place_classic(page)
            cmeta = ai_meta(classic_order)
            step("Classic: real order placed; assessment stored on the order", classic_order > 0 and bool(cmeta.get("assessment_id")), order_id=classic_order, meta=cmeta)
            ctx.close()

            # Mobile viewport: panel is usable at 375 px, no horizontal overflow.
            ctx = browser.new_context(viewport={"width": 375, "height": 800}, is_mobile=True)
            page = ctx.new_page()
            af.open_checkout(page, "/classic-checkout/")
            page.wait_for_selector("#bigship-af:not([hidden])", timeout=20000)
            classic_checkout_fill(page, classic_fill)
            ai_panel_status(page)
            overflow = page.evaluate("document.documentElement.scrollWidth > document.documentElement.clientWidth + 1")
            btn_h = page.eval_on_selector(".bigship-ai__use", "e => e.getBoundingClientRect().height")
            page.screenshot(path=str(SHOTS / "14-classic-ai-mobile.png"), full_page=True)
            step("mobile 375px: no horizontal overflow; tap targets >= 40px", overflow is False and btn_h >= 40, btn_height=btn_h)
            ctx.close()
        finally:
            p2.wpcli("option", "update", "woocommerce_checkout_page_id", blocks_page)

        # ---- 7. merchant order screen (HPOS) -----------------------------------------------------------------------
        actx = browser.new_context(viewport={"width": 1280, "height": 1200})
        ap = actx.new_page()
        admin_browser_login(ap)
        ap.goto(order_edit_url(weak_order))
        ap.wait_for_selector("#bigship-ai-order-panel", timeout=20000)
        score_txt = ap.inner_text("#bigship-ai-score")
        panel = ap.inner_text("#bigship-ai-order-panel")
        step("order screen (HPOS): score, category, reasons, recommended action, freshness/rules/dataset, advisory notice",
             score_txt.isdigit() and ap.inner_text("#bigship-ai-status") in ("Needs attention", "Incomplete") and "Recommended" in panel
             and "Assessed" in panel and "rules 1.0.0" in panel and "Test postal data" in panel and "Advisory only" in panel
             and ap.query_selector("#bigship-ai-reasons li") is not None and "PENDING REVIEW" in ap.inner_text("#bigship-ai-review-state").upper(),
             score=score_txt)
        ap.screenshot(path=str(SHOTS / "20-order-screen-panel.png"), full_page=False)
        ap.click('.bigship-ai-admin__btn[data-action="request_improvement"]')
        ap.wait_for_selector(".bigship-ai-admin__flash", timeout=20000)
        flash = ap.inner_text(".bigship-ai-admin__flash")
        hist = ap.inner_text("#bigship-ai-order-panel")
        ni = sql(f"select notification_status, actor_type from address_review_actions where action = 'request_improvement' and review_id = "
                 f"(select id from address_reviews where store_id = '{sid}' and order_ref = '{weak_order}')")
        step("review action 'request improvement' recorded; UI and backend both say NO message was sent",
             "does not message the customer" in flash and "no message was sent" in hist and ni == "not_sent|store", flash=flash, db=ni)
        ap.on("dialog", lambda d: d.accept())
        ap.click('.bigship-ai-admin__btn[data-action="record_correction"]')
        ap.wait_for_selector(".bigship-ai-admin__flash", timeout=20000)
        rs = sql(f"select state, version from address_reviews where store_id = '{sid}' and order_ref = '{weak_order}'")
        newa = sql(f"select count(*) from address_assessments where store_id = '{sid}' and order_ref = '{weak_order}' and source = 'review'")
        step("customer-confirmed correction recorded from the order screen: CORRECTED, new assessment linked, order untouched",
             rs == "CORRECTED|3" and newa == "1" and eval_php(f'echo wc_get_order({weak_order})->get_billing_address_1();') == "near temple", state=rs)
        ap.goto(order_edit_url(weak_order))
        ap.wait_for_selector("#bigship-ai-history", timeout=20000)
        history = ap.inner_text("#bigship-ai-history")
        step("review history visible on the order screen (open, request_improvement, record_correction)",
             all(x in history for x in ("open", "request_improvement", "record_correction")))
        ap.click('.bigship-ai-admin__btn[data-action="resolve"]')
        ap.wait_for_selector(".bigship-ai-admin__flash", timeout=20000)
        step("review resolved from the order screen", sql(f"select state from address_reviews where order_ref = '{weak_order}' and store_id = '{sid}'") == "RESOLVED")
        ap.screenshot(path=str(SHOTS / "21-order-screen-resolved.png"), full_page=False)
        actx.close()

        # ---- 8. authorisation -----------------------------------------------------------------------------------------
        rid = sql(f"select id from address_reviews where store_id = '{sid}' and order_ref = '{weak_order}'")
        state_before = sql(f"select state, version from address_reviews where id = '{rid}'")
        nonce_url = f"{WP}/wp-admin/admin-post.php?action=bigship_checkout_ai_review&order_id={weak_order}&do=cancel&review={rid}&version=9"
        anon = httpx.get(nonce_url, follow_redirects=False)
        sub = httpx.Client(timeout=30)
        p2.wp_login(sub, "subscriber1", p2.WPENV["WP_SUBSCRIBER_PASSWORD"])
        sub_r = sub.get(nonce_url + "&_wpnonce=" + "0" * 10, follow_redirects=False)
        step("admin action: anonymous request does nothing and a subscriber with a forged nonce gets 403; review unchanged",
             sub_r.status_code == 403 and sql(f"select state, version from address_reviews where id = '{rid}'") == state_before,
             anonymous_status=anon.status_code, subscriber_status=sub_r.status_code)
        rest = f"{WP}/wp-json/bigship-checkout/v1/ai/assess"
        no_token = httpx.post(rest, json={"address": {"address_1": "x", "postcode": "400050"}})
        page2 = browser.new_page()
        af.open_checkout(page2)
        page2.wait_for_selector("#bigship-ai", state="attached", timeout=20000)
        token = page2.evaluate("window.BigShipAI.token")
        cs_cookie = {c["name"]: c["value"] for c in page2.context.cookies() if c["name"] == "bigship_ai_cs"}
        evil = httpx.post(rest, json={"address": {"address_1": "x", "postcode": "400050"}}, cookies=cs_cookie,
                          headers={"X-BigShip-AI-Token": token, "Origin": "https://evil.example"})
        wrong = httpx.post(rest, json={"address": {}}, cookies=cs_cookie, headers={"X-BigShip-AI-Token": "0" * 64})
        step("CSRF: checkout REST proxy rejects missing token, forged token and cross-origin request",
             no_token.status_code == 403 and evil.status_code == 403 and wrong.status_code == 403)
        page2.close()
        aid = sql(f"select id from address_assessments where store_id = '{sid}' and order_ref = '{weak_order}' and source = 'order'")
        other = merchant_api("GET", f"/address-intelligence/assessments/{aid}", merchant=OTHER_MERCHANT)
        other_rev = merchant_api("GET", f"/address-intelligence/reviews/{rid}", merchant=OTHER_MERCHANT)
        other_list = merchant_api("GET", f"/address-intelligence/assessments?store_id={sid}", merchant=OTHER_MERCHANT)
        own = merchant_api("GET", f"/address-intelligence/assessments/{aid}")
        step("another merchant cannot read this store's assessments or reviews (404); the owner can",
             other.status_code == 404 and other_rev.status_code == 404 and other_list.status_code == 404 and own.status_code == 200)
        st = merchant_api("GET", "/address-intelligence/status").json()
        step("external providers disabled; deterministic validation operational", st["providers"] == [] and st["external_evidence_enabled"] is False
             and st["advisory_only"] is True and st["reference_is_test_data"] is True and st["production_reference_available"] is False)

        # ---- 9. missing postal reference data: reference unavailable, never "invalid PIN" ----------------------------
        sql("update postal_datasets set status = 'retired', retired_at = now() where status = 'active'")
        try:
            time.sleep(32)  # the API caches the active dataset for 30 s
            ctx = browser.new_context(viewport={"width": 1280, "height": 1100})
            page = ctx.new_page()
            af.open_checkout(page)
            page.wait_for_selector("#bigship-ai", state="attached", timeout=20000)
            blocks_fill(page, {**manual, "phone": "9000000033"})
            status = ai_panel_status(page)
            codes = page.eval_on_selector_all("#bigship-ai-reasons li", "els => els.map(e => e.dataset.code)") if page.query_selector("#bigship-ai-reasons") else []
            page.screenshot(path=str(SHOTS / "15-blocks-ai-reference-unavailable.png"), full_page=False)
            api_status = merchant_api("GET", "/address-intelligence/status").json()
            step("no postal dataset: reference reported unavailable; the customer is never told the PIN is invalid",
                 api_status["reference_available"] is False and not {"PIN_FORMAT_INVALID", "PIN_NOT_IN_REFERENCE", "PIN_STATE_MISMATCH"} & set(codes),
                 status=status, reason_codes=codes)
            ctx.close()
        finally:
            subprocess.run([sys.executable, "-m", "scripts.postal_dataset", "activate", "synthetic-fixture-v2"], cwd=ROOT, capture_output=True, check=True)
        step("synthetic dataset re-activated (atomic activation)", sql("select version from postal_datasets where status = 'active'") == "synthetic-fixture-v2")
        time.sleep(32)

        # ---- 10. Address Intelligence WITHOUT Address Fill ------------------------------------------------------------
        af.mock_vaas("ADDRESS_FILL", status="expired")
        sync_and_wait(admin)
        ctx = browser.new_context(viewport={"width": 1280, "height": 1100})
        page = ctx.new_page()
        af.open_checkout(page)
        page.wait_for_selector("#bigship-ai", state="attached", timeout=20000)
        page.wait_for_timeout(1000)
        blocks_fill(page, {**manual, "phone": "9000000044"})
        status = ai_panel_status(page)
        step("Address Intelligence WITHOUT Address Fill: AI panel works, AF widget absent",
             page.query_selector("#bigship-af") is None and status in ("HIGH_QUALITY", "NEEDS_ATTENTION", "INCOMPLETE"), status=status)
        page.fill("#email", "ai.only@example.test")
        ai_only_order = blocks_order(page)
        step("AI-only: real order completes with assessment meta, no Address Fill meta",
             ai_only_order > 0 and bool(ai_meta(ai_only_order).get("assessment_id")) and af.order_meta(ai_only_order) == "")
        ctx.close()
        af.mock_vaas("ADDRESS_FILL", status="active")
        sync_and_wait(admin)

        # ---- 11. subscription expiry of Address Intelligence -----------------------------------------------------------
        af.mock_vaas("ADDRESS_INTELLIGENCE", status="expired")
        sync_and_wait(admin)
        ctx = browser.new_context(viewport={"width": 1280, "height": 1100})
        page = ctx.new_page()
        af.open_checkout(page)
        page.wait_for_selector(".wc-block-checkout", timeout=20000)
        page.wait_for_timeout(1000)
        step("AI subscription expired: no AI panel on checkout (Address Fill still shown)",
             page.query_selector("#bigship-ai") is None and page.query_selector("#bigship-af") is not None)
        blocks_fill(page, {**manual, "phone": "9000000055"})
        page.fill("#email", "expired@example.test")
        expired_order = blocks_order(page)
        step("AI subscription expired: normal order still completes, no assessment attempted",
             expired_order > 0 and ai_meta(expired_order) == {} and sql(f"select count(*) from address_assessments where order_ref = '{expired_order}'") == "0")
        ctx.close()
        ap_ctx = browser.new_context(viewport={"width": 1280, "height": 1000})
        ap = ap_ctx.new_page()
        admin_browser_login(ap)
        ap.goto(order_edit_url(weak_order))
        ap.wait_for_selector("#bigship-ai-order-panel", timeout=20000)
        step("order screen stays usable after expiry (explains the licence state, no crash)",
             "not active" in ap.inner_text("#bigship-ai-order-panel") or "unavailable" in ap.inner_text("#bigship-ai-order-panel"))
        ap_ctx.close()
        af.mock_vaas("ADDRESS_INTELLIGENCE", status="active")
        sync_and_wait(admin)

        # ---- 12. HPOS OFF compatibility ---------------------------------------------------------------------------------
        p2.wpcli("option", "update", "woocommerce_custom_orders_table_enabled", "no")
        try:
            step("HPOS switched OFF (legacy post storage)", eval_php(
                'echo \\Automattic\\WooCommerce\\Utilities\\OrderUtil::custom_orders_table_usage_is_enabled() ? "yes" : "no";') == "no")
            ctx = browser.new_context(viewport={"width": 1280, "height": 1100})
            page = ctx.new_page()
            af.open_checkout(page)
            page.wait_for_selector("#bigship-ai", state="attached", timeout=20000)
            blocks_fill(page, {**manual, "address_1": "near temple", "address_2": "", "city": "Pune", "phone": "9000000066"})
            ai_panel_status(page)
            page.fill("#email", "legacy@example.test")
            legacy_order = blocks_order(page)
            lm = ai_meta(legacy_order)
            step("HPOS OFF: order placed and assessment stored via the WC_Order API", legacy_order > 0 and bool(lm.get("assessment_id")), order_id=legacy_order)
            ctx.close()
            actx = browser.new_context(viewport={"width": 1280, "height": 1200})
            ap = actx.new_page()
            admin_browser_login(ap)
            ap.goto(order_edit_url(legacy_order, hpos=False))
            ap.wait_for_selector("#bigship-ai-order-panel", timeout=20000)
            step("HPOS OFF: legacy order screen shows the review panel", ap.inner_text("#bigship-ai-score").isdigit())
            ap.screenshot(path=str(SHOTS / "22-order-screen-legacy-storage.png"), full_page=False)
            actx.close()
        finally:
            p2.wpcli("option", "update", "woocommerce_custom_orders_table_enabled", "yes")
        step("HPOS switched back ON; earlier HPOS orders intact", eval_php(
            f'echo wc_get_order({weak_order}) ? "yes" : "no";') == "yes")

        # ---- 13. consent revocation (Address Fill) still works on v0.3.0 ------------------------------------------------
        ctx = browser.new_context(viewport={"width": 1280, "height": 1000})
        ctx.add_cookies(af_cookie)
        page = ctx.new_page()
        af.open_checkout(page)
        page.wait_for_selector("#bigship-af-forget", timeout=20000)
        page.click("#bigship-af-forget")
        page.wait_for_selector("text=Your saved addresses were removed", timeout=15000)
        n_active = sql(f"select count(*) from customer_addresses where origin_store_id = '{sid}' and status = 'active'")
        wiped = sql(f"select count(*) from customer_addresses where origin_store_id = '{sid}' and status = 'deleted' and line1_enc is null")
        step("Address Fill consent revocation erases saved addresses on v0.3.0 (unchanged behaviour)", n_active == "0" and int(wiped) >= 1, wiped=wiped)
        ctx.close()

        # ---- 14. usage accounting -----------------------------------------------------------------------------------------
        usage = merchant_api("GET", f"/stores/{sid}/usage").json()["products"]
        ai_u = {k: v["merchant_used"] for k, v in usage.get("ADDRESS_INTELLIGENCE", {}).get("sandbox", {}).items()}
        af_u = {k: v["merchant_used"] for k, v in usage.get("ADDRESS_FILL", {}).get("sandbox", {}).items()}
        orders_ai = int(sql(f"select count(distinct order_ref) from address_assessments where store_id = '{sid}' and source = 'order'"))
        step("usage accounted: one order_assessment per order, checkout_assessment per checkout, Address Fill metrics kept separate",
             ai_u.get("order_assessment") == orders_ai and ai_u.get("checkout_assessment", 0) >= 3 and "otp_send" in af_u and "otp_send" not in ai_u,
             ai=ai_u, af=af_u, orders_with_assessment=orders_ai)
        step("no usage recorded for Address Intelligence before it was purchased", usage0 == {} or all(v["merchant_used"] == 0 for v in usage0.get("sandbox", {}).values()))

        # ---- 15. backend outage: fail open on both checkouts ---------------------------------------------------------------
        clear_backoffs()
        subprocess.run(["docker", "stop", "bsc-api-1"], capture_output=True, check=True)
        try:
            ctx = browser.new_context(viewport={"width": 1280, "height": 1100})
            page = ctx.new_page()
            af.open_checkout(page)
            page.wait_for_selector("#bigship-ai", state="attached", timeout=20000)
            blocks_fill(page, {**manual, "phone": "9000000077"})
            page.wait_for_timeout(7000)
            step("BigShip API DOWN: no AI panel is shown (fail-open), form untouched",
                 page.query_selector("#bigship-ai-status") is None and page.input_value("#billing-address_1") == manual["address_1"])
            page.fill("#email", "outage@example.test")
            outage_order = blocks_order(page)
            step("BigShip API DOWN: Blocks order completes without assessment", outage_order > 0 and ai_meta(outage_order) == {}, order_id=outage_order)
            o2 = p2.place_classic_order("ai/bigship-down/classic", "classic-checkout")
            step("BigShip API DOWN: Classic order completes", o2["result"] == "success", **o2)
            step("circuit breaker set: AI hidden on following page loads while BigShip is down",
                 p2.wpcli("transient", "get", "bigship_checkout_ai_backoff") == "1")
            ctx.close()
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

    clear_backoffs()
    n_orders = int(p2.wpcli("wc", "shop_order", "list", "--user=admin", "--format=count"))
    step("real WooCommerce orders exist", n_orders >= 7, orders=n_orders)
    return finish()


if __name__ == "__main__":
    sys.exit(main())
