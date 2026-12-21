# API Contracts (v1)

Status: **reviewed proposal**. The routes implemented in Phase 1 are the health and metrics routes only. The brief's proposed list was refined, and each change is
marked **Δ** with its reason.

## 1. Conventions

- Base path: `{BSC_API_PREFIX}` (default `/api/v1`). When the service runs behind a gateway, `BSC_ROOT_PATH` sets the externally visible prefix.
- JSON only, UTF-8. Request bodies are capped by `BSC_MAX_REQUEST_BYTES` (default 256 KiB); a larger body gets `413`.
- `X-Request-ID` is accepted (8–128 chars of `[A-Za-z0-9._-]`) or generated, and is always echoed. `traceparent` is propagated.
- `Idempotency-Key` is **required** on non-idempotent POSTs marked 🔁. A replay with the same key and the same body returns the stored response.
  The same key with a different body returns `409 idempotency_key_reused`.
- Successful responses return the resource itself (no envelope). Lists return `{"items": [...], "next_cursor": "…"|null}`.
- Times are RFC 3339 UTC. IDs are UUID strings.
- Errors always use this envelope:

```json
{
  "error": {
    "code": "entitlement_required",
    "message": "This feature is not enabled for this store.",
    "request_id": "01JD7F…",
    "details": [{"field": "product", "issue": "not_entitled"}],
    "fallback": true
  }
}
```

`fallback: true` tells the connector to continue the normal WooCommerce checkout. Validation errors list field paths and
issue types, and they **never echo submitted values**.

### Stable error codes

| HTTP | code | Meaning |
|---|---|---|
| 400 | `bad_request` | Malformed request |
| 401 | `unauthenticated` / `token_expired` / `invalid_token` | No credential, or the credential is unusable |
| 403 | `forbidden` / `entitlement_required` / `environment_mismatch` / `consent_required` | The principal is not allowed |
| 404 | `not_found` | The resource does not exist *for this principal*. This is also returned for other tenants' resources |
| 409 | `conflict` / `idempotency_key_reused` / `invalid_state_transition` | |
| 410 | `authorization_code_used` | Replay of a single-use code; the related tokens are revoked |
| 413 | `payload_too_large` | |
| 422 | `validation_failed` | |
| 426 | `plugin_upgrade_required` | Connector below the minimum supported version |
| 429 | `rate_limited` | Includes the `Retry-After` header |
| 500 | `internal_error` | Never includes provider or stack details |
| 503 | `service_unavailable` / `dependency_unavailable` | Includes `fallback: true` |

### Authentication schemes

| Scheme | Header | Notes |
|---|---|---|
| `merchant` | `Authorization: Bearer <BigShip/VaaS token>` | Verified through the identity adapter. The result is cached (HMAC of the token) for at most 300 s |
| `store` | `Authorization: Bearer <store access JWT>` | `aud=bsc-connector`, claims `store_id`, `merchant_id`, `installation_id`, `env`, `scope` |
| `store+customer` | the above plus `X-BigShip-Customer-Session: <opaque>` | The session must be bound to the same store |
| `service` | `X-BSC-Signature: t=<unix>,v1=<hex hmac>` | HMAC-SHA256 over `"{t}.{raw_body}"`, ±300 s window, plus an event-id replay cache |
| `operator` | Internal JWT carrying a role | BigShip staff RBAC |
| `public` | none | Rate-limited by IP |

## 2. Endpoints

### Platform health (implemented, Phase 1)

| Method | Path | Auth | Notes |
|---|---|---|---|
| GET | `/health/live` | public | `{"status":"ok"}`. The process is up |
| GET | `/health/ready` | public | `200 {"status":"ready","checks":{"database":"ok","redis":"ok"}}`, or `503` naming the failing check |
| GET | `/metrics` | internal | Prometheus text. Disabled unless `BSC_METRICS_ENABLED`. Must not be routed publicly |

### Plugin management

