"""Local benchmark of the Address Fill paths (Phase 3). NOT a production checkout benchmark.

Section "api": store -> BigShip service (Docker, runtime DB role with RLS, real Redis), over real HTTP.
Section "wordpress": shopper browser -> WordPress REST proxy (real plugin, PHP) -> BigShip service.

Production rate limits stay ON, so every OTP sample uses a fresh synthetic phone and checkout session.
MOCKED: VaaS and the OTP provider (no SMS round trip is included; real OTP delivery latency is provider-bound, Q4).

    python scripts/benchmark_phase3.py [--n 60] [--wp]   ->  docs/phase3/benchmark_results.json
"""

from __future__ import annotations

import argparse
import json
import re
import secrets
import statistics
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.core.security import pkce_challenge, sign_webhook  # noqa: E402
from app.integrations.bigship_vaas.mock_subscriptions import subscription_event  # noqa: E402

BASE = "http://localhost:18100"
API = f"{BASE}/api/v1"
WP = "http://localhost:18180"


def pct(values: list[float], p: float) -> float:
    s = sorted(values)
    return round(s[min(len(s) - 1, int(round(p / 100 * (len(s) - 1))))], 2)


def summary(values: list[float]) -> dict[str, float]:
    return {"n": len(values), "p50_ms": pct(values, 50), "p95_ms": pct(values, 95), "p99_ms": pct(values, 99),
            "mean_ms": round(statistics.fmean(values), 2), "max_ms": round(max(values), 2)}


def env(path: Path) -> dict[str, str]:
    out = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip('"')
    return out


def timed(fn) -> tuple[float, httpx.Response]:  # type: ignore[no-untyped-def]
    t0 = time.perf_counter()
    r = fn()
    return (time.perf_counter() - t0) * 1000, r


def phone() -> str:
    return "+9199" + f"{secrets.randbelow(10**8):08d}"


def connect_store(c: httpx.Client, ref: str) -> dict[str, str]:
    secret = json.loads(env(ROOT / ".env")["BSC_VAAS_WEBHOOK_SECRETS"])[0].encode()
    body = json.dumps(subscription_event(merchant_ref=ref, product_code="ADDRESS_FILL", status="active"), separators=(",", ":")).encode()
    c.post(f"{API}/webhooks/vaas", content=body, headers={"X-BSC-Signature": sign_webhook(body, secret), "Content-Type": "application/json"})
    uid, site = str(uuid.uuid4()), f"https://bench-{secrets.token_hex(4)}.example.in"
    c.post(f"{API}/plugins/installations", json={"installation_uid": uid, "site_url": site, "environment": "sandbox", "plugin_version": "0.2.0",
                                                 "wp_version": "7.1.5", "wc_version": "11.3.1", "php_version": "8.2.12",
                                                 "capabilities": {"classic_checkout": True, "checkout_blocks": True, "hpos": True}})
    verifier, state = secrets.token_urlsafe(48), secrets.token_urlsafe(24)
    init = c.post(f"{API}/connect/initiate", json={"installation_uid": uid, "site_url": site, "redirect_uri": f"{site}/wp-admin/admin.php?page=bigship-checkout",
                                                   "code_challenge": pkce_challenge(verifier), "code_challenge_method": "S256", "state": state,
                                                   "environment": "sandbox"}).json()
    merchant = {"Authorization": f"Bearer mock-merchant:{ref}"}
    appr = c.post(f"{API}/connect/authorize", headers=merchant, json={"connect_request_id": init["connect_request_id"], "decision": "approve", "store_name": "Bench"}).json()
    code = dict(httpx.URL(appr["redirect_to"]).params)["code"]
    tok = c.post(f"{API}/connect/token", json={"grant_type": "authorization_code", "code": code, "code_verifier": verifier, "installation_uid": uid,
                                               "redirect_uri": f"{site}/wp-admin/admin.php?page=bigship-checkout"}).json()
    h = {"Authorization": f"Bearer {tok['access_token']}", "X-BigShip-Site": site}
    cfg = c.get(f"{API}/stores/{tok['store_id']}/config", headers=h)
    cfg = c.get(f"{API}/stores/{tok['store_id']}/config", headers=merchant)
    c.patch(f"{API}/stores/{tok['store_id']}/config", headers={**merchant, "If-Match": cfg.headers["etag"]}, json={"modules": {"ADDRESS_FILL": {"enabled": True}}})
    c.post(f"{API}/plugins/heartbeat", headers=h, json={"plugin_version": "0.2.0", "wp_version": "7.1.5", "wc_version": "11.3.1", "php_version": "8.2.12",
                                                         "config_revision": None, "operational_status": "ok",
                                                         "capabilities": {"classic_checkout": True, "checkout_blocks": True, "hpos": True}})
    checks = {k: True for k in ("php_compatible", "wordpress_compatible", "woocommerce_active", "credentials_valid", "entitlements_synced",
                                "configuration_synced", "heartbeat_sent", "checkout_unaffected")}
    act = c.post(f"{API}/plugins/activation", headers=h, json={"checks": checks}).json()
    assert act.get("activated"), act
    return {"store_id": tok["store_id"], **h}


