# Address Intelligence (Phase 4)

Status: implemented and verified **locally** (2026-12-01). Not production-ready: the official postal dataset (Q8) and any
external address provider (Q9) are missing by design. See `PHASE_4_REPORT.md` for measured results.

## 1. What it is

An advisory address-quality service for WooCommerce. For an Indian address it returns a 0-100 quality score, a category,
explainable reasons, missing information, suggested corrections and a recommended action. It never claims that a parcel
will be delivered (`deliverability_guaranteed` is always `false`).

| It does | It never does |
|---|---|
| Show the shopper what may be missing; suggest corrections the shopper can accept or ignore | Block checkout, hold an order or hide a payment method |
| Assess an order's address after placement and open a merchant review when it is not `HIGH_QUALITY` | Change an order, a saved address or customer data on its own |
| Record merchant review actions with history and audit | Send an SMS, e-mail or WhatsApp message (`request_improvement` is recorded as `not_sent`) |
| Work with no external service at all | Send an address to Gemini, Ola, Photon or any other external provider |

It is a separate product from Address Fill. Neither requires the other's entitlement.

## 2. Module map (`app/modules/address_intelligence/`)

| File | Responsibility |
|---|---|
| `engine.py`, `rules.py` | Deterministic validation and scoring. Pure functions, no I/O (`ADDRESS_SCORING_RULES.md`) |
| `directory.py`, `importer.py`, `reference_models.py` | Versioned PIN directory (`PIN_DATASET_MANAGEMENT.md`) |
| `providers.py` | Provider registry. Every provider is disabled (section 6) |
| `service.py`, `models.py` | Assessments: persistence, idempotency, encrypted snapshot, retention |
| `reviews.py` | Review workflow (`ADDRESS_REVIEW_WORKFLOW.md`) |
| `router.py`, `schemas.py` | The 13 `/api/v1/address-intelligence/*` endpoints (`API_CONTRACTS.md` section 6) |

Shared pure types and normalisation live in `app/shared/address/` and are also used by Address Fill's basic assistance.

## 3. Assessment pipeline

```
address -> normalise/parse -> PIN directory lookup (local) -> deterministic engine -> [optional provider evidence: off]
        -> persist (assessment + PII-free reasons; encrypted snapshot only for order/review sources) -> response
```

* **Sources**: `checkout` (shopper typing, metered once per checkout session), `order` (new order, once per order), `api`, `review`
  (reassessment or customer-confirmed correction).
* **Persisted per assessment**: merchant and store, source, order/checkout reference (HMAC), score, status, evidence confidence,
  consistency, completeness, address type, recommended action, **scoring rule version**, **PIN dataset version and kind**,
  provider status and provenance, per-dimension points, PII-free reasons, suggestion metadata (field, reason, source,
  confidence, **no values**), timestamps.
* **Snapshot** (original address + suggestions): envelope-encrypted per row with a row-bound context, kept **only** for `order` and
  `review` sources (a later reassessment needs it), for `BSC_ADDRESS_ASSESSMENT_SNAPSHOT_DAYS` (default 90, 7-365). Then it is
  purged by `python -m scripts.customer_data_maintenance purge`; scores, reasons and history stay. Retention periods are
  provisional until legal answers Q13.
* **Idempotency**: the same key and address replays the stored assessment; the same key with another address is
  `409 idempotency_key_reused`; concurrent duplicates create one row (unique index + savepoint).
* **Determinism**: the same address, reference version and rule version always give the same result.

## 4. Entitlement, configuration, metering

* `require_product("ADDRESS_INTELLIGENCE")`: **operational** (licence valid, assigned, store connected, module enabled by the
  merchant, implementation ready, connector version ok) for new assessments; **licensed** for reads and review actions, so a
  merchant keeps access to history after a lapse while no new assessments are produced.
