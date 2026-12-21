# BigShip Checkout Service

Backend for **BigShip Checkout Intelligence**: Address Fill, Address Intelligence and CX Risk, plus the lifecycle of the
WooCommerce connector (download, installation, store authorisation, entitlements, updates).

**Status:** Phases 0–3 are complete for local development (not production-ready).
- **Phase 2** delivered platform and plugin management: merchants, stores, the connector lifecycle, store
  authorisation, entitlements, remote configuration, heartbeat and a real WooCommerce connector.
- **Phase 3** delivered **Address Fill**: customer identity, OTP, trusted sessions, consent, the encrypted address
  vault, Address Fill APIs, usage metering, and connector v0.2.0 with Classic Checkout and Checkout Blocks.
- **Address Intelligence and CX Risk are not implemented.**
- **Mocked locally:** VaaS login and subscriptions, and the OTP provider.

See [docs/PHASE_3_REPORT.md](docs/PHASE_3_REPORT.md) and [docs/IMPLEMENTATION_PLAN.md](docs/IMPLEMENTATION_PLAN.md).

## Documentation

| Doc | Purpose |
|---|---|
| [ARCHITECTURE](docs/ARCHITECTURE.md) | Context, ADRs, principals, tenancy, reliability |
| [REQUIREMENTS](docs/REQUIREMENTS.md) | Scope, prototype contradictions, open questions, dependencies |
| [MODULE_BOUNDARIES](docs/MODULE_BOUNDARIES.md) | Module responsibilities, dependency rules, ports and adapters |
| [DATABASE_DESIGN](docs/DATABASE_DESIGN.md) | Schema, isolation, RLS plan |
| [API_CONTRACTS](docs/API_CONTRACTS.md) | Endpoints, auth schemes, error codes |
| [SECURITY_MODEL](docs/SECURITY_MODEL.md) | Threats, controls, tokens, encryption |
| [GATEWAY_INTEGRATION](docs/GATEWAY_INTEGRATION.md) | Proposed Kong routes (not applied) |
| [WOOCOMMERCE_INTEGRATION](docs/WOOCOMMERCE_INTEGRATION.md) | Connector design, connect flow, Classic, Blocks, HPOS |
| [CUSTOMER_AUTHENTICATION](docs/CUSTOMER_AUTHENTICATION.md) | Phone identity, OTP, trusted sessions (Phase 3) |
| [ADDRESS_VAULT_SECURITY](docs/ADDRESS_VAULT_SECURITY.md) | Encrypted vault, eligibility, erasure, key rotation, provider adapter |
| [CONSENT_MANAGEMENT](docs/CONSENT_MANAGEMENT.md) | Purpose-specific, versioned, revocable consent |
| [USAGE_METERING](docs/USAGE_METERING.md) | Idempotent usage, atomic quotas (no prices) |
| [WOOCOMMERCE_ADDRESS_FILL](docs/WOOCOMMERCE_ADDRESS_FILL.md) | Address Fill in the plugin (Classic + Blocks) |
| [BAGISTO_INTEGRATION](docs/BAGISTO_INTEGRATION.md) | Bagisto as a second store platform (`Bigship\Zipsip` plugin) |

## Local development

Requirements: Python 3.12, Docker. Host ports used: **45432** (PostgreSQL), **46379** (Redis), **8205** (API, standalone: no api-gateway) and
**18180** (local WordPress). They are chosen so the stack does not clash with other local BigShip stacks.

```bash
python -m venv .venv
.venv/Scripts/activate            # Windows (Linux/macOS: source .venv/bin/activate)
pip install -e ".[dev]"
python scripts/generate_dev_env.py   # writes .env with fresh random local secrets
docker compose up -d --build         # postgres, redis, migrate (alembic upgrade head), api
curl http://127.0.0.1:8205/health/ready
```

Run the API on the host instead of in Docker:

```bash
docker compose up -d postgres redis
alembic upgrade head
uvicorn --factory app.main:create_app --reload --port 8205
```

API docs: `http://127.0.0.1:8205/docs`. Only in `local`/`test`; disabled in staging and production.

## Local WooCommerce connector (real WordPress)

```bash
python scripts/build_plugin_zip.py                                   # dist/bigship-checkout-v<version>.zip + .sha256 (reproducible)
python scripts/publish_release.py dist/bigship-checkout-v0.2.0.zip   # local release registry (signed, not production-ready)
bash scripts/wp_local_setup.sh                                       # WordPress + WooCommerce on http://localhost:18180
python scripts/wp_integration_test.py                                # Phase 2: 39-step install/connect/checkout/disconnect test
python scripts/wp_address_fill_e2e.py                                # Phase 3: 36-step browser E2E (v0.1.0 -> v0.2.0, Classic + Blocks)
python scripts/benchmark_phase3.py --wp                              # local Address Fill latency (not production numbers)
python -m scripts.customer_data_maintenance purge|rewrap|count-old-kek  # retention purge and KEK re-wrap
```