| Method | Path | Auth | Δ / notes |
|---|---|---|---|
| GET | `/plugins/releases` | merchant | Published releases with compatibility metadata |
| GET | `/plugins/releases/latest` | merchant \| store | `?channel=stable` |
| POST 🔁 | `/plugins/download-token` | merchant | Needs at least one active subscription. Returns `{download_url, expires_at, sha256, signature, version}`. The URL is single-use and expires after 5 min |
| GET | `/plugins/download/{token}` | token in path | **Δ added**: the endpoint that actually streams the ZIP and records the download. It does not imply installation |
| POST | `/plugins/installations` | public (rate-limited) | Registers `installation_uid`, the site URL and versions. Status is `REGISTERED`. The call is idempotent per `installation_uid` and grants nothing |
| POST | `/plugins/heartbeat` | store | Versions, checkout mode, HPOS, self-test results. The response carries `config_version`, `entitlements_version` and `update_available` |
| POST | `/plugins/activation` | store | Reports that the test checklist passed: TESTING → ACTIVE |
| POST | `/plugins/deactivation` | store | WordPress deactivate hook: → INACTIVE. Credentials are **not** revoked, because a reactivation resumes the connection |
| GET | `/plugins/update-check` | store | `?current_version=` returns `{update_available, version, package_url (short-lived), sha256, signature, min_supported}` |

### Store connection (OAuth-style, see WOOCOMMERCE_INTEGRATION §3)

| Method | Path | Auth | Δ / notes |
|---|---|---|---|
| POST | `/connect/initiate` | public (installation_uid + PKCE) | `{installation_uid, site_url, redirect_uri, code_challenge, code_challenge_method:"S256", state_hash}` returns `{connect_request_id, authorize_url, expires_at}`. `redirect_uri` must have the same origin as `site_url` and the fixed path `/wp-admin/admin.php?page=bigship-checkout` |
| GET | `/connect/requests/{connect_request_id}` | merchant | **Δ replaces GET /connect/authorize**. VaaS renders consent from this data (domain, environment, requested scopes, purchased products) |
| POST | `/connect/authorize` | merchant | **Δ method changed to POST**. Body `{connect_request_id, decision:"approve"\|"deny", store_name}` returns `{redirect_to}` with `code` and `state`. A state-changing approval must not be a GET |
| POST | `/connect/token` | public (code + verifier) | `grant_type=authorization_code`. Returns `{access_token, expires_in, refresh_token, store_id, environment, scope, webhook_secret}`. The code is single-use with a 60 s TTL. Replay returns `410` and revokes the tokens issued from that code |
| POST | `/connect/refresh` | refresh token | Rotation. Presenting a rotated token revokes the whole family and suspends the installation |
| POST | `/connect/revoke` | store \| merchant | Revokes the store credentials. Installation → DISCONNECTED |

### Merchant and store

| Method | Path | Auth | Notes |
|---|---|---|---|
| GET | `/merchants/me` | merchant | Local reference plus a KYC snapshot (read-only) |
| GET | `/stores` | merchant | Cursor-paginated |
| GET | `/stores/{store_id}` | merchant | `404` for another merchant's store |
| GET | `/stores/{store_id}/config` | merchant \| store | Returns an `ETag` based on `config_version`. The connector uses `If-None-Match` |
| PATCH | `/stores/{store_id}/config` | merchant | JSON Merge Patch, validated per module. Needs `If-Match` |
| GET | `/stores/{store_id}/entitlements` | merchant \| store | `ETag`. Shape: `{products:{ADDRESS_FILL:{active, features, valid_until, quota}}}` |
| GET | `/stores/{store_id}/activation-checklist` | merchant \| store | **Δ added** for R-M4 |
| POST | `/stores/{store_id}/disconnect` | merchant | Revokes credentials and trusted sessions for the store |

### Address Fill (store+customer unless noted; all require the `ADDRESS_FILL` entitlement)