* Merchant settings (`ADDRESS_INTELLIGENCE`): `checkout_assistance`, `order_review`, `flag_low_quality_addresses`; `hold_incomplete_addresses`
  is reserved; `block_checkout_on_low_quality` is pinned to `false` (a `PATCH` enabling it is rejected with 422).
* Metering reuses the Phase 3 meter (idempotent records, atomic quota from the VaaS subscription): `checkout_assessment`,
  `order_assessment`, `api_assessment`. There is no price or billing logic here (Q12).

## 5. Data and security

* Tables (migration `0007`): `address_assessments`, `address_assessment_reasons`, `address_reviews`, `address_review_actions`
  (forced RLS via `bsc_tenant_visible`), `address_scoring_rules` (read-only reference data, seeded with `1.0.0`).
* Store-belongs-to-merchant trigger (holds even inside the maintenance bypass); append-only review history trigger.
* Cross-tenant and cross-store reads return `404`. Errors never echo customer input. Logs and audit metadata carry no address text.
* Encrypted columns take part in KEK rotation (`rewrap`), including the review notes.
* Cross-merchant data sharing: none.

## 6. Providers and the Q9 blocker

`providers.py` provides the registry only. A provider is called only when **all** gates pass:

1. `BSC_ADDRESS_INTELLIGENCE_EXTERNAL_EVIDENCE=true` (default `false`; **rejected at startup outside local/test**);
2. a provider that sends address text or uses external AI also needs `BSC_ADDRESS_PROVIDER_EXTERNAL_AI_APPROVED=true` (DPA);
3. outside local/test the provider must declare `approved_for_production`;
4. it declares the `verify` capability; 5. its circuit breaker is closed.

`Address_Subscription_api` is registered with `approved_for_production=False` and is never enabled. That service is reused read-only
and is not modified. Provider evidence is recorded with provenance and **does not change the score** in rule set 1.0.0.

What must exist before any external provider is enabled (all unresolved, owner: BigShip platform/legal):

| Requirement | State |
|---|---|
| A PIN-lookup / verify contract for BigShip's use (today's endpoint forwards text to Gemini/Ola/Photon and has no PIN lookup) | missing |
| Service authentication for BigShip (today it needs a *seller's* BigShip token) | missing |
| Data-processing approval (DPA) naming each sub-processor and region | missing |
| Minimum necessary PII: send only the fields needed (never name, phone or e-mail); the connector already omits them | designed, not approved |
| Retention: provider must not retain addresses; document the period | missing |
| Cost controls: per-merchant caps and a global budget; failures must not be billed | missing |
| Failure fallback: timeout, circuit breaker, "no evidence" result, deterministic validation continues | implemented and tested |

## 7. Connector (WooCommerce v0.3.0)

* Checkout (Classic and Blocks): debounced (900 ms) request through the store's own REST route; stale responses are aborted and
  ignored; the panel states the status and what is missing; suggestions apply **only on the shopper's click**; "keep as entered" is
  always possible; the shopper can always place the order. What the shopper did with the suggestions is reported once.
* Order: assessed after placement (`woocommerce_checkout_order_processed` and the Store API hook). The result is stored with
  `WC_Order::update_meta_data` (HPOS-compatible). Every error is swallowed (fail-open).
* Merchant panel on the order screen (HPOS and legacy storage): score, category, reasons, missing information, recommended action,
  assessment freshness (rule and dataset versions, stale marker), review state and history, and review actions behind
  `edit_shop_orders` plus a per-action nonce.
* No BigShip credential reaches the browser; the page receives only a per-checkout CSRF token. Checkout REST calls need that token
  (bound to an HttpOnly per-checkout cookie) and a same-origin `Origin`.
* CX Risk remains **implementation pending**.

## 8. Known limits

* Rule weights are proposals, **not calibrated** against delivery outcomes (no verified logistics events exist yet).
* Without the official dataset, locality and city evidence comes only from the synthetic test fixture locally; in staging and
  production the fixture is ignored and the reference is reported unavailable.
* No customer messaging, no cross-store learning, no RTO statistics (nothing is measured that way).
