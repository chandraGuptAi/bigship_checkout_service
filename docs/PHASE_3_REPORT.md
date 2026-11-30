# Phase 3 Report: Address Fill

Date: 2026-11-30. Environment: Windows 11, Python 3.12.7, Docker Desktop (PostgreSQL 16, Redis 7), WordPress 7.1.5,
WooCommerce 11.3.1, PHP 8.2 (Apache), Chromium (Playwright 1.65).

> **Status: complete for local development. Not production-ready** (§12).
>
> **Mocked:**
> - **OTP provider**: development mock with a dev-only inbox.
> - **VaaS merchant login and subscriptions**: unchanged from Phase 2.
>
> **Real:** everything else in this report:
> - PostgreSQL with RLS under the restricted runtime role, and Redis.
> - The WordPress install and the v0.1.0 → v0.2.0 upgrade.
> - PHP, Chromium running the widget, and WooCommerce orders.

## 1. Baseline verification (before any change)

These results were run fresh. They were not copied from the Phase 2 report.

| Check | Result |
|---|---|
| Python suite | **155 passed**, 0 failed, matching the Phase 2 baseline |
| WordPress integration suite | **39/39 steps** |
| `ruff` | clean |
| Migrations | head `0002` |
| Docker health | `/health/ready` → ready |
| Existing data | intact: 20 merchants, 36 stores |

**One regression was found and fixed.** It was environmental, not in the code. After a reboot, Windows (WinNAT) had
reserved host port 55432, so the local Compose stack could not start. The local host ports moved to **45432**
(PostgreSQL) and **46379** (Redis). Both are below the Windows dynamic range, and `BSC_LOCAL_PG_HOST_PORT` /
`BSC_LOCAL_REDIS_HOST_PORT` override them. Only the host:port in `.env` changed. No database was reset, no key was
regenerated and no volume was removed. Separately, another project (`tkt`) briefly held 56379 and then moved itself.

**Git baseline:** commit `c8c85cf` holds Phases 0–2.
- All 171 files were inspected before committing.
- `.env`, keys, ZIPs, `var/`, `dist/` and Playwright browsers are git-ignored.
- A scan of the committed files for private keys, cloud and GitHub tokens, JWTs, credential URLs and, specifically, the
  13 real secret values from both local `.env` files found **no leak**.
- `.gitattributes` (LF) was added afterwards, so shell scripts mounted into containers stay LF.

Phase 3 commits: `c04f7a9` (3A–3C), `f6cfee7` (3D–3E), `89e54c1` (3F), and the 3G–3H commit that contains this report. Nothing was pushed.

## 2. Architecture changes

| ADR | Decision |
|---|---|
| ADR-010 | Customer identity is **merchant-scoped** while D8 keeps cross-merchant sharing disabled. All eight customer tables carry `merchant_id` with forced RLS, and the phone blind-index purpose includes the merchant id. Cross-merchant discovery is impossible in the app, in the database, and in a database dump |
| ADR-011 | OTP challenges live in **PostgreSQL**: atomic `UPDATE … RETURNING`, and failed attempts are committed. Redis holds rate limits only and fails closed |
| ADR-012 | Trusted sessions rotate inside a fixed family lifetime (≤ 30 days). A rotated token reused after 60 s revokes the family. A login always replaces the browser's session, which defends against fixation |

The module dependency direction is `address_fill → consent → customer_identity → authentication/store`.
`authentication` calls `customer_identity.sessions` so that a store disconnect revokes customer sessions. That call is
recorded in MODULE_BOUNDARIES. Customer-data maintenance (re-wrap and retention) lives in `app/workers/customer_data.py`, using named `system_context`.

## 3. Database changes

| Migration | Tables (all merchant-scoped, forced RLS policy `tenant_isolation`) | Notes |
|---|---|---|
| `0003_customer_identity` | `customers`, `customer_identities`, `otp_challenges`, `trusted_sessions` | Unique `(merchant_id, kind, value_bidx)`. One active token per session family (partial unique). `reauth_needs_session`, `attempts_bounded` CHECKs |
| `0004_consent_and_address_vault` | `customer_consents`, `address_grants`, `customer_addresses`, `address_confirmations` | One active consent per (customer, store, purpose). One active grant per (address, store). Dedupe and one-default partial uniques. CHECK `active_is_complete` and CHECK **`deleted_is_erased`**, which makes a deleted row with data impossible |
| `0005_usage_metering` | `usage_records`, `usage_counters` | Unique `(merchant_id, idempotency_key)`. Composite PK counter. Sets **ADDRESS_FILL `implementation_status = available`** (the other two products stay `pending`) and bumps every store's `config_version` (ADR-007) |

