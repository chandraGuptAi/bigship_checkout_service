"""Capture screenshots of the real WordPress admin panel during a real connect flow (Playwright, Chromium).

    python scripts/wp_screenshots.py   ->  docs/phase2/screenshots/*.png

The consent screen is the service's MOCK VaaS page (development only), and it is labelled as such in the image.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(ROOT / ".playwright"))
from playwright.sync_api import sync_playwright  # noqa: E402

WP = "http://localhost:18180"
OUT = ROOT / "docs" / "phase2" / "screenshots"


def wp_password() -> str:
    for line in (ROOT / "connectors/woocommerce/local/.env").read_text().splitlines():
        if line.startswith("WP_ADMIN_PASSWORD="):
            return line.split("=", 1)[1].strip()
    raise SystemExit("WP_ADMIN_PASSWORD missing")


def mock_vaas_purchase(ref: str, product: str) -> None:
    """MOCK VaaS: signed subscription.updated webhook through the real receiver."""
    import json

    import httpx

    sys.path.insert(0, str(ROOT))
    from app.core.security import sign_webhook
    from app.integrations.bigship_vaas.mock_subscriptions import subscription_event

    env = dict(line.split("=", 1) for line in (ROOT / ".env").read_text().splitlines() if "=" in line and not line.startswith("#"))
    secret = json.loads(env["BSC_VAAS_WEBHOOK_SECRETS"])[0].encode()
    body = json.dumps(subscription_event(merchant_ref=ref, product_code=product, status="active")).encode()
    httpx.post("http://localhost:18100/api/v1/webhooks/vaas", content=body, headers={"X-BSC-Signature": sign_webhook(body, secret)}).raise_for_status()


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": 1400, "height": 1000})
        page.goto(f"{WP}/wp-login.php")
        page.fill("#user_login", "admin")
        page.fill("#user_pass", wp_password())
        page.click("#wp-submit")
        page.wait_for_url("**/wp-admin/**")

        page.goto(f"{WP}/wp-admin/plugins.php")
        page.screenshot(path=str(OUT / "01-plugins-list.png"), full_page=True)

        page.goto(f"{WP}/wp-admin/admin.php?page=bigship-checkout")
        page.screenshot(path=str(OUT / "02-bigship-disconnected.png"), full_page=True)

        if page.locator("#bsc-connect").count():
            page.click("#bsc-connect")
            page.wait_for_url("**/dev/mock-vaas/connect**")
            page.screenshot(path=str(OUT / "03-mock-vaas-consent.png"), full_page=True)
            page.click("button[value=approve]")
            page.wait_for_url("**/wp-admin/admin.php?page=bigship-checkout*", timeout=30_000)
            page.wait_for_load_state("networkidle")
        # DEMO001 has no subscription yet: the server refuses activation (installation stays TESTING).
        page.screenshot(path=str(OUT / "04-connected-no-subscription-testing.png"), full_page=True)

        mock_vaas_purchase("DEMO001", "ADDRESS_FILL")
        mock_vaas_purchase("DEMO001", "ADDRESS_INTELLIGENCE")
        page.click("#bsc-test")
        page.wait_for_load_state("networkidle")
        page.screenshot(path=str(OUT / "05-connected-active-after-mock-purchase.png"), full_page=True)

        page.goto(f"{WP}/checkout/")
        page.wait_for_load_state("networkidle")
        page.screenshot(path=str(OUT / "06-storefront-checkout-unchanged.png"), full_page=True)
        browser.close()
    print("\n".join(sorted(str(f.relative_to(ROOT)) for f in OUT.glob("*.png"))))
    return 0


if __name__ == "__main__":
    sys.exit(main())
