# Implementation Plan and Status

Legend: ✅ done and tested · 🟡 partial · ⏳ not started · 🔒 blocked on an external dependency (see REQUIREMENTS §5)

## Phase 0: Architecture and requirements ✅ (2026-11-26)

Delivered: ARCHITECTURE, REQUIREMENTS (15 prototype contradictions, 13 open questions, dependency list), MODULE_BOUNDARIES,
DATABASE_DESIGN, API_CONTRACTS (with refinements marked Δ), SECURITY_MODEL, GATEWAY_INTEGRATION, WOOCOMMERCE_INTEGRATION,
and `connectors/woocommerce/README.md`. The prototype was copied to `docs/reference/` for traceability.

## Phase 1: Microservice foundation ✅ (2026-11-26)

| Component | Status | Location |
|---|---|---|
| FastAPI app factory, lifespan, DI container | ✅ | `app/main.py`, `app/core/dependencies.py` |
| Env-based config with production guards | ✅ | `app/core/config.py` |
| Async SQLAlchemy engine/sessions, naming conventions, UUIDv7, `tenant_scope` (RLS hook) | ✅ | `app/core/database.py`, `app/shared/ids.py` |
| Redis client, atomic rate limiter | ✅ | `app/core/redis.py`, `app/core/rate_limit.py` |
| JSON logging with PII redaction | ✅ | `app/core/logging.py` |
| Middleware: request ID, traceparent, security headers, HSTS, body limit, identity-header stripping, root path, metrics, PII-free access log, last-resort 500 | ✅ | `app/core/middleware.py` |
| Error envelope and stable codes; validation errors never echo input | ✅ | `app/core/exceptions.py` |
| Envelope encryption (AES-256-GCM, KEK rotation, re-wrap), blind indexes, KMS adapter interface | ✅ | `app/core/encryption.py` |
| Token, keyed-hash, PKCE, webhook-signature and JWT primitives | ✅ | `app/core/security.py` |
| SSRF guard and store-URL normalisation | ✅ | `app/shared/url_safety.py` |
| Audit module (model, repository, service), append-only DB trigger | ✅ | `app/modules/audit`, `migrations/versions/0001_foundation.py` |
| Health (`/health/live`, `/health/ready`) and `/metrics` | ✅ | `app/api/health.py` |
| Alembic (async env, own credentials) | ✅ | `migrations/` |
| Dockerfile (non-root, healthcheck), Compose (postgres, redis, migrate, api) | ✅ | root |
| OpenAPI export | ✅ | `scripts/export_openapi.py` → `docs/openapi.json` |
| Module packages with contract docstrings only (no routers, no placeholder endpoints) | ✅ | `app/modules/*`, `app/integrations/*` |

### Phase 1 verification: actual results (2026-11-26, Windows 11, Python 3.12.7, Docker Desktop)

- `pytest`: **92 passed, 0 skipped, 0 failed** (4.3 s).
  - 81 unit, security and contract tests (no external services).
  - 11 integration tests against **real** PostgreSQL 16 and Redis 7 containers (local Compose, dedicated `bsc_test` database):
    migration upgrade, downgrade to base and re-upgrade; `alembic check` reports no model/migration drift; audit append-only
    trigger blocks UPDATE, DELETE and TRUNCATE; CHECK constraints; atomic rate limiter under 50 concurrent hits;
    transaction-local tenant setting does not leak across pooled transactions; readiness against live dependencies.
- `ruff check`: clean.
- Docker: `docker compose up -d --build` → the `migrate` container applied `0001`. `GET /health/ready` →
  `{"status":"ready","checks":{"database":"ok","redis":"ok"}}`. Logs are JSON.
- **Not verified:** performance (no benchmarks run), production KMS (no adapter client exists), RLS (no tenant tables yet; Compose uses a
  superuser), and anything WooCommerce-related (no connector yet).

## Phase 2: Platform and plugin management ✅ (2026-11-26), see `docs/PHASE_2_REPORT.md`

