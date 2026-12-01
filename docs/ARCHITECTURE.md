# Architecture — BigShip Checkout Service

Status: **Phase 0 baseline** (2026-11-26). Decisions marked **ADR** are binding until superseded in this file.

## 1. Context

```
                         ┌──────────────────────── BigShip ─────────────────────────┐
 Merchant browser ──────►│ VaaS (existing): login, KYC, purchase, billing, consent UI│
                         └───────┬──────────────────────────────┬──────────────────┘
                                 │ merchant token / signed webhook│
                                 ▼                                ▼
 WooCommerce store ───► [Kong, later] ───► bigship_checkout_service (this repo) ──► PostgreSQL
 (PHP connector)        store bearer token  FastAPI API process  + worker process   ──► Redis
     ▲                                          │
 Shopper browser ── first-party only ──┘        ├─► BigShip identity (Sanctum profile API)
 (talks to the store, never to BigShip)         ├─► BigShip ERP shipment events (delivery / RTO)
                                                ├─► OTP / SMS provider
                                                └─► Address provider (Address_Subscription_api, PIN directory)
```

This service is the backend for the three purchasable modules and for the lifecycle of the WooCommerce connector.
It **does not** own merchant login, KYC, payments or billing: VaaS and the BigShip identity system do. It also does not replace
WooCommerce checkout. It returns decisions that the connector applies, and the connector's fallback is
always the normal WooCommerce checkout.

## 2. Style: modular monolith

One deployable image, two process types:

| Process | Entrypoint | Responsibility |
|---|---|---|
| `api` | `uvicorn app.main:app` | All HTTP traffic. Latency-sensitive checkout calls. |
| `worker` (Phase 2+) | `python -m app.workers` | Durable jobs: event processing, VaaS reconciliation, usage roll-ups, re-encryption. |

**ADR-001 — single service, modular inside.** The modules are separate bounded contexts in one codebase and one database. They
can be extracted later because of these rules, which are enforced by review and by an import-linter contract in Phase 2:

1. A module's `router → service → repository → models` stack is private to it.
2. Other modules call it only through the module's `interfaces.py`, which holds Protocols plus DTOs. They never import its repository or ORM models.
3. A module owns its tables. Repositories never join another module's tables.
4. Foreign keys that cross modules are allowed **only** to the tenant anchors `merchants.id` and `stores.id`. Every other
   cross-module reference is a bare UUID.
5. Side effects that cross modules (for example "order delivered → update CX features") go through domain events written
   to a transactional outbox (Phase 2). Modules do not call each other synchronously for them.
6. External systems are reached only through ports (Protocols) that the module defines and adapters that live in `app/integrations/*`.

## 3. Modules and layering

```
app/
  core/            framework concerns: config, db, redis, logging, middleware, errors, security, encryption
  shared/          dependency-free helpers (ids, time, url safety, pagination). No business logic.
  modules/<name>/  router.py · schemas.py · service.py · repository.py · models.py · interfaces.py · exceptions.py
  integrations/<x>/ adapters for external systems (mock + real); they implement ports owned by modules
  workers/         job runner and job handlers (call module services, never repositories)
  api/v1/router.py mounts the module routers
```

`docs/MODULE_BOUNDARIES.md` lists each module's responsibilities, owned tables and allowed dependencies.

## 4. Principals and trust boundaries

| Principal | Credential | Issued by | Used for |
|---|---|---|---|
| **Merchant user** | BigShip/VaaS token (Sanctum, opaque) → exchanged for a short-lived internal JWT | BigShip identity | Store management, consent to connect, policies, reviews, analytics |
| **Store installation** | Access JWT (15 min) + rotating opaque refresh token | This service (`/connect/token`) | All connector calls |
| **Customer session** | Opaque trusted-session token, bound to (customer, store) | This service (OTP verify) | Address Fill calls, always *alongside* a store token |
| **Internal service** | HMAC-signed requests (VaaS, ERP webhooks); mTLS or signed JWT later | Shared secrets / gateway | Webhooks, entitlement sync |
| **BigShip operator** | Internal JWT with role claims (RBAC) | BigShip identity | Releases, suspensions, overrides |

