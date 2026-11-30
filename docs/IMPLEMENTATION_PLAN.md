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
| Plugin-side WordPress updater hook + signature check before install | ⏳ Phase 7 |
| Usage metering (`usage_records`) | ⏳ Phase 3 |
| Durable job worker + outbox (ADR-004 / D9) | ⏳ Phase 5 (first consumer: order events) |

## Phase 3: Address Fill ⏳
OTP (mock sender 🔒 Q4), customer identities, trusted sessions, consent and grants, vault CRUD, eligible retrieval, confirm,
basic assistance. Tests: OTP limits, enumeration resistance, saved-address ownership, cross-store consent, session revocation.

## Phase 4: Address Intelligence ⏳
PIN directory import (source 🔒 Q8), deterministic rules, scoring with reasons, review workflow, provider adapter for
`Address_Subscription_api`. The AI path stays disabled until Q9 is resolved.

## Phase 5: CX Risk ⏳
Order-event ingestion (idempotent, ordered), ERP adapter (mock 🔒 Q7), features (merchant scope; network scope 🔒 Q6),
versioned rule engine, policies, checkout decisions plus decision tokens, server-side revalidation, override.

## Phase 6: Analytics and hardening ⏳
Usage and analytics APIs, OpenTelemetry, partitioning and retention (🔒 Q13), circuit breakers, load tests with **measured**
p95 figures, chaos tests (Redis down, PostgreSQL slow).

## Phase 7: WooCommerce connector ⏳
Separate PHP project. Test matrix {Classic, Blocks} × {HPOS on/off} × {BigShip up/down} against a local WooCommerce.

## Phase 8: Gateway integration ⏳
Apply `GATEWAY_INTEGRATION.md` through the platform team. No Kong change is made from this repository.