| Item | Status |
|---|---|
| Migration 0002 (14 tables, product seed, RLS on 12 tables), separate owner and runtime roles | ✅ |
| Mock VaaS identity + subscriptions (refused outside local/test); BigShip Sanctum identity adapter (contract unverified, no live test) | ✅ / 🔒 Q1–Q3 |
| Merchant, store, configuration, entitlement, subscription, webhooks, plugin management, authentication modules | ✅ |
| Connect flow (PKCE, single-use codes, rotation, reuse detection, revocation, clone protection) | ✅ |
| Signed releases, protected downloads, update metadata (server-side) | ✅ |
| Real WooCommerce connector v0.1.0, reproducible ZIP, local release registration | ✅ (development pre-release) |
| Real WordPress 7.1.5 + WooCommerce 11.3.1 integration (39 steps) | ✅ |
| Local benchmarks of the store-to-backend path | ✅ (local only) |
| Plugin-side WordPress updater hook + signature check before install | ⏳ Phase 7 (v0.1.0 → v0.2.0 upgrade verified manually via WP Admin) |
| Usage metering (`usage_records`) | ✅ Phase 3F |
| Durable job worker + outbox (ADR-004 / D9) | ⏳ Phase 5 (first consumer: order events) |

## Phase 3: Address Fill ✅ (2026-11-30), see `docs/PHASE_3_REPORT.md`

Baseline check before Phase 3 (2026-11-30, run fresh, not taken from the Phase 2 report):
- 155/155 Python tests passed and 39/39 real WordPress steps passed; `ruff` clean; `/health/ready` ready; migration head `0002`.
- Commit `c8c85cf` is the Phase 0–2 baseline.
- One environment fix was needed: after a reboot, Windows (WinNAT) had reserved host port 55432, so the local Compose
  ports moved to 45432 (PostgreSQL) and 46379 (Redis). Both are below the Windows dynamic range and can be overridden.

| Sub-phase | Scope | Status | Evidence |
|---|---|---|---|
| 3A Customer identity | Merchant-scoped customers (ADR-010), E.164, encrypted phone, merchant-keyed blind index with lazy key-version upgrade, RLS, DTO interfaces | ✅ | migration `0003`; `test_phase3_identity.py`, `test_phase3_identity_logic.py` |
| 3B OTP authentication | 6-digit CSPRNG codes, keyed hash only, TTL, attempts, cooldown and supersede, per phone/store/checkout/IP limits, atomic consumption, store + checkout binding, provider port, mock provider + dev inbox (🔒 Q4) | ✅ | same |
| 3C Trusted sessions | Store-bound, ≤ 30 days, rotation without extension, reuse detection, logout, merchant revoke-all, disconnect revokes, fixation defence, step-up re-authentication | ✅ | same; `docs/CUSTOMER_AUTHENTICATION.md` |
| 3D Consent + address vault | Versioned, revocable `address_save` consent per (customer, store); grants per (address, store); encrypted vault (AAD per row/field); dedupe; default; limit; erasure on delete or revocation (CHECK-enforced); retention purge; KEK + blind-index rotation with re-wrap job | ✅ | migration `0004`; `test_phase3_address_fill.py`; `docs/ADDRESS_VAULT_SECURITY.md`, `docs/CONSENT_MANAGEMENT.md` |
| 3E Address Fill APIs | Recognition (`GET /customers/session`), eligible retrieval (masked), select (reveal), save/edit/delete/default, basic normalisation + required-field validation (`/assist`), confirmation with manual fallback, entitlement + merchant feature toggles; `Address_Subscription_api` adapter (disabled by default: external AI, no service credential) | ✅ | same |
| 3F Usage metering | Idempotent `usage_records`, atomic merchant-level `usage_counters` with quota from the subscription (hard stop, no prices), metrics `otp_send`/`customer_login`/`address_retrieval`/`address_confirmation`, merchant and store aggregation APIs, subscription enforcement; ADDRESS_FILL `implementation_status = available` | ✅ | migration `0005`; `test_phase3_usage.py`; `docs/USAGE_METERING.md` |
| 3G WooCommerce Address Fill | Same plugin, v0.2.0: Classic and Blocks implemented separately; server-to-server REST proxy; encrypted HttpOnly session cookie; CSRF bound to an HttpOnly checkout cookie; gating (entitlement, config, capability, backend health) + circuit breaker; unticked consent; fail-open order hooks; HPOS-safe PII-free order meta | ✅ | `docs/WOOCOMMERCE_ADDRESS_FILL.md` |
| 3H Release v0.2.0 + verification | Reproducible signed `dist/bigship-checkout-v0.2.0.zip` (v0.1.0 preserved); install + upgrade in real WordPress; 36-step Chromium E2E; Phase 2 suite 39/39 on v0.2.0; 227 Python tests; local benchmarks | ✅ | `docs/phase3/*`, `docs/PHASE_3_REPORT.md` |

