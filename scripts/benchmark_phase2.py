"""Local benchmark of the store-to-backend path (Phase 2). NOT a production checkout benchmark.

Measures, against the running Docker service (runtime DB role with RLS, real Redis):
  connect flow (register + initiate + approve + token), token exchange, refresh, entitlements (cold / warm cache /
  304), config (200 / 304), heartbeat latency and throughput, and database behaviour (transactions per request,
  index vs sequential scans, query plan of the hot lookup).

Production rate limits stay ON, so sample sizes are chosen to stay under them (20 connects/min per IP, 30
refreshes/min per installation, 60 heartbeats/hour per installation).

    python scripts/benchmark_phase2.py [--iterations 200]  ->  docs/phase2/benchmark_results.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import secrets
import statistics
import subprocess
import sys
import time
import uuid
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.core.security import pkce_challenge  # noqa: E402

API = "http://localhost:18100/api/v1"


def pct(values: list[float], p: float) -> float:
    s = sorted(values)
    return round(s[min(len(s) - 1, int(round(p / 100 * (len(s) - 1))))], 2)


def summary(values: list[float]) -> dict[str, float]:
    return {"n": len(values), "p50_ms": pct(values, 50), "p95_ms": pct(values, 95), "p99_ms": pct(values, 99),
            "mean_ms": round(statistics.fmean(values), 2), "max_ms": round(max(values), 2)}


def db_stat(query: str) -> str:
    return subprocess.run(["docker", "exec", "bsc-postgres-1", "psql", "-U", "bsc", "-d", "bsc", "-At", "-c", query],
                          capture_output=True, text=True, check=True).stdout.strip()


def tx_count() -> int:
    return int(db_stat("select xact_commit + xact_rollback from pg_stat_database where datname = 'bsc'"))


async def timed(coro) -> tuple[float, httpx.Response]:  # type: ignore[no-untyped-def]
    t0 = time.perf_counter()
    r = await coro
    return (time.perf_counter() - t0) * 1000, r


async def connect(c: httpx.AsyncClient, ref: str) -> dict[str, object]:
    site, uid = f"https://bench-{secrets.token_hex(4)}.example.in", str(uuid.uuid4())
    verifier, state = secrets.token_urlsafe(48), secrets.token_urlsafe(24)
    timings: dict[str, float] = {}
    t, r = await timed(c.post(f"{API}/plugins/installations", json={
        "installation_uid": uid, "site_url": site, "plugin_version": "0.1.0", "wp_version": "7.1.5", "wc_version": "11.3.1",
        "php_version": "8.2.36", "capabilities": {"classic_checkout": True, "checkout_blocks": True, "hpos": True}}))
    timings["register"] = t
    t, r = await timed(c.post(f"{API}/connect/initiate", json={
        "installation_uid": uid, "site_url": site, "redirect_uri": f"{site}/wp-admin/admin.php?page=bigship-checkout",
        "code_challenge": pkce_challenge(verifier), "code_challenge_method": "S256", "state": state}))
    timings["initiate"] = t
    req = r.json()["connect_request_id"]
    t, r = await timed(c.post(f"{API}/connect/authorize", headers={"Authorization": f"Bearer mock-merchant:{ref}"},
                              json={"connect_request_id": req, "decision": "approve"}))
    timings["authorize"] = t
    code = dict(httpx.URL(r.json()["redirect_to"]).params)["code"]
    t, r = await timed(c.post(f"{API}/connect/token", json={
        "grant_type": "authorization_code", "code": code, "code_verifier": verifier, "installation_uid": uid,
        "redirect_uri": f"{site}/wp-admin/admin.php?page=bigship-checkout"}))
    timings["token_exchange"] = t
    tok = r.json()
    return {"site": site, "uid": uid, "tok": tok, "timings": timings}


async def main(iterations: int) -> None:
    results: dict[str, object] = {"environment": "local Docker Desktop (Windows 11), single uvicorn worker, PostgreSQL 16 + Redis 7 containers",
                                  "disclaimer": "Local measurements of the store-to-backend control path. Not production checkout benchmarks.",
                                  "iterations": iterations}
    async with httpx.AsyncClient(timeout=30, limits=httpx.Limits(max_connections=50)) as c:
        # Warm-up (imports, pools, caches).
        await connect(c, "BENCHWARM")
        flows = [await connect(c, f"BENCH{i:03d}") for i in range(15)]  # stays under 20 initiates/min per IP
        results["connect_flow"] = {k: summary([f["timings"][k] for f in flows]) for k in ("register", "initiate", "authorize", "token_exchange")}
        results["connect_flow"]["end_to_end"] = summary([sum(f["timings"].values()) for f in flows])  # type: ignore[index]

        f = flows[0]
        tok = f["tok"]
        h = {"Authorization": f"Bearer {tok['access_token']}", "X-BigShip-Site": f["site"]}
        sid = tok["store_id"]

        refresh_times, rt = [], tok["refresh_token"]
        for _ in range(25):  # under 30 refreshes/min per installation
            t, r = await timed(c.post(f"{API}/connect/refresh", json={"grant_type": "refresh_token", "refresh_token": rt,
                                                                    "installation_uid": f["uid"], "site_url": f["site"]}))
            refresh_times.append(t)
            rt = r.json()["refresh_token"]
            h["Authorization"] = f"Bearer {r.json()['access_token']}"
        results["token_refresh"] = summary(refresh_times)

        # Entitlements: first call computes (cold), later calls hit the version-keyed Redis cache, If-None-Match gives 304.
        t_cold, r = await timed(c.get(f"{API}/stores/{sid}/entitlements", headers=h))
        etag = r.headers["etag"]
        warm, not_modified = [], []
        tx0 = tx_count()
        for _ in range(iterations):
            warm.append((await timed(c.get(f"{API}/stores/{sid}/entitlements", headers=h)))[0])
        tx_per_warm = (tx_count() - tx0) / iterations
        for _ in range(iterations):
            not_modified.append((await timed(c.get(f"{API}/stores/{sid}/entitlements", headers={**h, "If-None-Match": etag})))[0])
        results["entitlements"] = {"cold_ms": round(t_cold, 2), "warm_200": summary(warm), "conditional_304": summary(not_modified),
                                   "db_transactions_per_request": round(tx_per_warm, 2)}

        cfg, cfg304 = [], []
        t0, r = await timed(c.get(f"{API}/stores/{sid}/config", headers=h))
        cetag = r.headers["etag"]
        for _ in range(iterations):
            cfg.append((await timed(c.get(f"{API}/stores/{sid}/config", headers=h)))[0])
            cfg304.append((await timed(c.get(f"{API}/stores/{sid}/config", headers={**h, "If-None-Match": cetag})))[0])
        results["configuration_sync"] = {"200": summary(cfg), "conditional_304": summary(cfg304)}

        # Heartbeats: latency (sequential) and throughput (concurrent, distinct stores to stay under per-installation limits).
        hb_body = {"plugin_version": "0.1.0", "capabilities": {"classic_checkout": True, "checkout_blocks": True, "hpos": True},
                   "operational_status": "ok"}
        seq = []
        for fl in flows:
            hh = {"Authorization": f"Bearer {fl['tok']['access_token']}", "X-BigShip-Site": fl["site"]}
            seq.append((await timed(c.post(f"{API}/plugins/heartbeat", json=hb_body, headers=hh)))[0])
        results["heartbeat_latency"] = summary(seq)

        async def burst(fl: dict[str, object], n: int) -> int:
            hh = {"Authorization": f"Bearer {fl['tok']['access_token']}", "X-BigShip-Site": fl["site"]}  # type: ignore[index]
            ok = 0
            for _ in range(n):
                r = await c.post(f"{API}/plugins/heartbeat", json=hb_body, headers=hh)
                ok += r.status_code == 200
            return ok

        t0 = time.perf_counter()
        oks = await asyncio.gather(*(burst(fl, 10) for fl in flows))
        dur = time.perf_counter() - t0
        results["heartbeat_throughput"] = {"concurrency": len(flows), "requests": 10 * len(flows), "succeeded": sum(oks), "seconds": round(dur, 2),
                                           "requests_per_second": round(sum(oks) / dur, 1)}

    db = {
        "stores_rows": db_stat("select count(*) from stores"),
        "heartbeat_rows": db_stat("select count(*) from plugin_heartbeats"),
        "index_scans_vs_seq_scans_stores": db_stat("select idx_scan || ' idx / ' || seq_scan || ' seq' from pg_stat_user_tables where relname='stores'"),
        "index_scans_vs_seq_scans_plugin_installations": db_stat(
            "select idx_scan || ' idx / ' || seq_scan || ' seq' from pg_stat_user_tables where relname='plugin_installations'"),
        "explain_store_lookup": db_stat(
            "explain (costs off) select * from stores where id = '00000000-0000-0000-0000-000000000000'").replace("\n", " | "),
    }
    results["database"] = db
    out = ROOT / "docs" / "phase2" / "benchmark_results.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(results, indent=2), encoding="utf-8")
    print(json.dumps(results, indent=2))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--iterations", type=int, default=200)
    asyncio.run(main(ap.parse_args().iterations))