Upgrade, downgrade to base, re-upgrade and `alembic check` (no drift) were verified in tests. The dev database was migrated to
`0005` through the Compose `migrate` container, and its data was intact afterwards (21 merchants, 37 stores). Cross-module
foreign keys point only to `merchants`/`stores`. `customer_id` and `address_id` are bare UUIDs (ADR-001 rule 4).

## 4. Implemented endpoints (19 new; inventory guarded by `tests/contract/test_openapi.py`; 46 operations in total)

| Group | Endpoints |
|---|---|
| Customer authentication (store + `ADDRESS_FILL`) | `POST /customers/otp/send`, `POST /customers/otp/verify`, `GET /customers/session`, `POST /customers/session/refresh`, `POST /customers/session/revoke` |
| Merchant | `POST /stores/{id}/customer-sessions/revoke`, `GET /usage` |
| Address Fill (store + customer + `ADDRESS_FILL`) | `GET /address-fill/addresses`, `POST /address-fill/addresses`, `POST /address-fill/addresses/{id}/select`, `PATCH /address-fill/addresses/{id}`, `DELETE /address-fill/addresses/{id}`, `POST /address-fill/addresses/{id}/default` |
| Address Fill (store) | `POST /address-fill/assist`, `POST /address-fill/confirm` (customer optional) |
| Consent (store + customer) | `POST /consents`, `GET /consents`, `DELETE /consents/{id}` |
| Usage (merchant or own store) | `GET /stores/{id}/usage` |
| Development only (not in OpenAPI; local/test only) | `GET /dev/mock-otp/inbox` |

Details: CUSTOMER_AUTHENTICATION.md, ADDRESS_VAULT_SECURITY.md, CONSENT_MANAGEMENT.md, USAGE_METERING.md, `docs/openapi.json`.

## 5. Sub-phase summary

| Sub-phase | Delivered |
|---|---|
| 3A Customer identity | E.164 normalisation (India-only OTP by config), envelope-encrypted phone, merchant-keyed blind index with lazy key-version upgrade, race-safe find-or-create, DTO interfaces (`customer_identity/interfaces.py`, `configuration/interfaces.py`, `consent/interfaces.py`, `address_fill/interfaces.py`) |
| 3B OTP | 6-digit CSPRNG, keyed hash only, 300 s TTL, 5 attempts, 30 s cooldown with supersede, per phone (5/h, 10/day), per store (300/min), per checkout (5/10 min), per shopper IP (10/h); atomic consumption; store and checkout binding; `OtpSender` port + mock provider; uniform responses |
| 3C Trusted sessions | Store-bound, ≤ 30 days (config, PATCH and code all enforce it), merchant-configurable shorter or "checkout only" (2 h), rotation without extension, reuse detection, logout, merchant revoke-all, revocation on disconnect, fixation defence, step-up re-authentication to the phone on file |
| 3D Consent + vault | Versioned `address_save` consent per (customer, store), per-store grants, per-field encryption with row-bound AAD, dedupe, default, limit (10), erasure on delete or revocation, retention purge, KEK and blind-index rotation with re-wrap job |
| 3E Address Fill APIs | Recognition, masked eligible list, select (reveal), save/edit/delete/default, deterministic basic assistance (whitespace, PIN, state aliases → WooCommerce codes, soft PIN-zone/state check, required fields), confirm with manual fallback, entitlement and merchant toggles, `Address_Subscription_api` adapter (disabled, §10) |
| 3F Usage metering | Idempotent ledger, atomic quota upsert (quota only from the subscription, hard stop, **no prices**), four metrics, merchant and store aggregation, counter-drift check |
| 3G WooCommerce | Same plugin, v0.2.0: Classic and Blocks implemented separately, server-to-server proxy, encrypted HttpOnly session cookie, CSRF token bound to the checkout cookie, gating, circuit breaker, unticked consent checkbox, fail-open order hooks, HPOS-safe PII-free order meta |
| 3H Release + verification | Reproducible signed ZIP, v0.1.0 preserved, install and upgrade in real WordPress, 36-step browser E2E, Phase 2 suite rerun on v0.2.0, local benchmarks |