**ADR-002 — the shopper browser never talks to this service directly.** Shopper-facing calls (OTP, address
retrieval, risk decisions) go browser → store (WordPress REST route on the merchant's own domain) → this service, carrying the
store token. The reasons:
- No BigShip credentials and no customer session tokens are exposed to page JavaScript.
- The trusted session can live in an HttpOnly, Secure, first-party cookie on the store domain.
- There is no CORS surface on this service.
- It matches the rule "the backend decides, the connector applies".

The cost is an extra PHP hop. If benchmarks show that this breaks the checkout latency budget, the alternative is a
per-checkout, origin-bound token minted server-side, so the browser can call the service directly. That is recorded as an option, not
built.

**ADR-003 — identity headers are never trusted by default.** `X-Consumer-*`, `X-Authenticated-*`, `X-Merchant-Id` and similar
headers are removed by middleware unless trusted-gateway mode is on *and* the request carries a valid gateway
credential. See `GATEWAY_INTEGRATION.md`.

## 5. Tenancy and data isolation

- Tenant key: `merchant_id`. Sub-tenant: `store_id`. Environment (`sandbox` | `production`) is part of the store
  and its credentials. A sandbox credential can never read production data, because the environment is a claim in the token and is checked
  in every repository query.
- Repositories that read tenant-owned tables need a `TenantContext` that comes from the authenticated principal, never from
  the request body.
- **PostgreSQL row-level security** is the defence in depth. Each transaction runs `SET LOCAL app.current_merchant_id`, and
  RLS policies on tenant tables compare against it. The application role is not the table owner and has no
  `BYPASSRLS`. A separate maintenance role is used only by migrations. Policies arrive with the first tenant tables (Phase 2).
- **Customer identity is global; merchant data is not.** `customers`, `customer_identities`, `customer_addresses` (the vault)
  and `customer_consents` belong to the customer. Merchant-scoped data (`order_events`, `customer_order_features`,
  `risk_assessments`, `address_assessments`) is keyed by `merchant_id`, and RLS applies to it. A store can read a vault address
  only through an active **address grant** (a consent record) for that store. See `DATABASE_DESIGN.md`.

## 6. Data protection

- Envelope encryption (AES-256-GCM): a fresh data key encrypts each value, and a versioned key-encryption key wraps that data key.
  The ciphertext records the KEK id. During rotation, new writes use the new KEK, old KEKs stay available for decryption until
  they are retired, and a background job can re-wrap data keys without decrypting the data. Implemented in `app/core/encryption.py`.
- Equality lookups on encrypted identifiers (phone numbers) use **blind indexes**: HMAC-SHA256 with a versioned index key
  over a normalised value.
- OTPs and refresh tokens are stored only as keyed hashes and never logged. The log formatter redacts by key name
  and masks phone and email patterns in log messages.

## 7. Reliability model

- Every checkout call is **fail-open to normal WooCommerce checkout**. If this service is slow or down, the connector hides
  BigShip UI and continues. The merchant's `fallback_policy` decides what happens to COD when the risk service is unavailable.
  The default is "allow".
- External calls use explicit timeouts. Idempotent calls get bounded retries with jitter, and per-dependency circuit
  breakers come in Phase 2. Non-idempotent writes need an `Idempotency-Key`.
- **ADR-004 — durable jobs on PostgreSQL** (Phase 2). A `jobs` table is claimed with `FOR UPDATE SKIP LOCKED`, and the outbox row
  is written in the same transaction as the business change. Retries use backoff, and a dead-letter state follows `max_attempts`. Redis
  is used only for cache, rate limits, OTP challenges and short-lived authorisation codes, so losing Redis never loses
  business data. The rejected alternatives were Celery or ARQ on Redis: they need another durability tier and offer no transactional enqueue.
- Redis holds no source-of-truth data. Entitlements are cached with a version stamp, and a cache miss reads PostgreSQL.

## 8. Observability

- JSON logs on stdout, one line per event, with `request_id`, `trace_id`, `module` and `principal_type`. PII is redacted.
- `X-Request-ID` is accepted when it is well formed and generated otherwise. It is echoed on every response. W3C `traceparent` is propagated.
  OpenTelemetry export is a Phase 6 item.
- Prometheus `/metrics` reports request count and latency per route template plus module-specific counters. It is internal-only, and the gateway must not
  expose it.
- `/health/live` checks the process only. `/health/ready` checks PostgreSQL and Redis with short timeouts.

## 9. Technology

Python 3.12, FastAPI, Pydantic v2 / pydantic-settings, SQLAlchemy 2 async + asyncpg, Alembic, redis-py asyncio,
HTTPX, `cryptography`, PyJWT, prometheus-client, pytest. Docker Compose for local PostgreSQL 16 and Redis 7.

## 10. What this service deliberately does not do

- It does not handle payments or invoices (VaaS), merchant login or KYC (BigShip identity), or shipping and tracking (BigShip ERP).
- It does not install plugins remotely and never stores WordPress admin credentials.
- It does not produce marketing or analytics numbers it cannot compute. The prototype's dashboard figures are sample data.
- It does not use synthetic customer history in production, and it does not use sensitive personal characteristics in risk scoring.

## 11. Approved technical decisions (recorded 2026-11-26, Phase 2)

Approved by the project owner as **technical implementation decisions**. They do not replace formal product or legal approval.

| # | Decision | Where enforced |
|---|---|---|
| D1 | Three products only: Address Fill, Address Intelligence, CX Risk | `products` CHECK constraint + seed |
| D2 | WooCommerce is the only platform. Legacy products, Shopify, mobile SDKs and `pk_`/`sk_` keys are out of scope | `stores.platform` CHECK; no such routes |
| D3 | Address Fill includes basic address assistance. Address Intelligence is the separate paid engine | Config schema; entitlement per product |
| D4 | Reuse `Address_Subscription_api` through an adapter (Phase 4), unmodified. **Phase 4 outcome:** the adapter is registered but disabled everywhere (Q9); deterministic validation needs no provider | `integrations/address_provider`, `address_intelligence/providers.py` |
| D5 | OTP has at least 6 digits | `generate_numeric_code` refuses fewer |
| D6 | Trusted sessions: default 30 days and a platform maximum, with revocation | `BSC_TRUSTED_SESSION_MAX_DAYS`; config validation |
| D7 | OTP required at each new store. A future SSO may use a first-party redirect flow | Phase 3 design |
| D8 | Cross-merchant address sharing and order-history sharing **disabled** pending legal and security approval | Pinned `Literal[False]` settings |
| D9 | PostgreSQL-backed durable jobs; Redis only for temporary state and cache | ADR-004 (worker lands with order events, Phase 5) |
| D10 | Application-level tenant isolation **plus** PostgreSQL RLS | Migration 0002, `bsc_app` role |
| D11 | Mock VaaS identity and subscriptions until real contracts exist | `integrations/bigship_vaas` (refused outside local/test) |
| D12 | No Kong integration yet | `GATEWAY_INTEGRATION.md` only |

### ADR-005: tenant context and explicit system context
Every request transaction is bound to one merchant with `set_config('app.current_merchant_id', …, true)`. The merchant
comes from the authenticated principal: the merchant token or the store JWT. Flows that run *before* a tenant is
known take an explicit, named, transaction-local bypass, `system_context(session, reason=…)`. These flows are
installation registration, code exchange, refresh, download-token redemption and VaaS webhooks. The bypass is
nesting-aware and greppable. The runtime role `bsc_app` is not a superuser, not the owner, and has no BYPASSRLS, so
any query that forgets the context returns nothing. An insert or update for another tenant fails at the database.

### ADR-006: authorisation state in PostgreSQL, not Redis
`authorization_requests`, `authorization_codes` (keyed hash only) and `refresh_token_families`/`store_credentials`
are durable tables. A code is consumed with a single conditional `UPDATE … RETURNING`, which is atomic under
concurrency (tested with 8 parallel exchanges). Keeping codes durable means a replay can still be attributed to the
family it issued, so that family can be revoked. Redis holds only the access-token revocation deny-list. When Redis
is unreachable, store authentication **fails closed** and returns `fallback: true`.

### ADR-007: cache keyed by configuration version
Computed store access is cached under `bsc:access:{store_id}:{config_version}`. Every change that can alter access
bumps `stores.config_version` in the same transaction. This includes subscription events, configuration, lifecycle
transitions and connects. A stale cache entry therefore can never be read after a committed change, and there is
no invalidate-before-commit race. The TTL is also capped at the next subscription expiry.

### ADR-008: DB session finishes before the response
The DB session dependency uses FastAPI `scope="function"`, so commit or rollback completes **before** the response is
sent. The connector can never see success for a write that later fails to commit.

### ADR-009: development-only mock VaaS screens
`/dev/mock-vaas/*` gives a real browser and a real WordPress somewhere to authorise during local tests. These routes
are mounted only when `BSC_IDENTITY_PROVIDER=mock` *and* the environment is local or test. They are absent from OpenAPI,
use double-submit CSRF, and carry a "MOCK" banner. Mock-identity webhook events are ignored in staging and production.

### Known architectural debt (Phase 2)
Modules call each other's `service.py` classes, which return ORM objects. They do not yet go through DTO-only
`interfaces.py` (ADR-001 rule 2). The cross-module calls are few and listed in MODULE_BOUNDARIES §Phase 2. They must be
converted to DTO interfaces before any module is extracted.

## 12. Phase 3 decisions (2026-11-30)

### ADR-010: customer identity is merchant-scoped while cross-merchant sharing is disabled
§5 originally described customer identity as global. As long as D8 keeps cross-merchant sharing disabled, a global
identity would only add risk. Phase 3 therefore scopes **every** customer table (`customers`, `customer_identities`,
`otp_challenges`, `trusted_sessions`, `customer_consents`, `customer_addresses`, `address_grants`,
`address_confirmations`) by `merchant_id`, with forced RLS like the Phase 2 tables:

- The same phone at two merchants is two unrelated customers.
- The blind-index purpose includes the merchant id (`customer-phone|<merchant_id>`), so even a full database dump cannot
  join two merchants' customers on the index.
- No customer flow needs `system_context`.

A future cross-merchant identity (SSO, C7) would need legal approval and a separate, explicitly consented linking
layer. It must not be added by relaxing these tables.

### ADR-011: OTP challenges in PostgreSQL, Redis only for rate limits
SECURITY_MODEL §3 first placed OTP hashes in Redis. Phase 3 stores challenges in PostgreSQL instead, for the same reasons as
ADR-006:
- A single conditional `UPDATE … RETURNING` counts the attempt and consumes the challenge atomically.
- Failed attempts are committed before the error response.
- Losing Redis cannot reset an attempt counter.

Redis keeps the rate-limit counters (cooldown, per phone, per store, per checkout session, per shopper IP) and the
dev-only mock inbox. When Redis is unavailable, OTP **fails closed** with `fallback: true`.

### ADR-012: trusted sessions rotate inside a fixed family lifetime
Each OTP login creates a session family with one absolute expiry: the store's `trusted_session_days`, capped by the
30-day platform maximum (D6). Two hours if the merchant switched trusted sessions off. Refresh rotates the token
and never extends that expiry. A rotated token presented more than 60 s after rotation revokes the family. Inside
those 60 s it is only rejected, which covers two tabs racing. A login always replaces any session the browser
carried, which defends against session fixation. Store disconnect and the merchant's "revoke all" end every
family of the store.
