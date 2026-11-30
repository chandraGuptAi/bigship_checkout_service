# Phase 2 Report: Platform and Plugin Management

Date: 2026-11-26 · Status: **complete, with the limitations listed in §9** · Production readiness: **not production-ready**

Mocked in this phase, and labelled as mock everywhere it appears: **VaaS merchant login** and **VaaS subscriptions**.
Everything else ran for real on local infrastructure: PHP plugin installation and execution in WordPress,
server-to-server HTTP, PostgreSQL with RLS under a restricted role, Redis, WooCommerce orders.

## 1. Baseline verification (before changes)
- The Phase 0/1 docs, code and migration were reviewed. The baseline was 92/92 passing. A first rerun showed 3 failures, which my own in-progress config edit had introduced (the mock provider was banned in staging), and these were fixed by adding a non-mock `bigship` identity option.
- Docker ports in use by other projects were found and avoided: 18000, 18200, 18300, 8085–9000, 5433/5434, 6379, 8000, 3000. WordPress uses **18180**, and its database has no host port.
- No other BigShip project, the Kong configuration or any database outside this project was modified. The sibling repositories were read only.
- Git was initialised in `bigship_checkout_service/` only, after confirming that `.env` files, keys, dumps, ZIPs, `var/` and the venv are ignored. **Nothing has been committed and nothing pushed.**

## 2. Architecture changes
The approved decisions D1–D12 and ADR-005…009 are recorded in ARCHITECTURE §11:
- tenant context plus an explicit, nesting-aware `system_context` bypass
- authorisation state held durably in PostgreSQL
- an access cache keyed by `config_version`
- the DB session committing before the response is sent
- a development-only mock VaaS

The debt item is that cross-module calls still go through service classes rather than DTO interfaces.

## 3. Modules
| Module | Contents |
|---|---|
| `merchant` | model, identity port, mock + Sanctum adapters (`integrations/bigship_vaas/identity.py`), `GET /merchants/me` |
| `store` | model, ownership verification (one live owner per site and environment), list/get/disconnect, activation checklist |
| `configuration` | strict per-product settings, ETag/If-Match, forbidden options pinned off |
| `plugin_management` | releases (Ed25519), artifact store (local adapter), single-use downloads, installation state machine, heartbeat, health classification, update metadata, installation analytics |
| `authentication` | connect initiate/authorize/token/refresh/revoke, refresh families, reuse detection, clone protection, store principal |
| `subscription` | VaaS mirror, out-of-order protection, grace only when configured |
| `entitlement` | the seven-fact access model, version-keyed cache, `require_product` enforcement |
| `webhooks` | VaaS HMAC verification, replay window, dedupe ledger |
| `audit` | (existing) now records connect, approval, replay, reuse, clone, activation, config, download and disconnect events |

## 4. API endpoints (27 routes; inventory locked by a contract test)
`GET /merchants/me` · `GET /stores` · `GET /stores/{id}` · `POST /stores/{id}/disconnect` · `GET /stores/{id}/activation-checklist` ·
`GET|PATCH /stores/{id}/config` · `GET /stores/{id}/entitlements` · `GET /plugins/releases` · `GET /plugins/releases/latest` ·
`POST /plugins/download-token` · `GET /plugins/download/{token}` · `POST|GET /plugins/installations` · `POST /plugins/heartbeat` ·
`POST /plugins/activation` · `POST /plugins/deactivation` · `GET /plugins/update-check` · `POST /connect/initiate` ·
`GET|POST /connect/authorize` · `POST /connect/token` · `POST /connect/refresh` · `POST /connect/revoke` · `POST /webhooks/vaas` ·
plus `/health/live`, `/health/ready`, `/metrics`. The auth boundaries are in API_CONTRACTS §4, and the OpenAPI export is `docs/openapi.json`.

## 5. Database
Migration `0002` adds 14 tables, seeds the 3 products (all `implementation_status = pending`), and enables FORCE RLS with a
`tenant_isolation` policy on 12 tenant tables. Lifecycle CHECK constraints (for example, an authorised installation must
be bound to a merchant and store), partial unique indexes (one live store owner, one active credential per family) and
tenant-leading indexes are in place. Roles: `bsc` (owner, migrations) and `bsc_app` (runtime, no superuser, no BYPASSRLS).
Upgrade, downgrade to base, re-upgrade and `alembic check` all pass.

## 6. Plugin ZIP
- Source: `connectors/woocommerce/plugin/bigship-checkout/` (PHP 7.4+, 14 runtime files)
- Build: `python scripts/build_plugin_zip.py` → **`dist/bigship-checkout-v0.1.0.zip`** (22,391 bytes)
- SHA-256: `05e5d9443e8f3120255ca0408d980700563580582c1f6f16b0da5038164e93c0` (identical across rebuilds)
- Registered in the local release registry: channel `dev`, `production_ready = false`, Ed25519 key `local-dev-1`
- Downloaded through the protected flow (single-use token, checksum and signature verified), then uploaded and installed via WP Admin

