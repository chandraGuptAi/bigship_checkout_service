"""Local benchmark of the Address Intelligence paths (Phase 4). NOT a production benchmark.

Sections
  engine     the deterministic engine in-process (pure function, no I/O): per-call latency and throughput.
  api        store -> BigShip service (Docker, runtime DB role with RLS, real PostgreSQL + Redis) over real HTTP, sequential requests.
  wordpress  shopper browser-equivalent -> WordPress REST proxy (real plugin, PHP) -> service. Needs a connected store with Address
             Intelligence enabled (run scripts/wp_address_intelligence_e2e.py first; it leaves the plugin installed).

Everything runs on one developer machine with Docker Desktop, the synthetic postal fixture and a mocked VaaS; numbers are local
sequential latencies, not capacity or production figures. No external address provider is called (all disabled).

    python scripts/benchmark_phase4.py [--n 60] [--wp]   ->  docs/phase4/benchmark_results.json
"""

from __future__ import annotations

import argparse
import json
import platform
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
from app.modules.address_intelligence.engine import assess  # noqa: E402
from app.modules.address_intelligence.rules import get_rules  # noqa: E402
from app.shared.address.types import PostOfficeRecord, ReferenceEvidence, StructuredAddress  # noqa: E402
from scripts.benchmark_phase3 import env, pct, summary, timed  # noqa: E402

BASE = "http://localhost:18100"
API = f"{BASE}/api/v1"
AI = f"{API}/address-intelligence"
WP = "http://localhost:18180"
OUT = ROOT / "docs" / "phase4"

GOOD = {"first_name": "Bench", "line1": "Flat 12, Sea Breeze Apartments, 14th Road", "line2": "Hill Road, Bandra West", "city": "Mumbai",
        "state": "MH", "pincode": "400050", "country": "IN"}
WEAK = {"line1": "near temple", "city": "Pune", "state": "MH", "pincode": "400050", "country": "IN"}
FIX = {"line1": "Flat 12, Sea Breeze Apartments, 14th Road", "line2": "Hill Road", "city": "Mumbay", "state": "MH", "pincode": "400050", "country": "IN"}


def engine_section(n: int) -> dict[str, Any]:
    recs = tuple(PostOfficeRecord("400050", p, "Mumbai", "MH", "MAHARASHTRA") for p in ("Sea View SO", "Hill Road BO", "Lotus Nagar SO"))
    ref = ReferenceEvidence(True, "400050", True, recs, "bench", "synthetic_fixture", "bench")
    rules = get_rules()
    out: dict[str, Any] = {}
    for name, a in (("good", GOOD), ("weak", WEAK), ("fixable", FIX)):
        addr = StructuredAddress(**{k: v for k, v in a.items() if k in StructuredAddress.__dataclass_fields__})
        times = []
        for _ in range(n):
            t0 = time.perf_counter()
            assess(addr, ref, rules)
            times.append((time.perf_counter() - t0) * 1000)
        s = summary(times)
        s["throughput_per_s_single_core"] = round(1000 / s["mean_ms"])
        out[name] = s
    return out