| Method | Path | Auth | Notes |
|---|---|---|---|
| POST | `/customers/otp/send` | store | `{phone}` returns `{challenge_id, resend_after_s, expires_in_s}`. The response is the same whether or not the phone is known (no enumeration) |
| POST | `/customers/otp/verify` | store | `{challenge_id, code}` returns `{session_token, expires_at, recognised: bool}` |
| POST | `/customers/session/refresh` | store+customer | Sliding renewal, capped at the absolute maximum |
| POST | `/customers/session/revoke` | store+customer | |
| GET | `/address-fill/addresses` | store+customer | Returns only *eligible* addresses (DATABASE_DESIGN §3). Lines are masked unless `?reveal=true` is sent after the customer selects |
| POST 🔁 | `/address-fill/addresses` | store+customer | Saves **only** with `consent.address_save=true` in the body |
| PATCH | `/address-fill/addresses/{address_id}` | store+customer | Owner only |
| DELETE | `/address-fill/addresses/{address_id}` | store+customer | Soft delete; revokes grants |
| POST | `/address-fill/assist` | store | **Δ added**: basic suggestions and format/PIN checks (the not-entitlement-gated part of C4) |
| POST | `/address-fill/confirm` | store(+customer) | Records the customer-confirmed address for this checkout. The customer's version always wins |
| POST | `/consents` | store+customer | `{purpose, notice_version, address_ids?}` |
| DELETE | `/consents/{consent_id}` | store+customer | Revocation removes the dependent grants |

### Address Intelligence (`ADDRESS_INTELLIGENCE` entitlement)

| Method | Path | Auth | Notes |
|---|---|---|---|
| POST | `/address-intelligence/verify` | store | Status and reasons, no score |
| POST | `/address-intelligence/score` | store | The example response in the brief, plus `assessment_id` and `ruleset_version` |
| POST | `/address-intelligence/normalize` | store | Parsed and normalised components. A provider is used only when needed |
| POST | `/address-intelligence/suggest` | store | Candidate corrections, each with evidence and source; `[]` when there is no evidence |
| GET | `/address-intelligence/reviews` | merchant | Filters: status, store, date |
| POST | `/address-intelligence/reviews/{review_id}/action` | merchant | `{action:"confirm"\|"request_improvement"\|"close", note?}` |

### CX Risk (`CX_RISK` entitlement)

| Method | Path | Auth | Notes |
|---|---|---|---|
| POST | `/cx-risk/evaluate` | store | Internal-facing result: category, indicators, evidence sufficiency, `engine_version`. **Merchant-visible only**; the connector must not render it to shoppers |
| POST | `/cx-risk/checkout-decision` | store | `{cart_hash, order_total, currency, payment_methods_available, customer_ref}` returns `{allowed_methods, actions, decision_token, expires_at, fallback:false}`. Shopper-safe; no reasons |
| POST | `/cx-risk/decisions/verify` | store | **Δ added**: server-side revalidation at order submission. `{decision_token, cart_hash, chosen_method}` |
| GET | `/cx-risk/policies` | merchant | Current policy and history |
| PUT | `/cx-risk/policies` | merchant | Creates a new version (`If-Match`) |
| POST | `/cx-risk/override` | merchant (role `risk_admin`) | Audited; reason required |

### Events and webhooks

| Method | Path | Auth | Notes |
|---|---|---|---|
| POST 🔁 | `/events/orders` | store | Batch of ≤ 100 events. Returns per-event `accepted|duplicate|rejected`. `202` |
| POST | `/webhooks/woocommerce` | `X-WC-Webhook-Signature` (per-store secret) | Native WC webhooks (optional channel) |
| POST | `/webhooks/vaas` | service | Subscription events |
| POST | `/webhooks/bigship-erp` | service | Shipment outcome events |

### Analytics

| Method | Path | Auth | Notes |
|---|---|---|---|
| GET | `/analytics/overview` | merchant | Computed values only; `null` with `"reason":"no_data"` when empty |
| GET | `/analytics/usage` | merchant | Per product, metric and period |

## 3. Versioning and compatibility

- Additive changes (new optional fields, new endpoints) need no new version. Clients must ignore unknown fields.
- Breaking changes need `/api/v2`. v1 is maintained for at least 6 months after the newest connector stops calling it.
- The OpenAPI document is exported by `scripts/export_openapi.py` to `docs/openapi.json`, and a contract test guards
  the error schema and route inventory.

## 4. Implemented in Phase 2 (2026-11-26)

The authoritative machine-readable contract is `docs/openapi.json` (exported from the running code). Route inventory
is guarded by `tests/contract/test_openapi.py`.