## 7. Test results (actual)
| Suite | Result |
|---|---|
| Python unit | **97 passed** |
| Python security (HTTP hardening) | **6 passed** |
| Python contract | **4 passed** |
| Python integration (real PostgreSQL as `bsc_test_app` with RLS + real Redis) | **48 passed** |
| **Python total** | **155 passed, 0 failed, 0 skipped** (the baseline 92 still pass, adjusted only for the new head revision and route inventory) |
| PHP lint (`php -l`, all files) + PKCE RFC 7636 vector | pass |
| Real WordPress integration (`scripts/wp_integration_test.py`) | **39/39 steps passed** → `docs/phase2/wp_integration_results.json` |
| `ruff` | clean |

Security tests required by the brief:

| Area | Covered by |
|---|---|
| Cross-tenant access | `test_cross_tenant_access_is_not_found` |
| RLS with a non-superuser role | `test_rls.py` (3 tests) |
| Tenant context leakage through pooled connections | `test_rls_isolates_merchants_at_the_database_layer` (single-connection pool) |
| Code replay | `test_authorization_code_replay_revokes_issued_tokens` |
| PKCE failure | `test_pkce_failure_burns_the_code` |
| Invalid redirect destinations | 7 parameterised cases |
| Expired codes | `test_expired_authorization_code` |
| Concurrent code consumption | 8-way race: exactly 1 success |
| Refresh-token reuse | `test_refresh_rotation_and_reuse_detection` |
| Token revocation | `test_connector_revoke` + lifecycle |
| Unauthorised store reassignment | `test_unauthorized_store_reassignment_blocked` |
| Cloned installation credentials | `test_cloned_installation_cannot_take_over` |
| Unauthorised and expired downloads | `test_download_authorization` |
| Invalid artifact signatures | `test_release_signature_and_artifact_validation` |
| Subscription expiry | entitlement + lifecycle tests |
| Entitlement bypass attempts | `test_entitlement_enforcement_cannot_be_bypassed` |
| Configuration tampering | `test_configuration_tampering_rejected` (7 cases + 412 + 428 + connector 403) |
| Forged heartbeats | `test_forged_heartbeats_rejected` |
| Webhook replay | `test_vaas_webhook_signature_replay_and_ordering` |
| SSRF and URL injection | `test_store_url_validation_ssrf_and_injection` + Phase 1 SSRF unit tests |
| Production mock-provider restrictions | `test_mock_identity_provider_impossible_in_production_like_envs`, `test_mock_vaas_pages_mounted_only_in_local_test` |
| WordPress CSRF and permissions | real WP steps (nonce-less POST → 403; subscriber denied page and actions) |
| Backend outage | `test_redis_outage_fails_closed_with_checkout_fallback` + real WP orders with the API container stopped |

## 8. WordPress integration results (real, local)
Environment: WordPress **7.1.5**, WooCommerce **11.3.1**, PHP **8.2.36**, MariaDB 11.4, HPOS **on**, Docker Desktop on Windows 11.

1. Uninstall of the previous copy (real `uninstall.php`) revoked its connection.
2. MOCK VaaS purchase.
3. Protected download, with SHA-256 and Ed25519 verified.
4. Token reuse returned 410.
5. The download created no installation.
6. Upload and install through WP Admin.
7. Activation hook: the installation was registered as REGISTERED and unbound, with capabilities classic, blocks and HPOS detected.
8. Compatibility checks passed.
9. CSRF and permission refusals.
10. Connect → MOCK consent → approve → callback → server-side code exchange → sync → heartbeat → integration test → **ACTIVE** (≈2.5 s end to end).
11. No credentials in the HTML; credentials encrypted in `wp_options`.
12. Product cards correct.
13. The backend shows the store connected, the installation ACTIVE and healthy, and a heartbeat and audit trail persisted.
14. A MOCK purchase of CX Risk appeared after a sync, with **no reinstall**.
15. Real **Blocks** (Store API) and **Classic** orders with COD placed while connected.
16. With the **BigShip API container stopped**, both checkout types still completed and the admin degraded gracefully.
17. Deactivation → INACTIVE; reactivation → ACTIVE.
18. Disconnect → backend revoked all credential families and set DISCONNECTED; WordPress credentials removed.
19. Checkout works after disconnect.

Screenshots (Playwright, real browser) are in `docs/phase2/screenshots/`:
- plugins list
- disconnected wizard
- MOCK consent screen
- *connected without subscription → server refuses activation (TESTING)*
- connected **ACTIVE** after a mock purchase
- unchanged storefront checkout

## 9. Local benchmarks (NOT production checkout benchmarks)
Single uvicorn worker in Docker Desktop on Windows; runtime role with RLS; production rate limits left on. `docs/phase2/benchmark_results.json`.

