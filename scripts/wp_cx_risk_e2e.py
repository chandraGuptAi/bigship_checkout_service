"""Real end-to-end test of CX Risk (Phase 5) in the local WordPress + WooCommerce (plugin v0.4.0), driven by Chromium and HTTP.

    python scripts/wp_cx_risk_e2e.py   ->  docs/phase5/wp_cx_risk_results.json

Real: WordPress, WooCommerce (HPOS), the plugin ZIP v0.4.0, PHP, server-to-server HTTP to the Python service in Docker,
PostgreSQL (RLS), Chromium on Checkout Blocks, forged HTTP posts to the Classic checkout and the Store API.
MOCKED: VaaS merchant login and subscriptions. The ERP is not involved: verified delivery / RTO outcomes are posted with a
merchant credential, exactly like the production path would. All data is synthetic.

Prerequisites: docker compose up -d --build api (migrated to 0009), bash scripts/wp_local_setup.sh, dist/bigship-checkout-v0.4.0.zip
registered with scripts/publish_release.py.
"""

from __future__ import annotations

import json
import re
import secrets
import subprocess
import time
from pathlib import Path
from typing import Any

import httpx
from playwright.sync_api import sync_playwright

import scripts.wp_address_fill_e2e as af
import scripts.wp_integration_test as p2

ROOT = Path(__file__).resolve().parents[1]
API, WP = p2.API, p2.WP
MERCHANT = f"CXRUN{int(time.time())}"
OUT = ROOT / "docs" / "phase5"
SHOTS = OUT / "screenshots"
RESULTS: list[dict[str, Any]] = []


def finish(failed: bool = False) -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    passed = sum(r["ok"] for r in RESULTS)
    (OUT / "wp_cx_risk_results.json").write_text(json.dumps({
        "run_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "mocked": ["VaaS merchant login", "VaaS subscriptions", "delivery/RTO outcomes posted with a merchant credential (no ERP)"],
        "real": ["WordPress", "WooCommerce (HPOS)", "plugin ZIP v0.4.0", "Chromium", "PostgreSQL (RLS)", "WooCommerce orders"],
        "passed": not failed, "passed_steps": passed, "total_steps": len(RESULTS), "steps": RESULTS}, indent=2), encoding="utf-8")
    print(f"\n{'FAILED' if failed else 'ALL PASSED'}: {passed}/{len(RESULTS)} steps")
    return 1 if failed else 0


def step(name: str, ok: bool, **detail: Any) -> None:
    RESULTS.append({"step": name, "ok": bool(ok), **detail})
    print(("PASS " if ok else "FAIL ") + name + (f"  {detail}" if detail and not ok else ""))
    if not ok:
        raise SystemExit(finish(failed=True))


af.step, af.finish, af.RESULTS, af.MERCHANT, af.SHOTS, af.OUT = step, finish, RESULTS, MERCHANT, SHOTS, OUT


def merchant_api(method: str, path: str, **kw: Any) -> httpx.Response:
    return httpx.request(method, f"{API}/api/v1{path}", headers={"Authorization": f"Bearer mock-merchant:{MERCHANT}", **kw.pop("headers", {})},
                         timeout=20, **kw)


def configure(sid: str, settings: dict[str, Any], enabled: bool = True) -> httpx.Response:
    cfg = merchant_api("GET", f"/stores/{sid}/config")
    return merchant_api("PATCH", f"/stores/{sid}/config", headers={"If-Match": cfg.headers["etag"]},
                        json={"modules": {"CX_RISK": {"enabled": enabled, "settings": settings}}})


def sync(admin: httpx.Client) -> None:
    p2.wpcli("transient", "delete", "bigship_checkout_cx_backoff")
    af.admin_action(admin, "sync")


def seed_order(phone: str, email: str, *, cod: bool = True) -> int:
    """A real WooCommerce order sent to BigShip through the plugin's own code path (BigShip_Checkout_Cx_Risk::order_placed)."""
    pm = "cod" if cod else "bacs"
    php = (f'$o = wc_create_order(); $o->set_billing_phone("{phone}"); $o->set_billing_email("{email}"); $o->set_payment_method("{pm}"); '
           f'$o->set_total(499); $o->save(); BigShip_Checkout_Cx_Risk::order_placed( $o ); echo $o->get_id();')
    return int(af.wp_eval(php))