## 6. Plugin artifact

| Field | v0.2.0 (new) | v0.1.0 (preserved) |
|---|---|---|
| File | `dist/bigship-checkout-v0.2.0.zip` | `dist/bigship-checkout-v0.1.0.zip` |
| Size / entries | 34 614 bytes / 17 files | 22 391 bytes |
| SHA-256 | `00c5bb834a96c81ef7f0310e84289801d8e2c7bc07532e713666757130254bd1` | `05e5d9443e8f3120255ca0408d980700563580582c1f6f16b0da5038164e93c0` (unchanged) |
| Reproducible | Built twice: identical SHA-256 | — |
| Signature | Ed25519, key `local-dev-1` (public `Kupw8eDHwPnYeQaqIeUtuCeFgiJ/+0+/uy60Z4VMleY=`), **development key** | same key |
| Registry | `plugin_releases`: channel `dev`, `published`, **`production_ready = false`** | same |
| Compatibility | PHP lint clean on **7.4 and 8.2** (14/14 files); PKCE RFC 7636 vector passes | — |

## 7. Test results (actual, 2026-11-30)

| Suite | Result |
|---|---|
| Python unit | **124 passed** |
| Python security | **6 passed** |
| Python contract | **4 passed** (route inventory now 46 operations) |
| Python integration (real PostgreSQL as restricted `bsc_test_app` with RLS, real Redis) | **93 passed** (45 new Phase 3: identity 22, address fill 17, usage 6) |
| **Python total** | **227 passed, 0 failed, 0 skipped** (baseline 155: all still pass. Three Phase 2 assertions were updated because ADDRESS_FILL is now implemented, see below) |
| WordPress Phase 2 suite on v0.2.0 | **39/39** (`docs/phase2/wp_integration_results.json`) |
| WordPress Phase 3 Address Fill E2E (Chromium) | **36/36** (`docs/phase3/wp_address_fill_results.json`) |
| `ruff` | clean |
| PHP lint | 14/14 files on 7.4 and 8.2 |

Updated Phase 2 assertions (intent preserved):
- `test_phase2_lifecycle`: ADDRESS_FILL is `implementation_ready` and becomes operational only after the merchant enables it (`disabled_by_merchant` before).
- `test_entitlement_enforcement_cannot_be_bypassed`: "implementation pending is never operational" is now asserted on CX Risk, and Address Fill is asserted operational.
- `test_config`: the default > max case uses values inside the new 30-day cap.
- The WordPress Phase 2 script expects the downloaded version's product-card text.

### Security requirements → evidence

| Requirement | Evidence |
|---|---|
| Cross-tenant access | `test_cross_merchant_isolation`, `test_phone_is_encrypted_and_blind_indexed_per_merchant`, `test_customer_tables_have_forced_rls_and_isolate_merchants` (runtime role, no context → 0 rows), usage 404 for another merchant |
| Cross-customer access / IDOR | `test_other_customer_cannot_touch_an_address_idor` (select, patch, delete, default, confirm → 404, same as a random id); E2E "different verified phone sees none" |
| Cross-store (OTP alone never unlocks addresses) | `test_phone_verification_alone_never_unlocks_addresses_at_another_store`, `test_session_lifetime_is_capped_and_store_bound` |
| OTP brute force | `test_wrong_codes_burn_the_challenge_after_max_attempts`, `test_rate_limits_per_phone_and_per_checkout`, `test_resend_cooldown_and_supersede` |
| OTP replay / atomic consumption | `test_otp_replay_and_concurrent_consumption` (6 concurrent: exactly 1 success) |
| Store and checkout binding | `test_challenge_bound_to_checkout_session_and_store` |
| Enumeration | `test_send_response_is_identical_for_known_and_unknown_numbers` |
| Session fixation | `test_session_fixation_defence` (forged token unknown; planted session revoked on login) |
| Session theft / reuse | `test_refresh_rotates_without_extending_and_detects_reuse` |
| Re-authentication | `test_reauthentication_step_up_goes_to_the_phone_on_file`, `test_edit_and_delete_require_fresh_otp` |
| CSRF | E2E: missing or forged token → 403; valid token from a foreign `Origin` → 403 |
| XSS | `test_markup_is_stored_as_text_and_returned_as_json_only` (JSON + nosniff; label charset); plugin uses `textContent`, `.value` and the data store only |
| Entitlement bypass | `test_entitlement_required_for_customer_routes`, `test_subscription_expiry_stops_address_fill`, Phase 2 bypass test; E2E expiry |
| Quota bypass | `test_quota_is_atomic_under_concurrency` (20 parallel vs quota 5 → exactly 5), `test_otp_quota_is_enforced_before_delivery` (no SMS when exhausted) |
| Credential leakage | `test_otp_value_never_in_responses_logs_or_database`, `test_save_list_select_and_encryption_at_rest`, `test_dev_inbox_is_keyed_by_hash_not_phone`; E2E: no BigShip token in page or JS config, HttpOnly cookies invisible to `document.cookie` |
| Redis outage | `test_redis_outage_fails_closed_with_fallback`; Phase 2 store-auth fail-closed test still passes |
| Provider failure | `test_provider_failure_falls_back_and_is_not_counted` |
| Encryption key rotation | `test_kek_and_blind_index_rotation` (old data readable, re-wrap to `kek-2`, blind-index v2 upgrade, customer still recognised) |
| Consent revocation and erasure | `test_consent_revocation_erases_addresses`, `test_consent_versioning`; E2E "Forget my saved addresses" |
| Backend outage (WordPress) | E2E: Blocks and Classic orders complete with the API container stopped; circuit breaker set |
| Mock separation | `test_mock_otp_provider_refused_outside_local_and_test`, dev inbox mounted only in local/test |