### Authentication boundaries

| Group | Endpoints | Credential | Notes |
|---|---|---|---|
| Merchant-facing | `GET /merchants/me`, `GET /stores`, `GET /stores/{id}`, `POST /stores/{id}/disconnect`, `GET /stores/{id}/activation-checklist`, `PATCH /stores/{id}/config`, `GET /plugins/releases`, `POST /plugins/download-token`, `GET /plugins/installations`, `GET`/`POST /connect/authorize` | VaaS/BigShip merchant bearer token (**mock** locally: `mock-merchant:<REF>[:roles]`) | Tenant = authenticated merchant; foreign IDs return 404 |
| Connector-facing (WordPress server only) | `POST /plugins/heartbeat`, `POST /plugins/activation`, `POST /plugins/deactivation`, `GET /plugins/update-check`, `POST /connect/revoke` | Store access JWT + `X-BigShip-Site` | The site header must match the token's site (clone protection) |
| Merchant **or** own store | `GET /stores/{id}/config`, `GET /stores/{id}/entitlements`, `GET /plugins/releases/latest` | either | Store tokens may only address their own store |
| Pre-auth, rate-limited | `POST /plugins/installations`, `POST /connect/initiate` | none (records claims only) | 20/min per IP |
| Grant-authenticated | `POST /connect/token`, `POST /connect/refresh` | code + PKCE verifier / refresh token | 10/min and 30/min per installation |
| Token-in-path | `GET /plugins/download/{token}` | single-use 5-minute token | 410 once used or expired |
| Internal (service) | `POST /webhooks/vaas` | `X-BSC-Signature` HMAC + timestamp | Duplicate event id → `{"status":"duplicate"}` |
| Development only | `/dev/mock-vaas/*` | none (mock) | Not in OpenAPI; never mounted outside local/test |