Manual run: log in to `http://localhost:18180/wp-admin` (password in `connectors/woocommerce/local/.env`). Then upload the
ZIP under Plugins → Add New → Upload, activate it, and open WooCommerce → BigShip Checkout → **Connect BigShip Account**.
The consent page is the **MOCK VaaS** page on `http://localhost:8205/dev/mock-vaas/`. Mock subscriptions can be granted
at `http://localhost:8205/dev/mock-vaas/`.

## Environment variables (Phase 2 additions)

| Variable | Purpose |
|---|---|
| `BSC_IDENTITY_PROVIDER` | `mock` (local/test only) or `bigship` (Sanctum adapter; needs `BSC_BIGSHIP_IDENTITY_BASE_URL`) |
| `BSC_VAAS_CONNECT_URL` | Consent screen the plugin redirects to (mock: `http://localhost:8205/dev/mock-vaas/connect`) |
| `BSC_VAAS_WEBHOOK_SECRETS` | JSON list of HMAC secrets for `/webhooks/vaas` (several allowed during rotation) |
| `BSC_MIGRATION_DATABASE_URL` | Owner role for Alembic (`BSC_DATABASE_URL` is the RLS-restricted runtime role `bsc_app`) |
| `BSC_ALLOW_HTTP_STORE_URLS` | Local only: accept `http://` store URLs (refused in staging/production) |
| `BSC_PLUGIN_ARTIFACT_DIR`, `BSC_PLUGIN_SIGNING_PRIVATE_KEY`, `BSC_PLUGIN_SIGNING_KEY_ID` | Private release storage and Ed25519 signing (local key; HSM/KMS in production) |
| `BSC_AUTH_CODE_TTL_S` (60), `BSC_CONNECT_REQUEST_TTL_S` (600), `BSC_REFRESH_TOKEN_TTL_DAYS` (90), `BSC_DOWNLOAD_TOKEN_TTL_S` (300) | Connect and download lifetimes |
| `BSC_ENTITLEMENT_CACHE_TTL_S`, `BSC_HEARTBEAT_INTERVAL_S`, `BSC_HEARTBEAT_STALE_AFTER_H` | Cache and health thresholds |

## Environment variables (Phase 3 additions)

| Variable | Purpose |
|---|---|
| `BSC_OTP_PROVIDER` | `mock` (local/test only; codes in the dev inbox `/dev/mock-otp/inbox`) or `disabled` (OTP answers 503 + fallback) |
| `BSC_OTP_TTL_S` (300), `BSC_OTP_MAX_ATTEMPTS` (5), `BSC_OTP_RESEND_COOLDOWN_S` (30), `BSC_OTP_SEND_PER_*` | OTP lifetime and abuse limits |
| `BSC_OTP_ALLOWED_COUNTRY_CODES` (`91`) | E.164 country codes accepted for OTP |
| `BSC_TRUSTED_SESSION_MAX_DAYS` (30, hard cap 30), `BSC_CUSTOMER_REAUTH_WINDOW_S` (900) | Session lifetime and step-up window |
| `BSC_ADDRESS_SAVE_NOTICE_VERSION`, `BSC_MAX_SAVED_ADDRESSES` (10), `BSC_ADDRESS_RETENTION_DAYS` (365) | Consent notice version, vault limit and retention |
| `BSC_ADDRESS_PROVIDER` (`none`) | `address_subscription_api` requires base URL, token and `BSC_ADDRESS_PROVIDER_EXTERNAL_AI_APPROVED=true` (Q9) |
| `BSC_LOCAL_PG_HOST_PORT` (45432), `BSC_LOCAL_REDIS_HOST_PORT` (46379) | Local Compose host ports (kept below the Windows dynamic port range) |

## Known limitations

These are listed in full in `docs/PHASE_3_REPORT.md` §10–12:
- VaaS and the OTP provider are mocked.
- The ZIPs are development pre-releases.
- The plugin-side updater hook is not implemented yet.
- Address Intelligence and CX Risk are pending.
- Only WP 7.1.5 / WC 11.3.1 / PHP 8.2 with HPOS on has been tested.
- Benchmarks are local only.

## Tests

```bash
pytest                      # everything (integration tests need: docker compose up -d postgres redis)
pytest -m "not integration" # no external services needed
ruff check app tests scripts migrations
```

Integration tests create and drop a separate `bsc_test` database. They never touch the `bsc` development database.

## Migrations

```bash
alembic revision -m "describe change"     # write migrations by hand or autogenerate, then review
alembic upgrade head
alembic check                             # fails if models and migrations drift
```

Alembic reads `BSC_MIGRATION_DATABASE_URL` (falling back to `BSC_DATABASE_URL`), so migrations can run under a separate
owner role.

## Configuration

All settings use the `BSC_` prefix. See `app/core/config.py` and `.env.example`. Staging and production refuse unsafe settings:
debug mode, a fixed OTP, private outbound hosts, a non-HTTPS public URL, and in production also the local key provider and HS256.

## Ground rules

- This service does not modify other BigShip services, databases or the Kong configuration.
- Production integrations stay disabled until contracts, credentials and integration tests are verified.
- Mocked or synthetic test runs are never reported as production verification.