def api_section(n: int) -> dict[str, Any]:
    c = httpx.Client(timeout=30)
    store = connect_store(c, f"BENCH{int(time.time())}")
    sid = store.pop("store_id")
    h = store
    t: dict[str, list[float]] = {k: [] for k in ("otp_send", "otp_verify", "session_status", "list_addresses", "select_address",
                                                 "save_address_dedupe", "assist", "confirm")}
    token = None
    for _ in range(n):
        p, cs = phone(), secrets.token_urlsafe(24)
        ms, r = timed(lambda: c.post(f"{API}/customers/otp/send", json={"phone": p, "checkout_session": cs}, headers=h))  # noqa: B023
        assert r.status_code == 202, r.text
        t["otp_send"].append(ms)
        code = c.get(f"{BASE}/dev/mock-otp/inbox", params={"phone": p}).json()["code"]
        ms, r = timed(lambda: c.post(f"{API}/customers/otp/verify", json={"challenge_id": r.json()["challenge_id"], "code": code, "checkout_session": cs}, headers=h))  # noqa: B023
        assert r.status_code == 200, r.text
        t["otp_verify"].append(ms)
        token = r.json()["session_token"]
    ch = {**h, "X-BigShip-Customer-Session": token}
    addr = {"first_name": "Bench", "line1": "House 1, Test Lane", "city": "Pune", "state": "MH", "pincode": "411001"}
    saved = c.post(f"{API}/address-fill/addresses", headers=ch, json={"address": addr, "consent": {"address_save": True, "notice_version": "2026-11-v1"}}).json()
    aid = saved["address"]["id"]
    for _ in range(n):
        t["session_status"].append(timed(lambda: c.get(f"{API}/customers/session", headers=ch))[0])
        t["list_addresses"].append(timed(lambda: c.get(f"{API}/address-fill/addresses", headers=ch))[0])
        ms, r = timed(lambda: c.post(f"{API}/address-fill/addresses/{aid}/select", json={"checkout_session": secrets.token_urlsafe(24)}, headers=ch))
        assert r.status_code == 200
        t["select_address"].append(ms)
        t["save_address_dedupe"].append(timed(lambda: c.post(f"{API}/address-fill/addresses", headers=ch,
                                                             json={"address": addr, "consent": {"address_save": True, "notice_version": "2026-11-v1"}}))[0])
        t["assist"].append(timed(lambda: c.post(f"{API}/address-fill/assist", headers=h, json={"address": addr}))[0])
        t["confirm"].append(timed(lambda: c.post(f"{API}/address-fill/confirm", headers=ch, json={
            "checkout_session": secrets.token_urlsafe(24), "source": "saved", "address_id": aid, "address": addr}))[0])
    usage = c.get(f"{API}/stores/{sid}/usage", headers=h).json()["products"]["ADDRESS_FILL"]["sandbox"]
    return {"timings": {k: summary(v) for k, v in t.items()}, "usage_after_run": {k: v["merchant_used"] for k, v in usage.items()}}