### Refinements made during implementation
- `GET /connect/authorize?connect_request_id=` returns the consent data. `POST /connect/authorize` records the decision (the brief's GET kept as the read side).
- `POST /connect/initiate` takes `state` (opaque to us, echoed on redirect) and `environment`. Redirect URI must be `<site_url>/wp-admin/admin.php?page=bigship-checkout`.
- `POST /connect/refresh` requires `installation_uid` and `site_url` (clone detection).
- Entitlements response per product: `available, purchased, subscription_status, licence_valid, valid_until, assigned, configured, enabled, implementation_ready, licensed, operational, reason, features, quota`.
- Configuration `PATCH` requires `If-Match` (412 when stale, 428 when missing); merchant-only (connector gets 403 `merchant_required`).
- `POST /plugins/activation` body is `{"checks": {...8 client checks...}}`. The server adds `store_authorized, valid_entitlement, configuration_fetched, connector_supported`. ACTIVE only if all pass, otherwise TESTING with `failed_checks`.
- Heartbeat response: `installation_status, health, config_revision, config_stale, entitlements_etag, next_heartbeat_s, update{…}`.
- New error codes: `site_mismatch`, `token_revoked`, `refresh_token_reused`, `authorization_code_used`, `authorization_code_expired`, `invalid_redirect_uri`, `installation_site_mismatch`, `store_owned_by_another_merchant`, `role_required`, `merchant_required`, `download_token_expired_or_used`, `precondition_failed`, `precondition_required`.

### VaaS webhook envelope (proposed contract, Q1; implemented by the mock)
```json
{"event_id":"evt_…","event_type":"subscription.updated","occurred_at":"2026-11-26T05:00:00Z",
 "data":{"vaas_subscription_ref":"…","bigship_merchant_ref":"…","identity_provider":"bigship","product_code":"ADDRESS_FILL",
         "environment":"sandbox","status":"active","current_period_start":"…","current_period_end":"…","grace_until":null,
         "features":{},"quota":{},"version":1732597200000000}}
```

## 5. Implemented in Phase 3 (2026-11-30)

The authoritative contract is `docs/openapi.json` (46 operations). These 19 endpoints were added. All of them require an operational
`ADDRESS_FILL` entitlement, except the merchant and usage routes.

| Group | Endpoints | Credential |
|---|---|---|
| Customer auth | `POST /customers/otp/send`, `POST /customers/otp/verify`, `GET /customers/session`, `POST /customers/session/refresh`, `POST /customers/session/revoke` | store (+ `X-BigShip-Customer-Session`, optional `X-BigShip-Shopper-IP`) |
| Address Fill | `GET/POST /address-fill/addresses`, `POST /address-fill/addresses/{id}/select`, `PATCH/DELETE /address-fill/addresses/{id}`, `POST /address-fill/addresses/{id}/default`, `POST /address-fill/assist`, `POST /address-fill/confirm` | store + customer (assist: store; confirm: customer optional) |
| Consent | `POST/GET /consents`, `DELETE /consents/{id}` | store + customer |
| Merchant | `POST /stores/{id}/customer-sessions/revoke`, `GET /usage` | merchant |
| Usage | `GET /stores/{id}/usage` | merchant or own store |

Refinements against §2:
- `otp/send` takes `checkout_session` (an opaque connector value) and `purpose` (`login` | `reauth`), and returns `202`.
- The address list is masked. The full address comes from `POST .../select` (Δ: replaces `?reveal=true`, because revealing is a state change that is metered and audited).
- The save body is `{address, consent: {address_save, notice_version}, make_default}`. A duplicate save returns `200 created:false`, which makes the endpoint idempotent without an `Idempotency-Key`.

New error codes:
- `otp_invalid`, `otp_unavailable`, `otp_delivery_unavailable`
- `customer_session_invalid`, `reauthentication_required`
- `feature_disabled`, `consent_required`
- `address_limit_reached`, `duplicate_address`
- `quota_exceeded`

New validation detail issues:
- Phone: `invalid_format`, `not_a_mobile_number`, `country_not_supported`
- Address: `required`, `too_short`, `unknown_state`, `pincode_state_mismatch`
- Consent: `notice_outdated`

## 6. Implemented in Phase 4 (2026-12-01)

The authoritative contract is `docs/openapi.json` (61 operations). These 13 Address Intelligence endpoints (plus 2 analytics endpoints below) were added. They
never require `ADDRESS_FILL`, and Address Fill never requires `ADDRESS_INTELLIGENCE`. Everything is advisory: no endpoint
blocks a checkout, holds an order, or edits a WooCommerce order or a saved address.

| Method | Path | Credential | Entitlement | Metered |
|---|---|---|---|---|
| GET | `/address-intelligence/status` | merchant or store | store: licensed | no |
| POST | `/address-intelligence/verify` | store | operational | yes |
| POST | `/address-intelligence/normalize` | store | operational | yes |
| POST | `/address-intelligence/suggest` | store | operational | yes |
| POST | `/address-intelligence/score` | store | operational | yes |
| POST | `/address-intelligence/orders/assess` | store | operational + `order_review` | `order_assessment`, once per order |
| GET | `/address-intelligence/orders/{order_ref}` | store | licensed | no |
| GET | `/address-intelligence/assessments` | merchant or store | store: licensed | no |
| GET | `/address-intelligence/assessments/{id}` | merchant or own store | store: licensed | no |
| POST | `/address-intelligence/assessments/{id}/suggestion-outcome` | store | operational | no |
| GET | `/address-intelligence/reviews` | merchant or store | store: licensed | no |
| GET | `/address-intelligence/reviews/{id}` | merchant or own store | store: licensed | no |
| POST | `/address-intelligence/reviews/{id}/actions` | merchant or own store | licensed (both credentials) | no |

Metering of the four checkout/API endpoints: with `checkout_session` the call counts as `checkout_assessment` **once per
checkout session** however often the customer edits; without it, as `api_assessment` once per `Idempotency-Key` (or once per
call without one). Quotas come from the VaaS subscription (`quota.checkout_assessment` etc.) through the Phase 3 meter.

Refinements against §2:
- **Δ** `verify`, `normalize`, `suggest` and `score` share one body: `{address, checkout_session?}`. `score` persists an
  assessment (`201`; an identical replay returns `200` with `replayed: true`). Within one checkout the same address replays
  automatically; outside a checkout, `Idempotency-Key` provides replay, and the same key with another address is `409 idempotency_key_reused`.
- **Δ** The review action endpoint is `POST /reviews/{id}/actions` with `{action, note?, reason?, corrected_address?,
  customer_confirmed?, expected_version?}`. Actions: `confirm`, `request_improvement`, `record_correction`, `reassess`,
  `resolve` (alias `close`), `cancel`, `override`. `If-Match: W/"rv-<version>"` or `expected_version` gives optimistic
  concurrency (`412` when stale). `Idempotency-Key` replays an action without a second transition.
- **Δ added** `orders/assess`, `orders/{order_ref}`, `assessments`, `suggestion-outcome` and `status` (connector order
  screen, correction acceptance analytics, readiness).
- `override` needs a merchant user with role `owner` or `admin` and a reason (≥ 10 chars). A store credential can never override.
- `request_improvement` is recorded with `notification_status: "not_sent"`: no customer message is sent by this service.
- Every response carries `deliverability_guaranteed: false`; `reference_is_test_data: true` whenever the synthetic postal
  fixture was used.

### Analytics (Phase 4I, merchant credential only)

| Method | Path | Notes |
|---|---|---|
| GET | `/address-intelligence/analytics/overview` | Filters: `store_id` (other merchant's store: `404`), `from`, `to` (RFC 3339, default last 30 days, at most 366 days), `top_reasons` (1-25) |
| GET | `/address-intelligence/analytics/daily` | One row per UTC day that has assessments; days without data are omitted, not zero-filled |

`overview` returns, from persisted rows only: assessment totals by status, average score, orders (latest assessment per order), the most common
validation reasons (issues only, with fixed messages), review counts by state, resolution rate (`resolved / (opened - cancelled)`), median hours to
resolve, customer-confirmed corrections, suggestion outcomes and acceptance rates (`(accepted + partially_accepted) / outcomes recorded`), product
usage in the range and the current period's quota position, and how many assessments used test reference data. A rate with no denominator is `null`;
`data_available` is `false` for an empty range. No delivery, RTO or revenue figure is computed or implied.

New error codes: `idempotency_key_reused` (assessment and review action), `invalid_state_transition`, `snapshot_purged`,
`role_required`, `no_suggestions`, `outcome_already_recorded`, `precondition_failed` (stale review version).

## Bagisto platform (2026-12-18)

The API now serves Bagisto stores as well as WooCommerce stores. All changes are additive, and omitted fields default
to WooCommerce:

- `POST /plugins/installations` takes `platform` (`woocommerce` | `bagisto`) and `platform_version`. `wp_version` is
  now required only for WooCommerce; validation issues are `wp_version_required` and `platform_version_required`.
- `POST /plugins/heartbeat` takes an optional `platform_version`.
- `POST /plugins/activation` accepts the check `bagisto_compatible`. The required set depends on the platform.
- `POST /connect/initiate` accepts the Bagisto callback `<site>/<admin prefix>/zipsip/callback` for Bagisto
  installations.
- `GET /plugins/installations` items include `platform` and `platform_version`.
- New error code: `platform_mismatch` (409).

See [BAGISTO_INTEGRATION](BAGISTO_INTEGRATION.md).

## Laravel and plain PHP platforms (2026-12-18)

Two more platforms, additive like Bagisto. Their connectors live in the Bagisto store's repository next to the Bagisto
plugin: `Bigship\ZipsipSdk` (framework-free PHP 8.1+) and `Bigship\ZipsipLaravel` (Laravel 10 to 12).

- `platform` also takes `laravel` and `php`. Both send `platform_version`: the Laravel framework version, or for a
  plain PHP site the PHP version.
- `POST /plugins/activation`: `laravel` requires `php_compatible`, `laravel_compatible` and the shared checks; `php`
  requires `php_compatible` and the shared checks. The check `laravel_compatible` is new.
- `POST /connect/initiate` callbacks, always on the installation's own site and with no query or fragment:
  - `laravel`: `<site>[/<up to two route prefix segments>]/zipsip/callback`
  - `php`: `<site>[/<up to three folders>]/zipsip/callback` or `.../zipsip/callback.php`
- Migration `0014` widens the `platform` check constraints of `stores` and `plugin_installations`.