def logistics(sid: str, order_id: int, kind: str) -> httpx.Response:
    return merchant_api("POST", "/cx-risk/logistics/events", json={"store_id": sid, "event_id": f"e2e-{order_id}-{kind}", "event_type": kind,
                                                                   "order_ref": str(order_id)})


def classic_post(phone: str, payment_method: str, email: str = "classic.cx@example.test") -> dict[str, Any]:
    """A forged Classic checkout submission (real wc-ajax=checkout) for the given payment method."""
    with httpx.Client(timeout=40, follow_redirects=True) as shopper:
        shopper.get(f"{WP}/?add-to-cart={af.product_id()}")
        page = shopper.get(f"{WP}/classic-checkout/").text
        nonce = re.search(r'name="woocommerce-process-checkout-nonce" value="([0-9a-f]+)"', page)
        data = {"billing_first_name": "Classic", "billing_last_name": "Shopper", "billing_country": "IN", "billing_address_1": "1 Test Street",
                "billing_city": "Mumbai", "billing_state": "MH", "billing_postcode": "400001", "billing_phone": phone, "billing_email": email,
                "payment_method": payment_method, "terms": "1", "woocommerce-process-checkout-nonce": nonce.group(1) if nonce else "",
                "_wp_http_referer": "/classic-checkout/"}
        body = shopper.post(f"{WP}/?wc-ajax=checkout", data=data).json()
        return {"result": body.get("result"), "messages": re.sub(r"<[^>]+>", " ", str(body.get("messages", ""))), "redirect": str(body.get("redirect", ""))}


def classic_review(phone: str, email: str = "classic.cx@example.test") -> str:
    """WooCommerce's order-review fragments after the customer's phone is known (update_order_review), as JSON text."""
    with httpx.Client(timeout=40, follow_redirects=True) as shopper:
        shopper.get(f"{WP}/?add-to-cart={af.product_id()}")
        page = shopper.get(f"{WP}/classic-checkout/").text
        nonce = re.search(r'update_order_review_nonce":"([0-9a-f]+)"', page)
        post = f"billing_phone={phone}&billing_email={email}&billing_country=IN&billing_state=MH&billing_postcode=400001&payment_method=cod"
        r = shopper.post(f"{WP}/?wc-ajax=update_order_review", data={"security": nonce.group(1) if nonce else "", "post_data": post, "country": "IN",
                                                                      "state": "MH", "postcode": "400001"})
        return json.dumps(r.json())


def classic_gateways(phone: str) -> list[str]:
    return sorted(set(re.findall(r'name=\\?"payment_method\\?" value=\\?"([a-z_]+)', classic_review(phone))))


def docker(*args: str) -> str:
    return subprocess.run(["docker", *args], capture_output=True, text=True, check=False).stdout.strip()  # noqa: S603, S607