## Phase 4: Address Intelligence 🟡 (in progress, started 2026-11-30)

Baseline check before Phase 4 (run fresh on 2026-11-30):

| Check | Result |
|---|---|
| Python tests | 227/227 passed |
| `ruff` | clean |
| Migration head | `0005` |
| `/health/ready` | ready |
| WordPress Phase 2 suite | 39/39 passed |
| Address Fill E2E | **35/36 on the first run.** The "consent revocation" step timed out right after the Phase 2 suite. 36/36 on an immediate rerun. Tracked as a flake |
| Ports | 45432, 46379, 18100 and 18180 all verified |

| Sub-phase | Scope | Status | Evidence |
|---|---|---|---|
| 4A Shared address domain | `app/shared/address/`. Typed interfaces (structured, normalized, context, reference evidence, check result, assessment, correction, provider capability). Normalisation moved from Address Fill, with no duplicated logic. Deterministic parser (house, building, street, locality, village, landmark, commercial unit), address type and placeholder detection | ✅ | `test_phase4_address_domain.py` |
| 4B PIN directory | Versioned datasets (staged/active/retired/failed), atomic activation, rollback, data.gov.in CSV importer (both layouts, schema and row validation, duplicate merge, reject threshold, checksum idempotency), indexed lookup with a bounded cache, health, read-only RLS for the runtime role. **No official dataset is bundled.** A synthetic fixture is provided for tests | ✅ (🔒 official dataset: Q8) | migration `0006`; `test_phase4_pin_directory.py` |
| 4C Validation engine | Deterministic, no I/O. Checks: structure, PIN format, country, state, city/district against every post office of the PIN, locality, house/building, street, context, placeholders and contradictions. Evidence states: VALID, INVALID, MISSING, AMBIGUOUS, REFERENCE_UNAVAILABLE, UNSUPPORTED_COUNTRY, NOT_APPLICABLE. Rural, urban, apartment and commercial applicability. The original address is never modified | ✅ | `engine.py`; `test_phase4_engine.py` |
| 4D Scoring engine | Rule set `1.0.0` (weights 20/20/20/20/10/10, configurable, not calibrated). Unavailable evidence is excluded from the denominator. A critical inconsistency caps the score at 59 and the category at NEEDS_ATTENTION. Separate completeness, consistency and confidence. Categories HIGH_QUALITY, NEEDS_ATTENTION, INCOMPLETE and UNABLE_TO_ASSESS. Deterministic | ✅ | `rules.py`, `engine.py`; same tests |
| 4E Provider integration | Typed capability declarations, registry, per-call gates (own switch `BSC_ADDRESS_INTELLIGENCE_EXTERNAL_EVIDENCE`, DPA approval, production approval, declared capability, circuit breaker), hard timeout, strict response validation, failure classes (timeout, transport, bad_response, provider_unavailable, circuit_open), PII-free logs and provenance. Provider evidence never changes the score. `Address_Subscription_api` is registered but disabled everywhere; the switch is rejected outside local/test | ✅ (🔒 Q9) | `providers.py`; `test_phase4_providers.py` |
| 4F Assessments and review | Migration `0007`: assessments (score, status, confidence, rule and PIN-dataset versions, PII-free reasons and suggestion metadata, provider provenance, encrypted snapshot only for order/review sources with `snapshot_expires_at`, 90 days), reviews (6 states, `version` for optimistic concurrency, one open review per order), append-only history (DB trigger), store-belongs-to-merchant trigger, forced RLS, read-only rule versions. Idempotent assessments and review actions, customer-confirmed corrections, reassessment, owner/admin override with reason, audit events, `not_sent` for improvement requests, snapshot purge and KEK re-wrap in the maintenance jobs | ✅ | `models.py`, `service.py`, `reviews.py`; `test_phase4_assessments.py`, `test_migrations.py`, `test_rls.py` |
| 4G APIs, entitlement, metering | 13 endpoints (`API_CONTRACTS.md` §6). Independent `ADDRESS_INTELLIGENCE` entitlement (operational for new assessments, licensed for reads/actions), store and merchant authorization (404 across tenants and stores), module switches (`checkout_assistance`, `order_review`, `flag_low_quality_addresses`), Phase 3 meter reused (`checkout_assessment` once per checkout, `order_assessment` once per order, `api_assessment` per key), atomic quota, subscription expiry, migration `0008` marks the product implemented | ✅ | `router.py`, `schemas.py`; `test_phase4_api.py`, `tests/contract/test_openapi.py` |
| 4H WooCommerce | | ⏳ | |
| 4I Analytics | `GET /address-intelligence/analytics/overview` and `/daily` (merchant credential). Computed only from persisted assessments, reasons, reviews, review actions and usage records: totals and averages, status breakdown (all assessments and latest per order), common validation reasons, review counts and resolution rate, correction acceptance rate, product usage and quota position, store and date filters. Empty ranges give `null` rates and `data_available: false`; no RTO, delivery or revenue figure exists. Another merchant's store is `404`; no customer text in any response | ✅ | `analytics.py`; `test_phase4_analytics.py` (5 tests) |
| 4J Release v0.3.0 + verification | | ⏳ | |

