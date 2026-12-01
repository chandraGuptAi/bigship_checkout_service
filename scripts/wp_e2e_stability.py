"""Repeat the Address Fill browser E2E to measure its stability (Phase 4 flake investigation).

    python scripts/wp_e2e_stability.py --pairs 4 --alone 4   ->  docs/phase4/flake/stability_results.json

* ``pair``  = Phase 2 suite immediately followed by the Address Fill E2E (the condition of the reported 35/36 failure).
* ``alone`` = Address Fill E2E on its own.
For every run it records the exit code, steps passed, wall time, the first failing step, and the service-side access-log summary
(5xx count, slowest requests) for the run. The numbers are reported as measured; nothing is retried or hidden.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "docs" / "phase4" / "flake"


def run(cmd: list[str]) -> tuple[int, str, float]:
    t0 = time.time()
    p = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace")  # noqa: S603
    return p.returncode, p.stdout + p.stderr, time.time() - t0


def api_summary(seconds: float) -> dict[str, object]:
    r = subprocess.run(["docker", "logs", "bsc-api-1", "--since", f"{int(seconds) + 10}s"], capture_output=True, text=True)  # noqa: S603, S607
    rows = []
    for line in (r.stdout + r.stderr).splitlines():
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if d.get("logger") == "app.access":
            c = d.get("ctx", {})
            rows.append((c.get("route"), c.get("status") or 0, c.get("duration_ms") or 0))
    slow = sorted(rows, key=lambda x: -x[2])[:3]
    return {"requests": len(rows), "status_5xx": sum(1 for x in rows if x[1] >= 500), "max_ms": max((x[2] for x in rows), default=0),
            "slowest": [{"route": a, "status": b, "ms": c} for a, b, c in slow]}


def reset_local_ip_limits() -> int:
    """LOCAL ONLY. The service enforces 10 OTP sends per shopper IP per hour and every browser run uses the same IP (the Docker
    gateway), so the 4th run in an hour would fail on a *correct* rate limit, not on the flake being measured. Only those
    counters are cleared; every other limit stays enforced. The count is reported with each run."""
    pw = next(line.split("=", 1)[1].strip() for line in (ROOT / ".env").read_text(encoding="utf-8").splitlines()
              if line.startswith("BSC_LOCAL_REDIS_PASSWORD="))
    base = ["docker", "exec", "bsc-redis-1", "redis-cli", "-a", pw, "--no-auth-warning"]
    keys = subprocess.run([*base, "--scan", "--pattern", "bsc:rl:otp_send_ip_h:*"], capture_output=True, text=True, check=True).stdout.split()  # noqa: S603
    for k in keys:
        subprocess.run([*base, "DEL", k], capture_output=True, check=True)  # noqa: S603
    return len(keys)


def af_run(kind: str, index: int) -> dict[str, object]:
    cleared = reset_local_ip_limits()
    code, out, secs = run([sys.executable, "scripts/wp_address_fill_e2e.py"])
    m = re.search(r"(ALL PASSED|FAILED): (\d+)/(\d+) steps", out)
    fail = re.findall(r"^FAIL (.+?)(?:  \{.*)?$", out, re.M)
    return {"kind": kind, "index": index, "exit_code": code, "passed_steps": int(m.group(2)) if m else None, "total_steps": int(m.group(3)) if m else None,
            "first_failing_step": fail[0] if fail else None, "seconds": round(secs), "ip_otp_counters_cleared_before_run": cleared,
            "api": api_summary(secs)}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pairs", type=int, default=4)
    ap.add_argument("--alone", type=int, default=4)
    a = ap.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    results: list[dict[str, object]] = []
    plan = [("pair", i) for i in range(1, a.pairs + 1)] + [("alone", i) for i in range(1, a.alone + 1)]
    for kind, i in plan:
        if kind == "pair":
            code, out, secs = run([sys.executable, "scripts/wp_integration_test.py"])
            m = re.search(r"(ALL PASSED|FAILED): (\d+)/(\d+) steps", out)
            results.append({"kind": "phase2-before-pair", "index": i, "exit_code": code, "passed_steps": int(m.group(2)) if m else None,
                            "total_steps": int(m.group(3)) if m else None, "seconds": round(secs)})
        results.append(af_run(kind, i))
        (OUT / "stability_results.json").write_text(json.dumps({"measured_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                                                                "runs": results}, indent=2), encoding="utf-8")
        print(json.dumps(results[-1]))
    af = [r for r in results if r["kind"] in ("pair", "alone")]
    ok = sum(1 for r in af if r["exit_code"] == 0)
    print(f"\nAddress Fill E2E: {ok}/{len(af)} runs passed all steps")
    return 0 if ok == len(af) else 1


if __name__ == "__main__":
    sys.exit(main())