def main() -> int:  # noqa: C901, PLR0915  (one linear scenario, kept in order on purpose)
    SHOTS.mkdir(parents=True, exist_ok=True)
    step("service ready", httpx.get(f"{API}/health/ready").json().get("status") == "ready")
    step("migration head is 0009", p2.sql("select 1 from information_schema.tables where table_name = 'cx_orders'") == "1")
    zip4 = ROOT / "dist/bigship-checkout-v0.4.0.zip"
    step("v0.4.0 artifact present and registered locally, NOT production-ready",
         zip4.exists() and p2.sql("select production_ready from plugin_releases where version = '0.4.0'") == "f")

    if "bigship-checkout" in p2.wpcli("plugin", "list", "--field=name"):
        p2.wpcli("plugin", "uninstall", "bigship-checkout", "--deactivate")
    for t in ("bigship_checkout_ai_backoff", "bigship_checkout_af_backoff", "bigship_checkout_cx_backoff"):
        p2.wpcli("transient", "delete", t)
    af.mock_vaas("CX_RISK")
    admin = httpx.Client(timeout=30)
    p2.wp_login(admin, "admin", p2.WPENV["WP_ADMIN_PASSWORD"])
    html = af.upload_zip(admin, zip4)
    act = re.search(r'href="([^"]*action=activate[^"]*bigship-checkout[^"]*)"', html).group(1).replace("&amp;", "&")
    admin.get(act if act.startswith("http") else f"{WP}/wp-admin/{act.lstrip('/')}", follow_redirects=True)
    af.connect(admin)
    sid = af.store_id_for_site()
    step("v0.4.0 installed and connected", p2.wpcli("plugin", "get", "bigship-checkout", "--field=version") == "0.4.0")
    p2.wpcli("option", "update", "woocommerce_bacs_settings", '{"enabled":"yes","title":"Bank transfer"}', "--format=json")
    classic_id = p2.wpcli("post", "list", "--post_type=page", "--name=classic-checkout", "--field=ID")
    if not classic_id:
        p2.wpcli("post", "create", "--post_type=page", "--post_status=publish", "--post_name=classic-checkout", "--post_title=Classic checkout",
                 "--post_content=[woocommerce_checkout]")

    r = configure(sid, {})
    step("merchant enables CX Risk with defaults: advisory, no COD restriction, no cross-merchant history",
         r.status_code == 200 and r.json()["modules"]["CX_RISK"]["operational"] is True
         and r.json()["modules"]["CX_RISK"]["settings"]["risk_based_cod_controls"] is False
         and r.json()["modules"]["CX_RISK"]["settings"]["network_order_history"] is False)
    step("cross-merchant history cannot be enabled", configure(sid, {"network_order_history": True}).status_code == 422)
    sync(admin)
    card = p2.admin_page(admin)
    step("admin: CX Risk is Available / Active (no longer 'Implementation pending')",
         "CX Risk" in card and not re.search(r'data-product="CX_RISK">.*?Implementation pending', card, re.S))

    risky = "98" + f"{secrets.randbelow(10**8):08d}"
    fresh = "97" + f"{secrets.randbelow(10**8):08d}"
    ids = [seed_order(risky, "risky.cx@example.test") for _ in range(2)]
    step("plugin sent 2 real order events to BigShip (idempotent order_placed)",
         p2.sql(f"select count(*) from cx_orders where store_id = '{sid}'") == "2")
    for i in ids:
        step(f"verified RTO outcome {i} accepted from the merchant credential", logistics(sid, i, "rto").status_code == 202)
    step("a replayed plugin event is idempotent",
         af.wp_eval(f'BigShip_Checkout_Cx_Risk::order_placed( wc_get_order({ids[0]}) ); echo "ok";') == "ok"
         and p2.sql(f"select count(*) from cx_order_events where store_id = '{sid}' and event_type = 'order_placed'") == "2")
    step("the delivery/RTO outcomes were stored from a verified source, not the plugin",
         p2.sql(f"select string_agg(distinct outcome_source, ',') from cx_orders where store_id = '{sid}'") == "merchant")

    # ---- advisory mode: nothing changes ---------------------------------------------------------------------------
    step("ADVISORY: a HIGH-risk customer still sees COD and can place a COD order",
         "cod" in classic_gateways(risky) and classic_post(risky, "cod")["result"] == "success")
    step("risk level for the repeat-RTO customer is HIGH, explainable, with the decision still advisory",
         p2.sql(f"select risk_level || ':' || (decision->>'mode') from cx_assessments where store_id = '{sid}' order by updated_at desc limit 1")
         == "HIGH:advisory")

    # ---- enforced mode ---------------------------------------------------------------------------------------------
    r = configure(sid, {"risk_based_cod_controls": True, "prepaid_incentive_on_high_risk": True})
    step("merchant explicitly enables risk-based COD controls (HIGH only) and a prepaid incentive", r.status_code == 200)
    sync(admin)
    step("CLASSIC: COD hidden for the HIGH-risk customer; prepaid still offered",
         "cod" not in (g := classic_gateways(risky)) and "bacs" in g, gateways=g)
    step("CLASSIC: prepaid incentive message shown for the HIGH-risk customer, not for a new one",
         "priority dispatch" in classic_review(risky).lower() and "priority dispatch" not in classic_review(fresh).lower())
    step("CLASSIC: a NEW customer is neutral: COD still offered", "cod" in classic_gateways(fresh))
    forged = classic_post(risky, "cod")
    step("CLASSIC server-side enforcement: a forged COD submission is refused", forged["result"] == "failure" and "not available" in forged["messages"].lower(), got=forged)
    step("CLASSIC: prepaid order from the same customer is accepted (prepaid never restricted)", classic_post(risky, "bacs")["result"] == "success")
    step("CLASSIC: a new customer can still place a COD order", classic_post(fresh, "cod")["result"] == "success")
    php = (f'$e = new WP_Error(); BigShip_Checkout_Cx_Risk::validate_classic( array("payment_method"=>"cod","billing_phone"=>"{risky}",'
           f'"billing_email"=>"risky.cx@example.test"), $e ); echo $e->get_error_code();')
    step("hook level: validate_classic adds bigship_cod_restricted", af.wp_eval(php) == "bigship_cod_restricted")

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        ctx = browser.new_context(viewport={"width": 1280, "height": 1100})
        page = ctx.new_page()
        af.open_checkout(page)
        page.wait_for_selector("#email", timeout=20000)
        page.fill("#email", "risky.cx@example.test")
        page.select_option("#billing-country", "IN")
        for k, v in (("first_name", "Risky"), ("last_name", "Shopper"), ("address_1", "1 Test Street"), ("city", "Mumbai"), ("postcode", "400001"), ("phone", risky)):
            page.fill(f"#billing-{k}", v)
        page.select_option("#billing-state", "MH")
        page.wait_for_timeout(3000)
        page.wait_for_load_state("networkidle")
        methods = page.eval_on_selector_all(".wc-block-components-radio-control__input", "els => els.map(e => e.value)")
        page.screenshot(path=str(SHOTS / "01-blocks-cod-hidden.png"), full_page=False)
        step("BLOCKS: COD hidden for the HIGH-risk customer, prepaid offered", "cod" not in methods and "bacs" in methods, methods=methods)
        res = page.evaluate(f"""async () => {{
            const r = await window.wp.apiFetch({{ path: '/wc/store/v1/checkout', method: 'POST', parse: false,
              data: {{ billing_address: {{ first_name: 'R', last_name: 'S', address_1: '1 Test Street', city: 'Mumbai', state: 'MH', postcode: '400001',
                      country: 'IN', email: 'risky.cx@example.test', phone: '{risky}' }}, payment_method: 'cod', payment_data: [] }} }}).catch(e => e);
            const j = typeof r.json === 'function' ? await r.json() : r; return JSON.stringify({{ code: j.code, message: j.message }}); }}""")
        step("BLOCKS server-side enforcement: a forged Store API COD checkout is refused (gateway no longer available)",
             "bigship_cod_restricted" in res or "payment_method_disabled" in res, got=res)
        ph = (f'$o = new WC_Order(); $o->set_payment_method("cod"); $o->set_billing_phone("{risky}"); $o->set_billing_email("risky.cx@example.test"); '
              'try { BigShip_Checkout_Cx_Risk::validate_blocks( $o, null ); echo "allowed"; } catch ( Throwable $e ) { echo "blocked:" . $e->getErrorCode(); }')
        step("BLOCKS hook level: validate_blocks refuses COD at order creation (second line of defence)",
             af.wp_eval(ph) == "blocked:bigship_cod_restricted", got=af.wp_eval(ph))
        ctx.close()

        # ---- backend outage: fail-open --------------------------------------------------------------------------------
        docker("stop", "bsc-api-1")
        try:
            p2.wpcli("transient", "delete", "bigship_checkout_cx_backoff")
            down = classic_post(risky, "cod")
            step("BACKEND DOWN: the HIGH-risk customer can still place a COD order (checkout never blocked)", down["result"] == "success", got=down)
            step("BACKEND DOWN: COD is offered (fail-open)", "cod" in classic_gateways(risky))
        finally:
            docker("start", "bsc-api-1")
            for _ in range(40):
                try:
                    if httpx.get(f"{API}/health/ready", timeout=2).json().get("status") == "ready":
                        break
                except httpx.HTTPError:
                    pass
                time.sleep(1)
        p2.wpcli("transient", "delete", "bigship_checkout_cx_backoff")
        step("service recovered", httpx.get(f"{API}/health/ready").json().get("status") == "ready")
        browser.close()

    # ---- analytics ---------------------------------------------------------------------------------------------------
    a = merchant_api("GET", "/cx-risk/analytics/overview", params={"store_id": sid}).json()
    step("analytics computed from persisted data: orders, verified RTO and evaluations by level",
         a["data_available"] and a["orders"]["rto"] == 2 and a["evaluations"]["by_level"]["HIGH"] >= 1 and a["orders"]["rto_rate"] is not None)
    step("another merchant sees no data from this store",
         httpx.get(f"{API}/api/v1/cx-risk/analytics/overview", headers={"Authorization": "Bearer mock-merchant:OTHER-CX"}).json()["data_available"] is False)
    step("usage metered: one risk_evaluation per checkout reference",
         int(p2.sql(f"select count(*) from usage_records where store_id = '{sid}' and metric = 'risk_evaluation'")) >= 1)
    return finish()


if __name__ == "__main__":
    raise SystemExit(main())
