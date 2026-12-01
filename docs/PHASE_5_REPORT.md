# Phase 5 Report: CX Risk

Status: complete (development pre-release, plugin v0.4.0). Date: 2026-12-01. Design: `docs/CX_RISK.md`.

## Phase 4 check (done first)
Phase 4 code was committed except 4H (WooCommerce), 4J (v0.3.0 build) and the report. Verified at the start: 348/348 tests, ruff clean;
v0.3.0 ZIP present. Only the missing report was added (`docs/PHASE_4_REPORT.md`) and the pending work committed (`f577d4c`). Nothing else was reopened.

## Delivered
| Area | Result |
|---|---|
| Order history | `cx_orders` / `cx_order_events` (migration `0009`, forced RLS, store-belongs-to-merchant trigger). Merchant-scoped keyed customer hash, no PII. COD, prepaid, cancellations, delivery, RTO |
| Verified outcomes | Delivered/RTO only via merchant credential or ERP adapter; the plugin cannot send them (schema + 422). Final outcome never overwritten; out-of-order safe |
| ERP adapter | `app/integrations/bigship_erp`: `disabled` default, `mock` local/test only (rejected in staging/production). No BigShip service modified. Real contract: Q7 |
| Job queue | `jobs` table (`SKIP LOCKED`, dedupe, backoff) + `app/workers/jobs.py` + `scripts/run_jobs.py`. First consumer: ERP outcome check |
| Rule engine | v1.0.0 LOW / MEDIUM / HIGH / INSUFFICIENT_DATA with reason codes and points; new customer neutral; address quality optional and never risk by itself |
| Policy | Advisory default; COD restricted only when `risk_based_cod_controls` is enabled; `restrict_cod_on`; prepaid never restricted; prepaid incentive message; cross-merchant history pinned off |
| APIs | `POST /cx-risk/evaluate`, `/orders/events`, `/logistics/events`, `GET /policy`, `/analytics/overview`. Existing auth, entitlements (independent `CX_RISK`), metering (`risk_evaluation`, atomic quota), PostgreSQL, Redis |
| WooCommerce v0.4.0 | Classic + Blocks. COD hidden in the payment list and refused again at order placement (server-side). Fail-open. Order events with one retry. `dist/bigship-checkout-v0.4.0.zip` (git-ignored), registered locally, not production-ready |

## Verification
* Targeted during development: 9 engine unit tests, 8 API/DB integration tests (`tests/integration/test_phase5_cx_risk.py`).
* **Full regression, once, at completion: 365 passed, 0 failed; `ruff` clean.** (Three existing tests were updated because Phase 5 intentionally changes
  what they asserted: route inventory, CX Risk `implementation_ready`, and CX Risk no longer "implementation pending".)
* Real WordPress + WooCommerce + Chromium E2E (`scripts/wp_cx_risk_e2e.py`, `docs/phase5/wp_cx_risk_results.json`): **31/31 steps**: advisory keeps COD for a
  HIGH-risk customer; after explicit enablement COD is hidden (Classic and Blocks), forged Classic and Store API COD submissions are refused, prepaid and new customers
  unaffected; backend stopped -> COD order still placed; analytics and metering from persisted rows; other merchant sees nothing.
* Not re-run (unchanged code): Phase 2/3/4 WordPress suites. Only the Phase 5 E2E ran against v0.4.0.

## Limits and open items
* Weights are proposed, not calibrated; no outcome data exists yet. Do not enable COD controls in production before calibration.
* Evaluation needs a phone or e-mail; before the customer types one there is no decision.
* Prepaid incentive message is Classic only (Blocks renders payment methods client-side before the phone is known). COD enforcement works on both.
* ERP: only the adapter port and a mock exist (Q7). The job worker is a script, not yet a deployed service.
* Retention/purge of `cx_*` data (Q13) and legal review of customer-history use (Q6) are open. Analytics are merchant-level only (Phase 6 hardening).
* Local dev only: the API container was rebuilt and migrated locally for the E2E. Nothing was pushed, deployed, or changed in Kong.