def connect_ai_store(c: httpx.Client, ref: str, *, enable: bool = True) -> dict[str, str]:
    secret = json.loads(env(ROOT / ".env")["BSC_VAAS_WEBHOOK_SECRETS"])[0].encode()
    body = json.dumps(subscription_event(merchant_ref=ref, product_code="ADDRESS_INTELLIGENCE", status="active"), separators=(",", ":")).encode()
    c.post(f"{API}/webhooks/vaas", content=body, headers={"X-BSC-Signature": sign_webhook(body, secret), "Content-Type": "application/json"})
    uid, site = str(uuid.uuid4()), f"https://bench4-{secrets.token_hex(4)}.example.in"
    caps = {"classic_checkout": True, "checkout_blocks": True, "hpos": True}
    ver = {"plugin_version": "0.3.0", "wp_version": "7.1.5", "wc_version": "11.3.1", "php_version": "8.2.12"}
    c.post(f"{API}/plugins/installations", json={"installation_uid": uid, "site_url": site, "environment": "sandbox", **ver, "capabilities": caps})
    verifier, state = secrets.token_urlsafe(48), secrets.token_urlsafe(24)
    redirect = f"{site}/wp-admin/admin.php?page=bigship-checkout"
    init = c.post(f"{API}/connect/initiate", json={"installation_uid": uid, "site_url": site, "redirect_uri": redirect, "code_challenge": pkce_challenge(verifier),
                                                   "code_challenge_method": "S256", "state": state, "environment": "sandbox"}).json()
    merchant = {"Authorization": f"Bearer mock-merchant:{ref}"}
    appr = c.post(f"{API}/connect/authorize", headers=merchant, json={"connect_request_id": init["connect_request_id"], "decision": "approve",
                                                                      "store_name": "Bench4"}).json()
    code = dict(httpx.URL(appr["redirect_to"]).params)["code"]
    tok = c.post(f"{API}/connect/token", json={"grant_type": "authorization_code", "code": code, "code_verifier": verifier, "installation_uid": uid,
                                               "redirect_uri": redirect}).json()
    h = {"Authorization": f"Bearer {tok['access_token']}", "X-BigShip-Site": site}
    c.get(f"{API}/stores/{tok['store_id']}/config", headers=h)
    cfg = c.get(f"{API}/stores/{tok['store_id']}/config", headers=merchant)
    c.patch(f"{API}/stores/{tok['store_id']}/config", headers={**merchant, "If-Match": cfg.headers["etag"]},
            json={"modules": {"ADDRESS_INTELLIGENCE": {"enabled": enable}}})
    c.post(f"{API}/plugins/heartbeat", headers=h, json={**ver, "config_revision": None, "operational_status": "ok", "capabilities": caps})
    checks = {k: True for k in ("php_compatible", "wordpress_compatible", "woocommerce_active", "credentials_valid", "entitlements_synced",
                                "configuration_synced", "heartbeat_sent", "checkout_unaffected")}
    assert c.post(f"{API}/plugins/activation", headers=h, json={"checks": checks}).json().get("activated")
    return {"store_id": tok["store_id"], "merchant_ref": ref, **h}