## Phase 5: CX Risk ✅ (2026-12-01), see `docs/PHASE_5_REPORT.md`, `docs/CX_RISK.md`

| Part | Scope | Status |
|---|---|---|
| Order events | Idempotent placed / cancelled events (store) and verified delivered / RTO (merchant credential / ERP), out-of-order safe, migration `0009` | ✅ |
| Job queue | Minimal PostgreSQL queue (`SKIP LOCKED`, backoff); first consumer: ERP outcome checks (`scripts/run_jobs.py`) | ✅ |
| ERP adapter | `disabled` by default, `mock` local/test only; real contract 🔒 Q7 | ✅ (mock) |
| Rule engine | v1.0.0, LOW / MEDIUM / HIGH / INSUFFICIENT_DATA, reason codes, new customer neutral, optional address signal | ✅ |
| Policy | Advisory by default; COD restriction only when enabled; prepaid never restricted; no cross-merchant history | ✅ |
| APIs | evaluate, order events, logistics events, policy, analytics; existing auth, entitlement, metering (`risk_evaluation`) | ✅ |
| WooCommerce v0.4.0 | Classic + Blocks, server-side enforcement, fail-open, 31-step E2E | ✅ |

## Phase 6: Analytics and hardening ⏳
Usage and analytics APIs, OpenTelemetry, partitioning and retention (🔒 Q13), circuit breakers, load tests with **measured**
p95 figures, chaos tests (Redis down, PostgreSQL slow).

## Phase 7: WooCommerce connector ⏳
Separate PHP project. Test matrix {Classic, Blocks} × {HPOS on/off} × {BigShip up/down} against a local WooCommerce.

## Phase 8: Gateway integration ⏳
Apply `GATEWAY_INTEGRATION.md` through the platform team. No Kong change is made from this repository.
