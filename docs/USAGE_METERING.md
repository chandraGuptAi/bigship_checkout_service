# Usage Metering (Phase 3F)

Counts product usage durably, idempotently and per merchant and store, and enforces quotas that the VaaS
subscription defines. **This service computes no prices, rates, overage or invoices.** VaaS owns billing, and the
quota model is still open question Q12. Code: `app/modules/entitlement/usage.py`. Tests:
`tests/integration/test_phase3_usage.py`.

## 1. Tables (migration `0005`, merchant-scoped, forced RLS)

| Table | Purpose |
|---|---|
| `usage_records` | One row per event: merchant, store, product, environment, metric, quantity, `period_key` (UTC `YYYY-MM`), `idempotency_key`. Unique `(merchant_id, idempotency_key)`. This is the durable ledger and the source for store-level totals |
| `usage_counters` | Merchant-level running total per (product, environment, metric, period). Used for atomic quota checks |

## 2. Algorithm (inside the business transaction)

1. `INSERT … ON CONFLICT (merchant_id, idempotency_key) DO NOTHING RETURNING id`. If no row comes back, the event is a duplicate,
   nothing changes, and the call succeeds.
2. Look up the quota: the highest `quota[metric]` among the merchant's **valid** subscriptions for the product and
   environment. No entry means unlimited (recorded, not limited).
3. One statement, `INSERT … ON CONFLICT DO UPDATE SET used = used + q WHERE used + q <= limit RETURNING used`. If it
   returns no row, the quota is exhausted and the call raises `403 quota_exceeded` (`fallback: true`). The whole request rolls back, the
   event row included, so a rejected attempt is never counted.

The row lock taken by the upsert serialises concurrent increments. Test: 20 parallel retrievals against a quota of
5 give exactly 5 successes.

## 3. Address Fill metrics

| Metric | Idempotency key | When |
|---|---|---|
| `otp_send` | `otp_send:<challenge_id>` | Recorded **before** the provider is called, so an exhausted quota sends no SMS |
| `customer_login` | `customer_login:<challenge_id>` | Successful OTP verification |
| `address_retrieval` | keyed hash of (store, checkout session, address) | Address revealed by `select`. Re-picking in the same checkout counts once |
| `address_confirmation` | keyed hash of (store, checkout session) | `/address-fill/confirm`. Once per checkout |

Which metrics are billable, and whether exhaustion is a hard stop or soft overage, is Q12. The mechanism supports
any metric present in `subscriptions.quota`. Hard stop is the only behaviour implemented.

## 3b. Address Intelligence metrics (Phase 4G)

| Metric | Counted when | Idempotency key |
|---|---|---|
| `checkout_assessment` | a checkout-time call (`verify`, `normalize`, `suggest` or `score` with `checkout_session`) | once **per checkout session** however many edits or endpoints |
| `order_assessment` | `POST /address-intelligence/orders/assess` | once **per store and order** (re-sending the order is free) |
| `api_assessment` | the same four calls without `checkout_session` | per `Idempotency-Key` (replays are free); one unit per call when no key is sent |

Review actions, reads, suggestion outcomes and analytics are not metered. Quotas come only from the VaaS subscription
(`quota.checkout_assessment` ...). The key is an HMAC (`usage-ai` purpose), so checkout sessions and order references are never stored in clear.

## 4. Reading usage

| Method | Path | Auth | Returns |
|---|---|---|---|
| GET | `/usage?period=YYYY-MM` | merchant | Per product → environment → metric: `merchant_used`, `quota`, `remaining`, `stores {store_id: n}` |
| GET | `/stores/{store_id}/usage?period=YYYY-MM` | merchant or that store | The same, restricted to one store's records (the merchant total and quota are still shown) |

Another merchant's store and another store's usage both return `404`. The default period is the current UTC month. Responses
carry `billing_note` stating that no prices are computed. `count_counter_drift()` compares the counters with the durable
records (0 in tests).

## 5. Subscription enforcement

Metering runs only behind `require_product("ADDRESS_FILL")`. When the subscription expires, is cancelled or suspended, every
Address Fill call returns `403 entitlement_required` (`fallback: true`) before any usage is recorded. The connector then
keeps the normal checkout. Usage history stays readable.

## 6. Limits of this phase

- The period is the calendar month (UTC), not the subscription's billing period (Q12).
- Counters are not partitioned yet (Phase 6). Records grow with traffic.
- No usage export to VaaS yet. VaaS has no contract for it (Q1/Q12).