## 8. WordPress end-to-end results (real, local; screenshots in `docs/phase3/screenshots/`)

36 steps, all passed (run `2026-11-30T06:14:31Z`):

1. **Upgrade.** v0.1.0 was installed, connected and ACTIVE, then upgraded to v0.2.0 through WP Admin ("replace current"). The
   connection survived and the backend saw `0.2.0 / ACTIVE`.
2. **Enable.** The merchant enabled Address Fill server-side. The admin page showed "Available + Active on checkout"; Address
   Intelligence was still "Implementation pending". The activation checklist still passed.
3. **Blocks, new customer.** Widget rendered with no tokens in the page. OTP via the mock inbox. HttpOnly cookies. Unticked
   consent. Manual address, then a real order with meta `manual+saved`. The backend shows the address encrypted and the consent recorded.
4. **Blocks, returning customer.** The trusted session was recognised without OTP. Masked list, then the form autofilled via
   `wc/store/cart`, then a real order with meta `saved` and the billing address matching.
5. **Classic.** OTP at the same store. The form autofilled (country, state select, text fields). The shopper edited the address and
   saved it, giving a real order with meta `edited+saved` and a second saved address.
6. **Security and data control.** CSRF rejections. A different phone sees nothing. "Forget my saved addresses" erased both
   addresses (wiped tombstones). Usage was metered for all four metrics.
7. **Fallbacks.** Subscription expired: no widget, and a normal order completed. API stopped: widget fallback message, and Blocks
   and Classic orders completed; circuit breaker set.

Screenshots: `01-blocks-phone.png`, `01-blocks-otp.png`, `02-blocks-saved-addresses.png`,
`03-blocks-autofilled.png`, `04-classic-phone.png`, `04-classic-otp.png`, `05-classic-autofilled.png`,
`06-blocks-backend-down-fallback.png`.

## 9. Local benchmarks (NOT production checkout benchmarks)

`scripts/benchmark_phase3.py --n 60 --wp` → `docs/phase3/benchmark_results.json`. Setup: single uvicorn worker, local
Docker, production rate limits on, mock OTP provider (no SMS time), real HTTP.

| Path | p50 ms | p95 ms | max ms |
|---|---|---|---|
| API `otp/send` (n=60) | 10.5 | 13.7 | 20.5 |
| API `otp/verify` | 12.4 | 17.0 | 19.9 |
| API `customers/session` | 3.7 | 6.3 | 17.6 |
| API list addresses | 5.5 | 7.3 | 21.7 |
| API select (reveal + usage record) | 9.9 | 12.7 | 32.3 |
| API save (dedupe path) | 8.1 | 12.6 | 24.7 |
| API assist | 4.0 | 7.7 | 15.1 |
| API confirm | 9.5 | 12.4 | 33.5 |
| WordPress proxy list addresses (browser → PHP → API, n=40) | 44.9 | 80.3 | 125.5 |
| WordPress proxy otp/send, otp/verify (n=1 each) | 63.5 | — | — |

