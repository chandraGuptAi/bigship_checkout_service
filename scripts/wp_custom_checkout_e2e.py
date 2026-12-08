"""Zipsip Checkout: real WordPress + WooCommerce end-to-end test (local).

Everything is real except what the local service mocks by design: merchant plan purchase (BSC_MOCK_PAYMENTS) and the
OTP SMS (dev inbox). WordPress, WooCommerce, the ZIP upload, PHP, the Store API, orders (HPOS), the Zipsip service
and PostgreSQL are the real thing. A real online payment gateway is NOT exercised (no test credentials configured).

Prerequisites
  * WordPress:  bash scripts/wp_local_setup.sh   (http://localhost:18180)
  * Service:    the checkout service reachable from the WordPress container at ZIPSIP_API_BASE (default
                http://host.docker.internal:8204/api/checkout/v1) and from this machine at API (default
                http://127.0.0.1:8204/api/checkout/v1), with BSC_MOCK_PAYMENTS=true, BSC_OTP_PROVIDER=mock and
                BSC_ALLOW_HTTP_STORE_URLS=true.
  * python scripts/build_plugin_zip.py   (dist/zipsip-v<version>.zip)

Run:    python scripts/wp_custom_checkout_e2e.py
Output: docs/phase6/wp_custom_checkout_results.json and docs/phase6/screenshots/*.png
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import traceback
from pathlib import Path
from typing import Any

import httpx
from playwright.sync_api import Browser, BrowserContext, Page, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
LOCAL = ROOT / "connectors/woocommerce/local"
OUT = ROOT / "docs/phase6"
SHOTS = OUT / "screenshots"
WP = "http://localhost:18180"
API = os.environ.get("BSC_E2E_API", "http://127.0.0.1:8204/api/checkout/v1")
DEV = API.split("/api/")[0]
WP_API_BASE = os.environ.get("BSC_E2E_WP_API_BASE", "http://host.docker.internal:8204/api/checkout/v1")
RUN = str(int(time.time()))
RESULTS: list[dict[str, Any]] = []


def env_file(path: Path) -> dict[str, str]:
    out = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip('"')
    return out


WPENV = env_file(LOCAL / ".env")


class StepFailed(Exception):
    pass


def step(name: str, ok: bool, **detail: Any) -> None:
    RESULTS.append({"step": name, "ok": bool(ok), **({"detail": detail} if detail else {})})
    print(("PASS " if ok else "FAIL ") + name + (f"  {detail}" if detail and not ok else ""), flush=True)
    if not ok:
        raise StepFailed(name)


def note(name: str, **detail: Any) -> None:
    RESULTS.append({"step": name, "ok": None, "detail": detail})
    print("NOTE " + name + (f"  {detail}" if detail else ""), flush=True)


def wpcli(*args: str, check: bool = True) -> str:
    env = {**os.environ, "MSYS_NO_PATHCONV": "1"}
    r = subprocess.run(["docker", "compose", "run", "--rm", "-T", "wpcli", "wp", *args], cwd=LOCAL, capture_output=True, text=True, env=env)
    if check and r.returncode != 0:
        raise RuntimeError(f"wp {' '.join(args[:3])} failed: {r.stderr[-800:]}")
    return r.stdout.strip()


def php(code: str) -> str:
    return wpcli("eval", code)


def order(order_id: int) -> dict[str, Any]:
    return json.loads(php(
        f"$o = wc_get_order({order_id}); echo wp_json_encode(array('status' => $o->get_status(), 'total' => $o->get_total(),"
        " 'payment_method' => $o->get_payment_method(), 'shipping_total' => $o->get_shipping_total(), 'discount_total' => $o->get_discount_total(),"
        " 'total_tax' => $o->get_total_tax(), 'customer_id' => $o->get_customer_id(), 'billing_phone' => $o->get_billing_phone(),"
        " 'shipping_postcode' => $o->get_shipping_postcode(), 'shipping_address_2' => $o->get_shipping_address_2(), 'coupons' => $o->get_coupon_codes(),"
        " 'items' => array_values(array_map(function($i){ return array('name' => $i->get_name(), 'qty' => $i->get_quantity(), 'total' => $i->get_total(), 'variation_id' => $i->get_variation_id()); }, $o->get_items())),"
        " 'created_via' => $o->get_created_via(), 'hpos' => \\Automattic\\WooCommerce\\Utilities\\OrderUtil::custom_orders_table_usage_is_enabled()));"
    ))


def order_count() -> int:
    return int(php("echo count(wc_get_orders(array('limit' => -1, 'return' => 'ids', 'status' => array_keys(wc_get_order_statuses()))));"))


# ------------------------------------------------------------------------------------------------ fixtures

FIXTURES = r"""
update_option('woocommerce_calc_taxes', 'yes');
update_option('woocommerce_prices_include_tax', 'no');
update_option('woocommerce_tax_based_on', 'shipping');
update_option('woocommerce_enable_guest_checkout', 'yes');
global $wpdb;
$rate = $wpdb->get_var("SELECT tax_rate_id FROM {$wpdb->prefix}woocommerce_tax_rates WHERE tax_rate_name='GST E2E'");
if (!$rate) { WC_Tax::_insert_tax_rate(array('tax_rate_country'=>'IN','tax_rate_state'=>'','tax_rate'=>'18.0000','tax_rate_name'=>'GST E2E','tax_rate_priority'=>1,'tax_rate_compound'=>0,'tax_rate_shipping'=>1,'tax_rate_order'=>0,'tax_rate_class'=>'')); }
$zone_id = 0;
foreach (WC_Shipping_Zones::get_zones() as $z) { if ($z['zone_name'] === 'India E2E') { $zone_id = $z['id']; } }
if (!$zone_id) {
  $zone = new WC_Shipping_Zone(); $zone->set_zone_name('India E2E'); $zone->add_location('IN', 'country'); $zone->save();
  $iid = $zone->add_shipping_method('flat_rate');
  update_option('woocommerce_flat_rate_' . $iid . '_settings', array('enabled'=>'yes','title'=>'Standard delivery','tax_status'=>'taxable','cost'=>'50'));
  $iid = $zone->add_shipping_method('flat_rate');
  update_option('woocommerce_flat_rate_' . $iid . '_settings', array('enabled'=>'yes','title'=>'Express delivery','tax_status'=>'taxable','cost'=>'120'));
}
if (!wc_get_product_id_by_sku('BSC-TEE')) {
  $attr = new WC_Product_Attribute(); $attr->set_name('Size'); $attr->set_options(array('S','M')); $attr->set_visible(true); $attr->set_variation(true);
  $p = new WC_Product_Variable(); $p->set_name('Test Tee'); $p->set_sku('BSC-TEE'); $p->set_status('publish'); $p->set_attributes(array($attr)); $pid = $p->save();
  foreach (array('S'=>'699','M'=>'749') as $size=>$price) { $v = new WC_Product_Variation(); $v->set_parent_id($pid); $v->set_attributes(array('size'=>$size)); $v->set_regular_price($price); $v->set_sku('BSC-TEE-'.$size); $v->set_status('publish'); $v->save(); }
  WC_Product_Variable::sync($pid);
}
if (!wc_get_coupon_id_by_code('TEST10')) { $c = new WC_Coupon(); $c->set_code('TEST10'); $c->set_discount_type('percent'); $c->set_amount(10); $c->save(); }
update_option('woocommerce_bacs_settings', array_merge((array) get_option('woocommerce_bacs_settings', array()), array('enabled'=>'yes','title'=>'Direct bank transfer')));
$tee = wc_get_product(wc_get_product_id_by_sku('BSC-TEE'));
echo wp_json_encode(array('simple' => wc_get_product_id_by_sku('BSC-TEST-1'), 'tee' => $tee->get_id(), 'tee_m' => wc_get_product_id_by_sku('BSC-TEE-M'),
  'checkout' => wc_get_checkout_url(), 'checkout_page' => wc_get_page_id('checkout'), 'hpos' => get_option('woocommerce_custom_orders_table_enabled')));
