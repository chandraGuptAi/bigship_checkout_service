# CX Risk (Phase 5)

Explainable, rule-based order risk with merchant-configured COD and prepaid policies. **Advisory by default.**
No ML, no scoring service. Code: `app/modules/order_events/` (events, orders, job queue), `app/modules/cx_risk/` (engine, service, API),
`app/integrations/bigship_erp/` (adapter), `connectors/.../includes/cx-risk/` (WooCommerce).

## Data (migration `0009`, forced RLS, merchant-scoped)
| Table | Purpose |
|---|---|
| `cx_orders` | One row per order: keyed customer hash, COD/PREPAID, amount, status `PLACED/CANCELLED/DELIVERED/RTO`, outcome time and source |
| `cx_order_events` | Every accepted event once (`UNIQUE(store_id, event_id)`); `applied=false` while the order is unknown |
| `cx_assessments` | One evaluation per (store, reference): level, score, reason codes, decision, rule version |
| `jobs` | Minimal PostgreSQL queue (`FOR UPDATE SKIP LOCKED`, dedupe key, backoff). First consumer: ERP outcome checks |

No phone or e-mail is stored. `customer_key` = HMAC(pepper, merchant_id + phone/e-mail), so the same person at two merchants has two
unrelated keys. History is read by `merchant_id` only. `network_order_history` is pinned `false` in configuration (422 if set).

## Events
`POST /cx-risk/orders/events` (store credential): `order_placed`, `order_cancelled`. Idempotent per `event_id`.
`POST /cx-risk/logistics/events` (merchant credential): `delivered`, `rto`. **Delivery and RTO are never accepted from the plugin**
(the request schema only allows placed/cancelled). A final outcome is never overwritten; a cancellation applies only to an open order;
an outcome that arrives before its order is kept and applied when the order arrives.

### BigShip ERP adapter
`app/integrations/bigship_erp`: `fetch_outcome(merchant_id, store_id, order_ref) -> LogisticsOutcome | None`. Default `disabled`.
`BSC_ERP_ADAPTER=mock` is local/test only (rejected in staging/production). On `order_placed`, when an adapter is enabled, a job is queued;
`python -m scripts.run_jobs [--once]` polls the adapter (backoff 1 h doubling to 24 h, 12 attempts) and ingests the outcome as source `erp`.
The real ERP contract is open (Q7); no existing BigShip service is touched.

## Rules (version 1.0.0, `engine.py`, weights proposed and not calibrated)
History = this customer's other orders at this merchant. `resolved = delivered + rto`.
* `resolved + cancelled < 2` -> **INSUFFICIENT_DATA** (new customer = neutral: no score, never restricted, never penalised).
* Points: RTO rate >= 50 % (>= 2 resolved) +60; >= 25 % +35; >= 3 RTO +15; cancellation rate >= 50 % +25, >= 30 % +15 (>= 2 orders);
  >= 2 COD RTOs on a COD order +20; address quality NEEDS_ATTENTION +10 / INCOMPLETE +15 **only when other risk exists**;
  >= 3 delivered and no RTO -20. Score clamped 0-100.
* LOW < 30, MEDIUM 30-59, HIGH >= 60. Every response lists the contributing reason codes with their points.

Address quality is optional: read from the Address Intelligence assessment of the order if one exists, else an optional caller hint.
It never creates risk by itself and nothing depends on Address Intelligence being purchased.

## Policy (`PATCH /stores/{id}/config`, module `CX_RISK`; `GET /cx-risk/policy` shows the effective policy)
| Setting | Default | Meaning |
|---|---|---|
| `risk_based_cod_controls` | `false` | **Advisory until `true`.** Only then may COD be restricted |
| `restrict_cod_on` | `["HIGH"]` | Levels for which COD is refused when controls are on (`MEDIUM`, `HIGH`) |
| `prepaid_incentive_on_medium_risk` / `_on_high_risk` | `false` | Show a message on online payment methods (no price change) |
| `prepaid_incentive_text` | "Pay online and get priority dispatch." | <= 120 characters |
| `use_address_quality` | `true` | Use the optional address signal |
| `network_order_history` | `false` (pinned) | Cross-merchant sharing is disabled |

Prepaid is never restricted. INSUFFICIENT_DATA and LOW are never restricted.

## Evaluation API
`POST /cx-risk/evaluate` -> `{assessment_id, risk_level, score, reasons[], rule_version, decision{mode, cod_allowed, cod_restricted_reason, prepaid_allowed, prepaid_incentive}}`.
Needs an operational `CX_RISK` entitlement; metered once per `eval_ref` (`risk_evaluation`, existing atomic quota). Order events need a licensed entitlement
so history stays complete after a lapse. `GET /cx-risk/analytics/overview` (merchant): evaluations by level, COD restrictions, orders/cancellations/
delivered/RTO overall, by payment method and by the risk level shown at checkout. Rates are `null` without a denominator; open orders are not in the RTO rate.

## WooCommerce (plugin 0.4.0, Classic and Blocks)
* Payment list: `woocommerce_available_payment_gateways` hides COD when BigShip says `cod_allowed=false` (Classic refresh and Store API alike).
  Classic copies the posted phone/e-mail to the customer for that request (`woocommerce_checkout_update_order_review`).
* **Enforced server-side again at order placement**: Classic `woocommerce_after_checkout_validation`; Blocks
  `woocommerce_store_api_checkout_update_order_from_request` (RouteException). A forged COD post is refused; the browser is never trusted.
* Prepaid incentive message: Classic only (appended to online gateway descriptions). Blocks renders methods client-side before the phone is known, so no message is injected.
* Order events: `woocommerce_checkout_order_processed`, `woocommerce_store_api_checkout_order_processed`, `woocommerce_order_status_cancelled`;
  event id `wc-<order>-placed|cancelled`; one retry after 5 minutes (order id only, no PII in cron).
* **Fail-open**: backend error, timeout, quota stop, revoked credential or disabled module leaves checkout untouched (60 s backoff after 5xx/timeouts).
  Decisions are cached 60 s per customer and per configuration revision.

## Known limits
* The checkout evaluation needs a phone or e-mail; before the customer types one, there is no decision (COD stays available).
* Weights are unvalidated; calibrate on real RTO data before enabling controls in production.
* Real ERP contract (Q7), legal review of customer-history use (Q6) and retention periods for `cx_*` (Q13) are open.
* No retention purge for `cx_*` yet (Phase 6).