| Path | p50 | p95 |
|---|---|---|
| Register installation | 6.5 ms | 6.8 ms |
| Connect initiate | 6.7 ms | 7.7 ms |
| Merchant authorise | 10.8 ms | 11.5 ms |
| **Token exchange** | 12.5 ms | 13.1 ms |
| Connect flow, API only (4 calls) | 36.4 ms | 37.8 ms |
| Token refresh (rotation) | 7.5 ms | 9.3 ms |
| Entitlements: cold 6.8 ms · warm cache | 4.1 ms | 15.9 ms |
| Entitlements: conditional (304) | 3.6 ms | 4.9 ms |
| Config sync (200) | 6.1 ms | 7.5 ms |
| Config sync (304) | 5.9 ms | 7.2 ms |
| Heartbeat | 7.8 ms | 8.8 ms |
| Heartbeat throughput | **186 req/s** (150/150 succeeded, 15 concurrent installations) | |
| Real WordPress connect flow (browser → WP → API → mock consent → WP callback → sync → heartbeat → activation) | ≈2.5 s, one run | |

Database observations:
- Each warm entitlements request costs about 2.9 database transactions in `pg_stat_database`. This includes pool pre-ping checks and is not decomposed further.
- A config 304 skips building the document, but each connector config fetch still writes `last_sync_at`. 304 and 200 therefore cost about the same. If poll volume grows, move that write to the heartbeat.
- The tables hold under 40 rows, so the planner chooses sequential scans even for primary-key lookups. **Index behaviour is not yet assessable**, and EXPLAIN must be re-run at realistic volumes in Phase 6.
- The RLS policy calls a STABLE SQL function per row. At scale, check that predicates stay index-friendly (the `(SELECT current_setting(...))` initplan pattern).

## 10. Completion criteria
| # | Criterion | Status |
|---|---|---|
| 1 | Baseline tests still pass | ✅ |
| 2 | New Phase 2 tests pass | ✅ |
| 3 | Migrations upgrade and downgrade | ✅ |
| 4 | Real PostgreSQL RLS isolation verified | ✅ (restricted role) |
| 5 | Merchant and store isolation verified | ✅ |
| 6 | Releases and protected downloads | ✅ |
| 7 | Authorisation and token rotation | ✅ |
| 8 | Subscription and entitlement enforcement | ✅ (mock VaaS source) |
| 9 | Configuration synchronisation | ✅ |
| 10 | Heartbeat and disconnect | ✅ |
| 11 | Real installable ZIP | ✅ |
| 12 | Installed in real local WordPress | ✅ |
| 13 | Plugin connects to the Python service | ✅ |
| 14 | Normal WooCommerce checkout functional | ✅ (Blocks + Classic, including BigShip outage) |
| 15 | Production and mock clearly separated | ✅ |
| 16 | Risks and blockers documented | ✅ (this report, SECURITY_MODEL §residual, REQUIREMENTS §7) |

**Incomplete or deferred:**
- The plugin-side WordPress updater hook (signature check before install) is deferred to Phase 7. Server-side update metadata and signatures are done and tested.
- The durable job worker and outbox are deferred to Phase 5 (D9 approved, with no consumer yet).
- Usage metering is deferred to Phase 3.
- Older WP/WC versions, HPOS off or compatibility mode, multisite and HTTPS stores were not tested.
- Merchant sub-user RBAC is pending (Q3).

## 11. Remaining blockers (external)
- **Q1–Q3**: real VaaS identity, consent hosting and subscription contracts.
- **Q10/N5**: release signing key custody.
- **Q11**: production KMS.
- **N1**: compatibility matrix for older WordPress and WooCommerce.
- **N6**: human release approval process.
- **Legal**: cross-merchant address and history sharing (kept disabled).

## 12. Production readiness
**Not production-ready.** The blockers are:
- mock VaaS
- no production KMS or signing custody
- HS256 locally (production config forces EdDSA, but no key infrastructure exists yet)
- no load tests at realistic volume
- the plugin updater path is not implemented
- the ZIP is a development pre-release (`production_ready = false`)

Nothing has been deployed.

## 13. Recommended Phase 3 scope (Address Fill)
1. `customer_identity`: phone identity (encrypted + blind index), OTP challenges (6+ digits, per-phone, store and IP limits, uniform responses), mock SMS sender (Q4), trusted sessions bound to (customer, store), revocation.
2. `consent` + address grants; `address_fill` vault CRUD, eligible retrieval (D7, D8), confirm, basic assistance.
3. Usage metering (`usage_records`) for OTP and retrieval, enforced through `require_product("ADDRESS_FILL")`. Set `ADDRESS_FILL.implementation_status = available` only when the module ships.
4. Connector: the first checkout hooks (Classic + Blocks) behind `BigShip_Checkout_Modules::is_active`, fail-open, plus the WP updater hook with signature verification.
5. Convert cross-module service calls to DTO interfaces before adding more modules.