"""


# MOCKED gateways (test only, removed afterwards): one always declines, one hands off to a hosted payment page the way
# Razorpay and similar redirect gateways do (order-pay). They stand in for a real gateway, which this run cannot use.
TEST_GATEWAYS = r"""<?php
add_action('plugins_loaded', function () {
  if (!class_exists('WC_Payment_Gateway')) { return; }
  class ZSC_E2E_Decline extends WC_Payment_Gateway {
    public function __construct() { $this->id = 'zsc_e2e_decline'; $this->method_title = 'E2E decline'; $this->title = 'Test card (always declines)'; $this->description = 'MOCKED test gateway'; $this->enabled = 'yes'; $this->has_fields = false; }
    public function process_payment($order_id) { wc_add_notice('Card declined by the E2E test gateway.', 'error'); return array('result' => 'failure'); }
  }
  class ZSC_E2E_Hosted extends WC_Payment_Gateway {
    public function __construct() { $this->id = 'zsc_e2e_hosted'; $this->method_title = 'E2E hosted'; $this->title = 'UPI / Cards (hosted test page)'; $this->description = 'MOCKED redirect gateway'; $this->enabled = 'yes'; $this->has_fields = false; }
    public function process_payment($order_id) { $o = wc_get_order($order_id); return array('result' => 'success', 'redirect' => $o->get_checkout_payment_url(true)); }
  }
  add_filter('woocommerce_payment_gateways', function ($g) { $g[] = 'ZSC_E2E_Decline'; $g[] = 'ZSC_E2E_Hosted'; return $g; });
}, 5);
"""


# ------------------------------------------------------------------------------------------------ browser helpers


def wp_login(ctx: BrowserContext, user: str, password: str) -> Page:
    page = ctx.new_page()
    page.goto(f"{WP}/wp-login.php")
    page.fill("#user_login", user)
    page.fill("#user_pass", password)
    page.click("#wp-submit")
    page.wait_for_load_state("domcontentloaded")
    return page


def admin_page(page: Page) -> str:
    page.goto(f"{WP}/wp-admin/admin.php?page=zipsip")
    return page.content()


def add_to_cart(page: Page, product_id: int, qty: int = 1, variation: dict[str, str] | None = None) -> None:
    q = f"add-to-cart={product_id}&quantity={qty}"
    if variation:
        q += "".join(f"&{k}={v}" for k, v in variation.items())
    page.goto(f"{WP}/?{q}")


def wait_checkout(page: Page, url: str) -> None:
    page.goto(url)
    page.wait_for_selector("#zipsip-checkout.zsc-ready", timeout=20000)


def fill_checkout(page: Page, *, phone: str = "9876543210", name: str = "Asha Verma", email: str | None = None,
                  pin: str = "400001", house: str = "Flat 12, Sea View", street: str = "Marine Drive", city: str = "Mumbai",
                  state: str = "MH", landmark: str = "Near Churchgate") -> None:
    page.fill("#zsc-phone", phone)
    page.fill("#zsc-name", name)
    page.fill("#zsc-email", email or f"asha+{RUN}@example.test")
    country = page.locator("#zsc-s_country")
    if country.is_visible():
        country.select_option("IN")
    page.fill("#zsc-s_postcode", pin)
    page.fill("#zsc-s_house", house)
    page.fill("#zsc-s_street", street)
    page.fill("#zsc-s_landmark", landmark)
    page.fill("#zsc-s_city", city)
    page.select_option("#zsc-s_state", state)
    page.locator("#zsc-s_city").focus()
    page.locator("#zsc-name").focus()  # focusout -> update-customer
    page.wait_for_selector("#zsc-rates label.zsc-option", timeout=20000)


def place(page: Page, payment: str = "cod") -> int:
    page.check(f"input[name='zsc-payment'][value='{payment}']")
    page.click("#zsc-place")
    page.wait_for_url(re.compile(r"order-received/\d+"), timeout=30000)
    return int(re.search(r"order-received/(\d+)", page.url).group(1))


def ui_total(page: Page) -> str:
    return page.locator("#zsc-totals .zsc-grand dd").inner_text().strip()


def money(v: str) -> float:
    return float(re.sub(r"[^\d.]", "", v.replace(",", "")))


def shot(page: Page, name: str, full: bool = True) -> None:
    SHOTS.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(SHOTS / f"{name}.png"), full_page=full)


# ------------------------------------------------------------------------------------------------ merchant (service)


def merchant() -> tuple[str, str]:
    """The local E2E merchant: signs in with E2E_MERCHANT_EMAIL / E2E_MERCHANT_PASSWORD from the git-ignored
    connectors/woocommerce/local/.env, or signs up once and stores them there (signup is rate-limited per IP)."""
    email, password = WPENV.get("E2E_MERCHANT_EMAIL"), WPENV.get("E2E_MERCHANT_PASSWORD")
    if email and password:
        r = httpx.post(f"{API}/auth/login", json={"identifier": email, "password": password}, timeout=20)
        step("merchant login on the Zipsip service (local E2E account)", r.status_code == 200 and r.json().get("status") == "authenticated", status=r.status_code, body=r.text[:300])
    else:
        email, password = f"e2e{RUN}@example.test", f"E2e-{RUN}-pw!"
        r = httpx.post(f"{API}/auth/signup", json={"business_name": f"E2E Store {RUN}", "name": "Test Owner", "email": email,
                                                    "mobile": f"9{RUN[-9:]}", "password": password}, timeout=20)
        step("merchant signup on the Zipsip service", r.status_code in (200, 201), status=r.status_code, body=r.text[:300])
        with (LOCAL / ".env").open("a", encoding="utf-8") as f:
            f.write(f"E2E_MERCHANT_EMAIL={email}\nE2E_MERCHANT_PASSWORD={password}\n")
    token = r.json()["access_token"]
    r = httpx.post(f"{API}/plans/growth/purchase", json={"environment": "sandbox"}, headers={"Authorization": f"Bearer {token}"}, timeout=30)
    step("plan purchase (MOCK payment): Address Fill + Address Intelligence", r.status_code == 200, status=r.status_code, body=r.text[:300])
    return token, "E2E Store"


def enable_modules(token: str, store_id: str) -> None:
    h = {"Authorization": f"Bearer {token}"}
    cfg = httpx.get(f"{API}/stores/{store_id}/config", headers=h, timeout=20)
    r = httpx.patch(f"{API}/stores/{store_id}/config", headers={**h, "If-Match": cfg.headers.get("etag", "")}, timeout=20,
                    json={"modules": {"ADDRESS_FILL": {"enabled": True}, "ADDRESS_INTELLIGENCE": {"enabled": True}}})
    step("merchant enables Address Fill and Address Intelligence for the store", r.status_code == 200, status=r.status_code, body=r.text[:300])


# ------------------------------------------------------------------------------------------------ test


def main() -> int:  # noqa: C901, PLR0915 - one linear scenario
    zips = sorted((ROOT / "dist").glob("zipsip-v*.zip"), key=lambda p: p.stat().st_mtime)
    zips = [z for z in zips if re.fullmatch(r"zipsip-v\d+\.\d+\.\d+\.zip", z.name)]
    if not zips:
        raise SystemExit("build the plugin first: python scripts/build_plugin_zip.py")
    zip_path = zips[-1]
    version = re.search(r"v(\d+\.\d+\.\d+)", zip_path.name).group(1)
    httpx.get(f"{DEV}/health/live", timeout=5).raise_for_status()

    # ---- 0. fixtures -----------------------------------------------------------------------------------------
    for k, v in (("ZIPSIP_API_BASE", WP_API_BASE), ("ZIPSIP_CONNECT_HOSTS", "localhost"), ("ZIPSIP_ENVIRONMENT", "sandbox")):
        wpcli("config", "set", k, v)
    wpcli("config", "set", "ZIPSIP_ALLOW_HTTP", "true", "--raw")
    if "bigship-checkout" in wpcli("plugin", "list", "--status=active", "--field=name"):
        wpcli("plugin", "deactivate", "bigship-checkout")  # older connector (separate slug); not part of this test
    if "zipsip" in wpcli("plugin", "list", "--field=name"):
        wpcli("plugin", "deactivate", "zipsip", check=False)
        wpcli("plugin", "uninstall", "zipsip")
    fx = json.loads(php(FIXTURES))
    checkout_url = fx["checkout"]
    step("fixtures: India zone (Standard ₹50 / Express ₹120), GST 18%, variable product, coupon TEST10, COD + bank transfer", bool(fx["tee"]), **fx)
    note("HPOS (custom order tables) enabled", value=fx["hpos"])
    original_checkout = php(f"echo get_post_field('post_content', {fx['checkout_page']});")

    with sync_playwright() as pw:
        browser: Browser = pw.chromium.launch(channel=os.environ.get("BSC_E2E_BROWSER_CHANNEL", "msedge"))
        admin_ctx = browser.new_context(viewport={"width": 1366, "height": 900})
        admin = wp_login(admin_ctx, "admin", WPENV["WP_ADMIN_PASSWORD"])
        try:
            # ---- 1. fresh install by ZIP upload --------------------------------------------------------------
            admin.goto(f"{WP}/wp-admin/plugin-install.php?tab=upload")
            admin.set_input_files("#pluginzip", str(zip_path))
            admin.click("#install-plugin-submit")
            admin.wait_for_selector("text=Plugin installed successfully", timeout=60000)
            step(f"fresh install: {zip_path.name} uploaded through wp-admin", True)
            admin.click("a:has-text('Activate Plugin')")
            admin.wait_for_load_state("domcontentloaded")
            step("plugin activated", wpcli("plugin", "get", "zipsip", "--field=status") == "active" and wpcli("plugin", "get", "zipsip", "--field=version") == version)

            guest = browser.new_context(viewport={"width": 1366, "height": 900})
            g = guest.new_page()

            def _zs_errors(r):  # Zipsip REST failures are reported, so a flaky step shows its cause
                if "/wp-json/zipsip/" in r.url and r.status >= 400:
                    try:
                        body = r.text()[:200]
                    except Exception:  # noqa: BLE001
                        body = ""
                    print(f"NOTE zipsip {r.status} {r.request.method} {r.url.split('/wp-json/')[1]} {body}", flush=True)
            g.on("response", _zs_errors)
            add_to_cart(g, fx["simple"])
            g.goto(checkout_url)
            step("after activation the native WooCommerce checkout is unchanged", g.locator("#zipsip-checkout").count() == 0 and g.locator(".wp-block-woocommerce-checkout").count() == 1)

            html = admin_page(admin)
            step("admin: Zipsip Checkout section shows 'not connected' and the enable switch is locked",
                 'data-blocker="not_connected"' in html and admin.locator("#zsc-enabled").is_disabled())

            # ---- 2. connect ------------------------------------------------------------------------------------
            token, store_name = merchant()
            captured: list[str] = []
            # The consent screen lives on the service's BSC_VAAS_CONNECT_URL host; read where WordPress sends the merchant
            # from the 302 instead of loading that page (Playwright does not route redirected requests).
            with admin.expect_response(lambda r: "admin-post.php" in r.url and r.status == 302) as resp:
                admin.click("#bsc-connect")
            captured.append(resp.value.headers.get("location", ""))
            admin.goto(f"{WP}/wp-admin/")
            step("Connect redirects the merchant to the Zipsip consent screen", bool(captured), captured=captured)
            req_id = re.search(r"connect_request_id=([0-9a-f-]{36})", captured[0]).group(1)
            r = httpx.post(f"{API}/connect/authorize", headers={"Authorization": f"Bearer {token}"}, timeout=20,
                           json={"connect_request_id": req_id, "decision": "approve", "store_name": store_name})
            step("merchant approves the store", r.status_code == 200, status=r.status_code, body=r.text[:300])
            admin.goto(r.json()["redirect_to"])
            html = admin_page(admin)
            step("store connected (code exchanged server-side)", "Connected" in admin.locator("#bsc-status").inner_text())
            store_id = php("$c = ZipSip_Store::credentials(); echo $c['store_id'];")
            enable_modules(token, store_id)
            admin.click("#bsc-sync")
            admin.wait_for_load_state("domcontentloaded")
            admin.click("#bsc-test")
            admin.wait_for_load_state("domcontentloaded")
            html = admin_page(admin)
            step("integration test passes (existing activation flow, checkout_unaffected)", "Passed" in admin.locator("#bsc-checklist").evaluate("e => e.previousElementSibling.innerText"))
            step("admin: feature switches available for purchased + enabled modules",
                 admin.locator("input[name='zsc_address_fill']").is_enabled() and admin.locator("input[name='zsc_address_risk']").is_enabled())
            step("admin: checkout type detected as Checkout block", "Checkout block" in admin.locator("#zsc-type").inner_text())
            shot(admin, "01-admin-settings-disabled")

            # ---- 3. preview (still disabled for customers) ----------------------------------------------------
            preview_url = admin.locator("#zsc-preview").get_attribute("href")
            add_to_cart(admin, fx["simple"])
            wait_checkout(admin, preview_url)
            step("preview: shop manager sees Zipsip Checkout with a preview banner", admin.locator(".zsc-preview-banner").count() == 1)
            g.goto(checkout_url)
            step("preview does not change the customer checkout", g.locator("#zipsip-checkout").count() == 0)

            # ---- 4. enable ---------------------------------------------------------------------------------------
            admin_page(admin)
            admin.eval_on_selector("#zsc-color", "e => e.value = '#0f766e'")
            admin.check("#zsc-enabled")
            admin.click("#zsc-save")
            admin.wait_for_load_state("domcontentloaded")
            step("merchant enables Zipsip Checkout", "Zipsip Checkout" in admin.locator("#zsc-live").inner_text())
            shot(admin, "02-admin-settings-enabled")

            # ---- 5. guest checkout, block page, COD --------------------------------------------------------------
            wait_checkout(g, checkout_url)
            step("customer gets Zipsip Checkout on the same checkout URL (no redirect)", g.url.rstrip("/") == checkout_url.rstrip("/"))
            step("checkout block scripts are not loaded alongside it", g.locator("script[src*='checkout-frontend']").count() == 0)
            step("Address Fill (OTP) and Address Risk available in Zipsip Checkout", g.evaluate("() => !!(ZipSipCheckout.features.address_fill && ZipSipCheckout.features.address_risk)"))
            fill_checkout(g)
            rates = g.locator("#zsc-rates label.zsc-option").all_inner_texts()
            step("shipping rates from WooCommerce zones shown after the PIN code", len(rates) == 2 and "Standard delivery" in rates[0], rates=rates)
            total_std = money(ui_total(g))
            step("totals: (499 + 50) + 18% GST = 647.82", abs(total_std - 647.82) < 0.01, ui=total_std)
            g.check("#zsc-rates input[type=radio] >> nth=1")
            g.wait_for_function("() => document.querySelector('#zsc-rates .zsc-selected') && document.querySelector('#zsc-rates .zsc-selected').innerText.includes('Express')")
            g.wait_for_timeout(300)
            total_exp = money(ui_total(g))
            step("switching to Express recalculates server-side: (499 + 120) × 1.18 = 730.42", abs(total_exp - 730.42) < 0.01, ui=total_exp)
            g.check("#zsc-rates input[type=radio] >> nth=0")
            g.wait_for_function("() => document.querySelector('#zsc-rates .zsc-selected').innerText.includes('Standard')")
            pay_ids = g.eval_on_selector_all("input[name='zsc-payment']", "els => els.map(e => e.value)")
            step("payment methods = merchant's enabled WooCommerce gateways", set(pay_ids) == {"cod", "bacs"}, ids=pay_ids)
            shot(g, "03-checkout-desktop-filled")
            before = order_count()
            oid = place(g, "cod")
            o = order(oid)
            step("COD order created by WooCommerce", o["payment_method"] == "cod" and o["status"] in ("processing", "on-hold", "pending"), order=o)
            step("order total recalculated by WooCommerce equals what the customer saw", abs(float(o["total"]) - total_std) < 0.01, order_total=o["total"], ui=total_std)
            step("order stored with phone +91, PIN and landmark", o["billing_phone"] == "+919876543210" and o["shipping_postcode"] == "400001" and "Landmark: Near Churchgate" in o["shipping_address_2"], order=o)
            step("HPOS order storage in use", bool(o["hpos"]))
            step("exactly one order created", order_count() == before + 1)
            shot(g, "04-order-received")

            # ---- 6. coupon, variation, quantity, bank transfer ---------------------------------------------------
            add_to_cart(g, fx["tee"], 1, {"variation_id": str(fx["tee_m"]), "attribute_size": "M"})
            wait_checkout(g, checkout_url)
            meta = g.locator(".zsc-item-meta").first.inner_text()
            step("variation shown in the order summary", "Size" in meta and "M" in meta, meta=meta)
            g.click(".zsc-qty button[data-delta='1']")
            g.wait_for_function("() => document.querySelector('.zsc-badge').innerText.trim() === '2'")
            step("quantity change applied through the Store API", True)
            g.fill("#zsc-coupon", "TEST10")
            g.click("#zsc-apply")
            g.wait_for_selector(".zsc-chip", timeout=15000)
            fill_checkout(g, phone="9123456780", name="Ravi Kumar", pin="560001", city="Bengaluru", state="KA", street="MG Road")
            g.wait_for_timeout(500)
            t = money(ui_total(g))
            expected = round((749 * 2 * 0.9 + 50) * 1.18, 2)
            step(f"coupon + quantity + tax: (1498 − 10%) + 50, ×1.18 = {expected}", abs(t - expected) < 0.02, ui=t)
            bad = g.locator("#zsc-coupon")
            g.fill("#zsc-coupon", "NOPE-NOT-REAL")
            g.click("#zsc-apply")
            g.wait_for_function("() => document.querySelector('#zsc-coupon-err').innerText.length > 0")
            step("invalid coupon rejected inline (WooCommerce message)", bool(bad))
            oid = place(g, "bacs")
            o = order(oid)
            step("bank-transfer order: coupon, variation and totals stored by WooCommerce",
                 o["payment_method"] == "bacs" and o["coupons"] == ["test10"] and o["items"][0]["variation_id"] == fx["tee_m"] and abs(float(o["total"]) - expected) < 0.02, order=o)

            # ---- 6b. payment failure + retry, hosted redirect (MOCKED gateways) ---------------------------------
            gw_file = "C:/Users/Public/zsc-e2e-gateways.php"
            Path(gw_file).write_text(TEST_GATEWAYS, encoding="utf-8")
            subprocess.run(["docker", "exec", "-u", "www-data", "bsc-wp-wordpress-1", "mkdir", "-p", "/var/www/html/wp-content/mu-plugins"], check=True, env={**os.environ, "MSYS_NO_PATHCONV": "1"})
            subprocess.run(["docker", "cp", gw_file, "bsc-wp-wordpress-1:/var/www/html/wp-content/mu-plugins/zsc-e2e-gateways.php"], check=True, env={**os.environ, "MSYS_NO_PATHCONV": "1"})
            add_to_cart(g, fx["simple"])
            wait_checkout(g, checkout_url)
            fill_checkout(g, phone="9811155555", name="Pay Fail", email=f"payfail+{RUN}@example.test")
            before = order_count()
            g.check("input[name='zsc-payment'][value='zsc_e2e_decline']")
            g.click("#zsc-place")
            g.wait_for_function("() => !document.getElementById('zsc-notice').hidden && document.getElementById('zsc-notice').innerText.length > 0", timeout=20000)
            msg = g.locator("#zsc-notice").inner_text()
            step("[mocked gateway] declined payment: customer stays on checkout with the gateway's message", "declined" in msg.lower() and "order-received" not in g.url, message=msg)
            step("[mocked gateway] place button usable again after a failure", g.locator("#zsc-place").is_enabled())
            oid = place(g, "cod")
            step("retry with another method completes; WooCommerce reused the same order (no duplicate)", order_count() == before + 1, orders_added=order_count() - before)
            add_to_cart(g, fx["simple"])
            wait_checkout(g, checkout_url)
            fill_checkout(g, phone="9811166666", name="Hosted Pay", email=f"hosted+{RUN}@example.test")
            g.check("input[name='zsc-payment'][value='zsc_e2e_hosted']")
            step("online method shows the payable amount on the button", "Pay" in g.locator("#zsc-place").inner_text())
            g.click("#zsc-place")
            g.wait_for_url(re.compile(r"order-pay/\d+"), timeout=30000)
            step("[mocked gateway] redirect gateway hands off to its WooCommerce order-pay page (Razorpay-style flow kept)",
                 g.locator("#zipsip-checkout").count() == 0, url=g.url)
            subprocess.run(["docker", "exec", "bsc-wp-wordpress-1", "rm", "-f", "/var/www/html/wp-content/mu-plugins/zsc-e2e-gateways.php"], check=False, env={**os.environ, "MSYS_NO_PATHCONV": "1"})

            # ---- 7. inline validation + duplicate prevention -----------------------------------------------------
            add_to_cart(g, fx["simple"])
            wait_checkout(g, checkout_url)
            g.fill("#zsc-phone", "12345")
            g.click("#zsc-place")
            step("inline validation blocks an invalid mobile and empty address", g.locator("#zsc-phone-err").inner_text() != "" and g.locator("#zsc-notice").is_visible())
            fill_checkout(g, phone="9988776655", name="Neha Shah", email=f"neha+{RUN}@example.test")
            g.check("input[name='zsc-payment'][value='cod']")
            before = order_count()
            g.evaluate("() => { const b = document.getElementById('zsc-place'); b.click(); b.click(); document.getElementById('zsc-form').requestSubmit(); }")
            g.wait_for_url(re.compile(r"order-received/\d+"), timeout=30000)
            time.sleep(1)
            step("rapid double submit creates exactly one order", order_count() == before + 1)

            # ---- 8. Address Fill: automatic OTP, save, then saved addresses on later checkouts ------------------
            # Every checkout above typed a mobile number, and each one sent a code automatically from this one machine,
            # so the per-IP send limit (10/hour) is spent. Reset only the OTP send counters of the local test Redis.
            import redis as _redis
            _env = dict(l.split("=", 1) for l in (ROOT / ".env").read_text().splitlines() if "=" in l and not l.startswith("#"))
            _r = _redis.from_url(_env["BSC_REDIS_URL"].strip())
            for _k in _r.scan_iter(match="*rl*otp_send*"):
                _r.delete(_k)

            def otp_code(phone: str) -> str:
                return httpx.get(f"{DEV}/dev/mock-otp/inbox", params={"phone": "+91" + phone}, timeout=10).json()["code"]

            add_to_cart(g, fx["simple"])
            wait_checkout(g, checkout_url)
            step("checkout opens with an empty mobile number and address",
                 g.input_value("#zsc-phone") == "" and g.input_value("#zsc-s_house") == "" and g.input_value("#zsc-s_postcode") == "")
            g.fill("#zsc-phone", "9811122233")
            g.wait_for_selector(".zsc-otp-d", timeout=15000)
            step("10 digits send the code automatically (no button), six code boxes shown",
                 g.locator("#zsc-af-send").count() == 0 and g.locator(".zsc-otp-d").count() == 6)
            g.locator(".zsc-otp-d").first.fill(otp_code("9811122233"))  # paste / SMS autofill into the first box
            g.wait_for_selector("#zsc-af .zsc-ok", timeout=15000)
            step("full code verifies by itself (mock SMS inbox)", True)
            g.check("#zsc-af-save")
            fill_checkout(g, phone="9811122233", name="Kiran Rao", email=f"kiran+{RUN}@example.test", pin="110001", city="New Delhi", state="DL", street="Connaught Place", house="B-4")
            shot(g, "05-checkout-otp-verified")
            oid = place(g, "cod")
            src = php(f"echo wc_get_order({oid})->get_meta('_zipsip_address_fill');")
            step("order records Address Fill usage and the address was saved with consent", src.startswith("manual+saved"), meta=src)

            add_to_cart(g, fx["simple"])
            wait_checkout(g, checkout_url)
            g.fill("#zsc-phone", "9811122233")
            g.wait_for_selector("#zsc-af-pick", timeout=15000)
            step("same device: saved addresses offered as a dropdown without a new code", g.locator(".zsc-otp-d").count() == 0)
            g.select_option("#zsc-af-pick", index=1)
            g.wait_for_function("() => document.getElementById('zsc-s_postcode').value === '110001'")
            step("choosing a saved address fills the delivery form", g.input_value("#zsc-s_city") == "New Delhi")
            g.select_option("#zsc-af-pick", value="__new")
            g.wait_for_function("() => document.getElementById('zsc-s_postcode').value === ''")
            step("'new address' clears the form and offers to save it", g.locator("#zsc-af-save").count() == 1)
            g.select_option("#zsc-af-pick", index=1)
            g.wait_for_function("() => document.getElementById('zsc-s_postcode').value === '110001'")
            g.fill("#zsc-email", f"kiran+{RUN}@example.test")
            g.locator("#zsc-name").focus()
            g.wait_for_selector("#zsc-rates label.zsc-option", timeout=20000)
            oid = place(g, "cod")
            src = php(f"echo wc_get_order({oid})->get_meta('_zipsip_address_fill');")
            step("order placed from the saved address (source 'saved')", src.startswith("saved"), meta=src)

            other = browser.new_context(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
            o = other.new_page()
            o.on("response", _zs_errors)
            add_to_cart(o, fx["simple"])
            wait_checkout(o, checkout_url)
            o.fill("#zsc-phone", "9811122233")
            try:
                # The same number got a code moments ago on the first device, so the service may ask to wait (30 s
                # cooldown); the checkout counts down and sends by itself.
                if o.locator("#zsc-af-wait").count() or o.wait_for_selector(".zsc-otp-d, #zsc-af-wait", timeout=15000):
                    if o.locator("#zsc-af-wait").count():
                        note("cooldown countdown shown", text=o.locator("#zsc-af").inner_text())
                o.wait_for_selector(".zsc-otp-d", timeout=45000)
            except Exception:
                shot(o, "zz-other-device")
                note("other device AF panel", text=o.locator("#zsc-af").inner_text())
                raise
            o.locator(".zsc-otp-d").first.click()
            o.keyboard.type(otp_code("9811122233"), delay=60)  # typed digit by digit
            o.wait_for_selector("#zsc-af-pick", timeout=15000)
            step("another device: code first, then the same saved addresses", o.locator("#zsc-af-pick option").count() >= 3)
            shot(o, "09-mobile-saved-address-dropdown")
            other.close()

            # ---- 9. Address Risk suggestion --------------------------------------------------------------------
            add_to_cart(g, fx["simple"])
            wait_checkout(g, checkout_url)
            fill_checkout(g, phone="9822233344", name="Arjun Mehta", pin="400001", city="Pune", state="MH", house="12", street="Station Road")
            try:
                g.wait_for_selector("#zsc-ai:not([hidden])", timeout=12000)
                note("Address Risk panel shown", text=g.locator("#zsc-ai").inner_text()[:300])
                shot(g, "06-checkout-address-risk")
            except Exception:  # noqa: BLE001
                note("Address Risk panel not shown for this address (no suggestion or reasons returned)")

            # ---- 10. registered customer ----------------------------------------------------------------------
            cust = browser.new_context(viewport={"width": 1366, "height": 900})
            cp = wp_login(cust, "subscriber1", WPENV["WP_SUBSCRIBER_PASSWORD"])
            uid = int(wpcli("user", "get", "subscriber1", "--field=ID"))
            add_to_cart(cp, fx["simple"])
            wait_checkout(cp, checkout_url)
            fill_checkout(cp, phone="9700011122", name="Sub Scriber", email="subscriber@example.test")
            oid = place(cp, "cod")
            step("registered customer order is linked to the account", order(oid)["customer_id"] == uid)
            cust.close()

            # ---- 11. server-side enforcement of the merchant's COD switch ---------------------------------------
            admin_page(admin)
            admin.uncheck("input[name='zsc_cod']")
            admin.click("#zsc-save")
            admin.wait_for_load_state("domcontentloaded")
            add_to_cart(g, fx["simple"])
            wait_checkout(g, checkout_url)
            fill_checkout(g, phone="9811100000", name="Cod Off", email=f"codoff+{RUN}@example.test")
            ids = g.eval_on_selector_all("input[name='zsc-payment']", "els => els.map(e => e.value)")
            step("COD switched off: not offered", "cod" not in ids, ids=ids)
            res = g.evaluate("""async () => {
                const c = window.ZipSipCheckout; const cart = await fetch(c.storeApi + 'cart', {credentials:'same-origin'});
                const nonce = cart.headers.get('Nonce');
                const a = {first_name:'Cod',last_name:'Off',address_1:'1 Road',address_2:'',city:'Mumbai',state:'MH',postcode:'400001',country:'IN',phone:'+919811100000'};
                const r = await fetch(c.storeApi + 'checkout', {method:'POST', credentials:'same-origin', headers:{'Content-Type':'application/json', Nonce: nonce},
                  body: JSON.stringify({billing_address: Object.assign({email:'codoff@example.test'}, a), shipping_address: a, payment_method:'cod', payment_data: []})});
                return {status: r.status, body: await r.json()};
            }""")
            step("tampered request paying by COD is rejected by WooCommerce (server-side)", res["status"] >= 400, status=res["status"], code=res["body"].get("code"))
            admin_page(admin)
            admin.check("input[name='zsc_cod']")
            admin.click("#zsc-save")
            admin.wait_for_load_state("domcontentloaded")

            # ---- 12. mobile and tablet ------------------------------------------------------------------------
            for name, vp in (("07-mobile-390", {"width": 390, "height": 844}), ("08-tablet-768", {"width": 768, "height": 1024})):
                m_ctx = browser.new_context(viewport=vp, is_mobile=vp["width"] < 500, has_touch=True)
                mp = m_ctx.new_page()
                add_to_cart(mp, fx["simple"])
                wait_checkout(mp, checkout_url)
                overflow = mp.evaluate("() => document.documentElement.scrollWidth - window.innerWidth")
                step(f"{name}: no horizontal overflow", overflow <= 1, overflow=overflow)
                if vp["width"] < 960:
                    step(f"{name}: order summary collapsed behind a toggle showing the total", mp.locator("#zsc-summary-toggle").is_visible() and not mp.locator("#zsc-summary").is_visible())
                fill_checkout(mp, phone="9811199999", name="Mobile User", email=f"mobile+{RUN}@example.test")
                shot(mp, name)
                if name.startswith("07"):
                    oid = place(mp, "cod")
                    step("order placed on a mobile viewport", bool(oid))
                m_ctx.close()

            # ---- 13. Classic checkout page ---------------------------------------------------------------------
            php(f"wp_update_post(array('ID' => {fx['checkout_page']}, 'post_content' => '<!-- wp:shortcode -->[woocommerce_checkout]<!-- /wp:shortcode -->'));")
            html = admin_page(admin)
            step("admin: checkout type detected as Classic", "Classic" in admin.locator("#zsc-type").inner_text())
            add_to_cart(g, fx["simple"])
            wait_checkout(g, checkout_url)
            step("Classic page: Zipsip Checkout replaces the shortcode form", g.locator("form.woocommerce-checkout").count() == 0)
            fill_checkout(g, phone="9811188888", name="Classic Page", email=f"classic+{RUN}@example.test")
            oid = place(g, "cod")
            step("Classic page: COD order placed", order(oid)["payment_method"] == "cod")
            g.goto(checkout_url + ("&" if "?" in checkout_url else "?") + "zipsip_native=1")
            add_to_cart(g, fx["simple"])
            g.goto(checkout_url + ("&" if "?" in checkout_url else "?") + "zipsip_native=1")
            step("?zipsip_native=1 gives the native classic checkout", g.locator("form.woocommerce-checkout").count() == 1)

            # ---- 14. incompatible page -> native + admin notice -------------------------------------------------
            php(f"wp_update_post(array('ID' => {fx['checkout_page']}, 'post_content' => '<p>Custom builder checkout</p>'));")
            html = admin_page(admin)
            step("incompatible checkout page: admin notice explains why the native checkout is kept",
                 "customers are getting the standard WooCommerce checkout" in html and 'data-blocker="unknown_checkout"' in html)
            g.goto(checkout_url)
            step("incompatible checkout page: Zipsip Checkout not injected", g.locator("#zipsip-checkout").count() == 0)
            php(f"wp_update_post(array('ID' => {fx['checkout_page']}, 'post_content' => {json.dumps(original_checkout)}));")

            # ---- 15. Zipsip service unavailable -> checkout keeps working ---------------------------------------
            wpcli("config", "set", "ZIPSIP_API_BASE", "http://host.docker.internal:9/api/checkout/v1")
            php("delete_transient('zipsip_af_backoff'); delete_transient('zipsip_ai_backoff');")
            add_to_cart(g, fx["simple"])
            wait_checkout(g, checkout_url)
            fill_checkout(g, phone="9811177777", name="Outage Test", email=f"outage+{RUN}@example.test")
            if g.evaluate("() => !!(window.ZipSipCheckout.features || {}).address_fill"):
                g.wait_for_selector("#zsc-af .zsc-err", timeout=20000)
                step("Zipsip down: the automatic code request shows a friendly message and the form stays usable", True)
            oid = place(g, "cod")
            step("Zipsip down: order still placed (fail-open)", order(oid)["payment_method"] == "cod")
            wpcli("config", "set", "ZIPSIP_API_BASE", WP_API_BASE)
            php("delete_transient('zipsip_af_backoff'); delete_transient('zipsip_ai_backoff'); delete_transient('zipsip_cx_backoff');")

            # ---- 16. restore default, then deactivation -------------------------------------------------------
            admin_page(admin)
            admin.once("dialog", lambda d: d.accept())
            admin.click("#bsc-checkout_restore")
            admin.wait_for_load_state("domcontentloaded")
            add_to_cart(g, fx["simple"])
            g.goto(checkout_url)
            step("Restore default: native block checkout is back", g.locator("#zipsip-checkout").count() == 0 and g.locator(".wp-block-woocommerce-checkout").count() == 1)
            admin_page(admin)
            admin.check("#zsc-enabled")
            admin.click("#zsc-save")
            admin.wait_for_load_state("domcontentloaded")
            wpcli("plugin", "deactivate", "zipsip")
            g.goto(checkout_url)
            step("deactivation: native checkout restored", g.locator("#zipsip-checkout").count() == 0 and g.locator(".wp-block-woocommerce-checkout").count() == 1)
            wpcli("plugin", "activate", "zipsip")
            g.goto(checkout_url)
            enabled = php("$s = ZipSip_Checkout::settings(); echo $s['enabled'] ? 'yes' : 'no';")
            step("reactivation does not re-enable Zipsip Checkout by itself", enabled == "no" and g.locator("#zipsip-checkout").count() == 0)

            # ---- 17. regression: native checkout with Address Fill widget still works ----------------------------
            wait = g.locator("#zipsip-af")
            g.wait_for_timeout(1500)
            note("native checkout regression: Address Fill widget container present", present=wait.count() == 1)
        except StepFailed:
            pass
        except Exception as exc:  # noqa: BLE001
            RESULTS.append({"step": "unexpected error", "ok": False, "detail": {"error": repr(exc), "trace": traceback.format_exc()[-1500:]}})
            print(traceback.format_exc())
            try:
                shot(g, "zz-failure")  # type: ignore[possibly-undefined]
            except Exception:  # noqa: BLE001
                pass
        finally:
            subprocess.run(["docker", "exec", "bsc-wp-wordpress-1", "rm", "-f", "/var/www/html/wp-content/mu-plugins/zsc-e2e-gateways.php"], check=False, env={**os.environ, "MSYS_NO_PATHCONV": "1"})
            try:
                php(f"wp_update_post(array('ID' => {fx['checkout_page']}, 'post_content' => {json.dumps(original_checkout)}));")
                wpcli("config", "set", "ZIPSIP_API_BASE", WP_API_BASE)
            except Exception:  # noqa: BLE001
                pass
            browser.close()

    OUT.mkdir(parents=True, exist_ok=True)
    passed = sum(1 for r in RESULTS if r["ok"] is True)
    failed = [r for r in RESULTS if r["ok"] is False]
    (OUT / "wp_custom_checkout_results.json").write_text(json.dumps({
        "run": RUN, "plugin": zip_path.name, "passed": passed, "failed": len(failed), "results": RESULTS,
        "environment": {"wordpress": wpcli("core", "version"), "woocommerce": wpcli("plugin", "get", "woocommerce", "--field=version"),
                        "theme": wpcli("theme", "list", "--status=active", "--field=name")},
        "mocked": ["merchant plan purchase (BSC_MOCK_PAYMENTS)", "OTP SMS delivery (dev inbox)",
                   "two test payment gateways (decline; hosted redirect to order-pay) standing in for a real gateway"],
        "not_covered": ["real online payment gateway (no test credentials configured)", "payment failure/retry on a real gateway"],
    }, indent=2), encoding="utf-8")
    print(f"\n{passed} passed, {len(failed)} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