After the API run, usage showed exactly 60 for each of the four metrics, which confirms the metering is exact. The WordPress
`select` path was not sampled, because the benchmark's fresh phone had no saved address (the E2E covers it functionally). For the
WordPress section, the local per-shopper-IP OTP counters were cleared first. All test traffic shares the Docker gateway IP, so the
10/hour limit, working as designed, had blocked it.

## 10. Security findings

| # | Finding | Action |
|---|---|---|
| F1 | `Address_Subscription_api` (inspected read-only) has **no PIN-lookup endpoint**. Its `/verify` needs a **seller's BigShip token** and forwards address text to **Gemini, Ola Maps and Photon**, with no per-request opt-out | The adapter is built but **disabled by default**. Config refuses it unless `BSC_ADDRESS_PROVIDER_EXTERNAL_AI_APPROVED=true` is set. Basic assistance is local and deterministic. New item N7 |
| F2 | The re-wrap job aborted on the first undecryptable token (found in the rotation test) | It now counts and skips such tokens, reports them and supports a per-merchant staged run. An old KEK can be retired only at zero |
| F3 | Security effects inside a failing request would be rolled back (family revocation on reuse, counted OTP attempts) | Committed before the error response (ADR-006 pattern), and tested |
| F4 | The store-asserted shopper IP cannot be verified, and shoppers behind a shared NAT share the 10/hour limit (observed locally) | Kept as a secondary limit. The per-phone, per-store and per-checkout limits hold on their own. Production tuning is needed (§12) |
| F5 | WooCommerce's own Store API `Cart-Token` (a JWT) appears in checkout HTML | Not ours. The E2E leak check decodes every JWT in the page and fails only on BigShip-issued ones |
| F6 | Per-checkout state uses WordPress transients (`bsaf_*`, 2 h, no PII) | Expired transients are purged lazily by WordPress, and uninstall removes them. Object-cache sites keep them in cache |
| F7 | The mock OTP dev inbox exposes codes to anyone who can reach a local API | Mounted only in local/test with the mock provider (tested). Never expose a local API |
| F8 | A stolen `bigship_af` cookie (HttpOnly, encrypted) can be replayed at the same store until expiry | Residual. Mitigated by logout, merchant revoke-all, disconnect revocation, rotation, and fresh-OTP for vault edits |
| F9 | The OTP hash comparison in SQL is not constant-time | No practical oracle exists (keyed HMAC outputs). Documented |

## 11. Deferred functionality

- **Real OTP/SMS provider** (Q4). Only the mock exists. With `BSC_OTP_PROVIDER=disabled`, staging and production answer `503 fallback`.
- **Cross-store address reuse within a merchant** (`cross_store_address_reuse` consent). Pinned off (D8), not implemented.
- **Customer-wide "delete all my data"** (DPDP erasure across stores, N9). Per-address delete and consent revocation exist.
- **Edit-in-place from checkout.** An edited saved address is saved as a new entry. Vault PATCH exists with step-up, but the
  widget does not offer it yet.
- **Provider-backed assistance** (adapter disabled, F1/N7). PIN-directory lookup is Phase 4 (Q8).
- **Usage**: billing period alignment, overage rules and export to VaaS (Q12). Counters are not partitioned (Phase 6).
- **Plugin-side updater** with signature check before install (Phase 7). The upgrade was done manually via WP Admin.
- **Compatibility matrix** (N1): older WP/WC, HPOS off, multisite, HTTPS, page-cache plugins, other themes and gateways.
- **Merchant UI** for revoking all customer sessions (the API exists).

## 12. Remaining blockers and production readiness

**Not production-ready.** The blockers:

| Blocker | Ref |
|---|---|
| Mock VaaS identity, consent hosting and subscriptions | Q1–Q3 |
| No SMS provider, DLT templates or sender id | Q4 |
| No production KMS. The local KEK provider is refused in production | Q11 |
| Release signing key custody (development Ed25519 key) | Q10/N5 |
| Legal: consent notice wording (N8), retention periods (Q13), cross-merchant sharing (kept disabled) | Legal |
| `Address_Subscription_api` integration contract: service credential, no-AI mode or DPA | N7/Q9 |
| No load tests at realistic volume. The benchmarks above are local and single-worker | Phase 6 |
| Compatibility matrix and human release approval | N1, N6 |

Nothing was deployed, Kong was not modified, `Address_Subscription_api` was not modified, and no Phase 4 or CX Risk
work was started.