def reset_local_ip_limits() -> int:
    """LOCAL ONLY: the E2E run and this benchmark share one shopper IP (the Docker gateway), so the per-IP OTP limit
    (10/hour) would block the sample. Clear just those counters; every other limit stays enforced."""
    pw = env(ROOT / ".env")["BSC_LOCAL_REDIS_PASSWORD"]
    keys = subprocess.run(["docker", "exec", "bsc-redis-1", "redis-cli", "-a", pw, "--no-auth-warning", "--scan", "--pattern", "bsc:rl:otp_send_ip_h:*"],
                          capture_output=True, text=True, check=True).stdout.split()
    for k in keys:
        subprocess.run(["docker", "exec", "bsc-redis-1", "redis-cli", "-a", pw, "--no-auth-warning", "DEL", k], capture_output=True, check=True)
    return len(keys)


def wp_section(n: int) -> dict[str, Any]:
    """Through the real plugin. Needs a connected store with Address Fill enabled (run scripts/wp_address_fill_e2e.py first)."""
    reset_local_ip_limits()
    pid = subprocess.run(["docker", "compose", "-f", str(ROOT / "connectors/woocommerce/local/docker-compose.yml"), "--env-file",
                          str(ROOT / "connectors/woocommerce/local/.env"), "run", "--rm", "-T", "wpcli", "wp", "wc", "product", "list", "--user=admin",
                          "--sku=BSC-TEST-1", "--field=id"], capture_output=True, text=True, env={**__import__("os").environ, "MSYS_NO_PATHCONV": "1"}).stdout.strip()
    b = httpx.Client(timeout=30, follow_redirects=True)
    b.get(f"{WP}/?add-to-cart={pid}")
    page = b.get(f"{WP}/checkout/").text
    m = re.search(r'"token":"([0-9a-f]{64})"', page)
    assert m, "Address Fill widget config not found on checkout (is the plugin connected and Address Fill enabled?)"
    hdr = {"X-BigShip-AF-Token": m.group(1), "Content-Type": "application/json"}
    rest = f"{WP}/wp-json/bigship-checkout/v1/af/"
    p10 = "99" + f"{secrets.randbelow(10**8):08d}"
    t: dict[str, list[float]] = {"wp_otp_send": [], "wp_otp_verify": [], "wp_list_addresses": [], "wp_select_address": []}
    ms, r = timed(lambda: b.post(rest + "otp/send", json={"phone": p10}, headers=hdr))
    assert r.status_code == 200, r.text
    t["wp_otp_send"].append(ms)
    code = httpx.get(f"{BASE}/dev/mock-otp/inbox", params={"phone": p10}).json()["code"]
    ms, r = timed(lambda: b.post(rest + "otp/verify", json={"code": code}, headers=hdr))
    assert r.status_code == 200, r.text
    t["wp_otp_verify"].append(ms)
    # Seed one saved address through the real save path: preference + order hook is exercised by the E2E; here we
    # use the list (empty or not) and select when present.
    for _ in range(n):
        ms, r = timed(lambda: b.get(rest + "addresses", headers=hdr))
        assert r.status_code == 200, r.text
        t["wp_list_addresses"].append(ms)
        items = r.json().get("items", [])
        if items:
            t["wp_select_address"].append(timed(lambda: b.post(rest + f"addresses/{items[0]['id']}/select", headers=hdr))[0])  # noqa: B023
    return {"timings": {k: summary(v) for k, v in t.items() if v}}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=60)
    ap.add_argument("--wp", action="store_true")
    args = ap.parse_args()
    out: dict[str, Any] = {
        "environment": "local Docker Desktop (Windows 11), single uvicorn worker, PostgreSQL 16 + Redis 7 containers; WordPress 7.1.5 / WooCommerce 11.3.1 / PHP 8.2 (Apache)",
        "disclaimer": "Local measurements. Not production checkout benchmarks. No SMS delivery time is included (mock OTP provider).",
        "run_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "api": api_section(args.n),
    }
    if args.wp:
        out["wordpress_proxy"] = wp_section(min(args.n, 40))
    target = ROOT / "docs" / "phase3" / "benchmark_results.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(out, indent=2), encoding="utf-8")
    print(json.dumps({k: v for k, v in out.items() if k in ("api", "wordpress_proxy")}, indent=1))


if __name__ == "__main__":
    main()