def api_section(n: int) -> dict[str, Any]:
    c = httpx.Client(timeout=30)
    store = connect_ai_store(c, f"BENCH4{int(time.time())}")
    sid, ref = store.pop("store_id"), store.pop("merchant_ref")
    h = store
    merchant = {"Authorization": f"Bearer mock-merchant:{ref}"}
    t: dict[str, list[float]] = {k: [] for k in ("verify", "normalize", "suggest", "score_checkout", "score_replay", "order_assess", "get_order_view",
                                                 "list_assessments", "list_reviews", "review_detail", "review_action", "analytics_overview",
                                                 "analytics_daily")}
    review_ids: list[str] = []
    replay_session = secrets.token_urlsafe(24)
    replay_body = {"address": FIX, "checkout_session": replay_session}
    assert c.post(f"{AI}/score", json=replay_body, headers=h).status_code == 201
    for i in range(n):
        addr = [GOOD, WEAK, FIX][i % 3]
        for name, path in (("verify", "/verify"), ("normalize", "/normalize"), ("suggest", "/suggest")):
            ms, r = timed(lambda p=path, a=addr: c.post(f"{AI}{p}", json={"address": a}, headers=h))  # type: ignore[misc]
            assert r.status_code == 200, r.text
            t[name].append(ms)
        ms, r = timed(lambda a=addr: c.post(f"{AI}/score", json={"address": a, "checkout_session": secrets.token_urlsafe(24)}, headers=h))
        assert r.status_code == 201, r.text
        t["score_checkout"].append(ms)
        ms, r = timed(lambda: c.post(f"{AI}/score", json=replay_body, headers=h))
        assert r.status_code == 200 and r.json()["replayed"], r.text
        t["score_replay"].append(ms)
        order = f"bench-{uuid.uuid4().hex[:10]}"
        ms, r = timed(lambda: c.post(f"{AI}/orders/assess", json={"order_ref": order, "address": WEAK}, headers=h))  # noqa: B023
        assert r.status_code == 201, r.text
        t["order_assess"].append(ms)
        review_ids.append(r.json()["review_id"])
        t["get_order_view"].append(timed(lambda: c.get(f"{AI}/orders/{order}", headers=h))[0])  # noqa: B023
    for rid in review_ids:
        t["review_detail"].append(timed(lambda: c.get(f"{AI}/reviews/{rid}", headers=merchant))[0])  # noqa: B023
        ms, r = timed(lambda: c.post(f"{AI}/reviews/{rid}/actions", json={"action": "confirm"}, headers=merchant))  # noqa: B023
        assert r.status_code == 200, r.text
        t["review_action"].append(ms)
    for _ in range(max(10, n // 3)):
        t["list_assessments"].append(timed(lambda: c.get(f"{AI}/assessments", params={"limit": 50}, headers=merchant))[0])
        t["list_reviews"].append(timed(lambda: c.get(f"{AI}/reviews", params={"limit": 50}, headers=merchant))[0])
        t["analytics_overview"].append(timed(lambda: c.get(f"{AI}/analytics/overview", headers=merchant))[0])
        t["analytics_daily"].append(timed(lambda: c.get(f"{AI}/analytics/daily", headers=merchant))[0])
    usage = c.get(f"{API}/stores/{sid}/usage", headers=h).json()["products"]["ADDRESS_INTELLIGENCE"]["sandbox"]
    return {"timings": {k: summary(v) for k, v in t.items()}, "usage_after_run": {k: v["merchant_used"] for k, v in usage.items()}}


def wp_section(n: int) -> dict[str, Any]:
    """Shopper-side call through the real plugin REST proxy (needs the E2E-connected store with Address Intelligence enabled)."""
    pid = subprocess.run(["docker", "compose", "-f", str(ROOT / "connectors/woocommerce/local/docker-compose.yml"), "--env-file",  # noqa: S603
                          str(ROOT / "connectors/woocommerce/local/.env"), "run", "--rm", "-T", "wpcli", "wp", "wc", "product", "list", "--user=admin",
                          "--sku=BSC-TEST-1", "--field=id"], capture_output=True, text=True, env={**__import__("os").environ, "MSYS_NO_PATHCONV": "1"}).stdout.strip()
    b = httpx.Client(timeout=30, follow_redirects=True)
    b.get(f"{WP}/?add-to-cart={pid}")
    page = b.get(f"{WP}/checkout/").text
    m = re.search(r'"token":"([0-9a-f]{64})"', page[page.find("BigShipAI"):]) if "BigShipAI" in page else None
    assert m, "Address Intelligence checkout config not found (connect the plugin, enable the module, run the AI E2E first)"
    hdr = {"X-BigShip-AI-Token": m.group(1), "Content-Type": "application/json"}
    rest = f"{WP}/wp-json/bigship-checkout/v1/ai/assess"
    times, cold = [], None
    for i in range(n):
        a = {"address_1": [GOOD, WEAK, FIX][i % 3]["line1"] + f" {i}", "city": [GOOD, WEAK, FIX][i % 3]["city"], "state": "MH", "postcode": "400050",
             "country": "IN"}
        ms, r = timed(lambda: b.post(rest, json={"address": a}, headers=hdr))  # noqa: B023
        assert r.status_code == 200 and r.json().get("ok"), r.text
        if cold is None:
            cold = round(ms, 2)
        times.append(ms)
    return {"wp_ai_assess": summary(times), "first_call_ms": cold}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=60)
    ap.add_argument("--wp", action="store_true")
    a = ap.parse_args()
    ready = httpx.get(f"{BASE}/health/ready", timeout=5).json()
    assert ready["status"] == "ready", ready
    res: dict[str, Any] = {
        "measured_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "environment": {"machine": platform.processor() or platform.machine(), "os": platform.platform(), "python": platform.python_version(),
                        "note": "one developer machine, Docker Desktop, sequential single-client requests, synthetic postal fixture, mocked VaaS, "
                                "external providers disabled; NOT a capacity or production benchmark"},
        "engine_ms_per_call": engine_section(max(2000, a.n * 40)),
        "api": api_section(a.n),
    }
    if a.wp:
        res["wordpress"] = wp_section(a.n)
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "benchmark_results.json").write_text(json.dumps(res, indent=2), encoding="utf-8")
    print(json.dumps({"engine": res["engine_ms_per_call"], "api_p95_ms": {k: v["p95_ms"] for k, v in res["api"]["timings"].items()},
                      "wordpress": res.get("wordpress")}, indent=2))
    return 0


if __name__ == "__main__":
    _ = (statistics, pct)
    sys.exit(main())
