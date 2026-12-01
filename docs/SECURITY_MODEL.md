# Security Model

Status column: ✅ implemented and tested in Phase 1 · 🟡 foundation exists, wired in a later phase · ⏳ designed only.

## 1. Threat model (summary)

| Asset | Threats | Primary controls |
|---|---|---|
| Customer phone numbers and addresses | Enumeration via OTP, cross-store harvesting, log leakage, DB dump | Uniform OTP responses, address grants, redaction, envelope encryption, blind indexes |
| Store credentials | Theft from the WP database, replay, token reuse | Short-lived JWTs, refresh rotation with family revocation, revocation on disconnect |
| Connect flow | Code interception, CSRF, open redirect, store hijack | PKCE S256, state, single-use 60 s codes, same-origin redirect, one owner per domain per environment |
| Payment decisions | Shopper tampering in JS | Decision computed server-side and revalidated on order submission with a signed decision token |
| Plugin supply chain | Malicious update | Ed25519-signed releases, checksum verified by the connector before install, HTTPS-only download |
| Tenant data | Cross-merchant access | Principal-derived tenant context, RLS, `404` for foreign resources |
| Service | SSRF via store URLs, request floods, oversized bodies | URL safety guard, rate limits, body size limit |

## 2. Controls

| Control | Status | Where |
|---|---|---|
| HTTPS-only in production (config refuses `http` public base URLs; HSTS header) | ✅ | `core/config.py`, `core/middleware.py` |
| Security headers (`X-Content-Type-Options`, `Referrer-Policy`, `Cache-Control: no-store` on API responses, CSP `default-src 'none'` for JSON) | ✅ | `core/middleware.py` |
| Request size limit (Content-Length and streamed body) | ✅ | `core/middleware.py` |
| Request correlation IDs (validated, never reflected unescaped) | ✅ | `core/middleware.py` |
| Error responses without stack traces, provider details or echoed input | ✅ | `core/exceptions.py` |
| PII-safe JSON logging (key-based redaction plus phone and email masking) | ✅ | `core/logging.py` |
| Envelope encryption with KEK rotation and lazy re-wrap | ✅ | `core/encryption.py` |
| Blind indexes with versioned keys | ✅ | `core/encryption.py` |
| Keyed token hashing, constant-time compare, secure random tokens | ✅ | `core/security.py` |
| PKCE S256 verification (primitive and connect flow) | ✅ | `core/security.py`, `authentication/service.py` |
| Signed webhooks (HMAC-SHA256, timestamp tolerance, event-id dedupe) | ✅ | `core/security.py`, `webhooks/service.py` |
| Access JWT issue/verify + store authentication (site binding, deny-list) | ✅ | `core/security.py`, `authentication/dependencies.py` |
| Redis rate limiter (atomic fixed window) | ✅ | `core/rate_limit.py` |
| SSRF guard for outbound URLs (scheme, port, DNS resolution, private/reserved ranges) | ✅ | `shared/url_safety.py` |
| Untrusted identity header stripping | ✅ | `core/middleware.py` |
| Append-only audit log (DB trigger) | ✅ | migration `0001`, `modules/audit` |
| Production config guards (no local KEK, no dev OTP, no debug, strong secrets) | ✅ | `core/config.py` |
| Refresh token rotation and reuse detection (family revocation, installation SUSPENDED) | ✅ | `modules/authentication` |
| RBAC: only `owner`/`admin` roles may authorise stores; sub-users and operators pending (Q3) | 🟡 | `authentication/service.py` |
| Entitlement enforcement dependency (`require_product`) | ✅ | `modules/entitlement` |
| OTP abuse controls | ⏳ Phase 3 | `modules/customer_identity` |
| RLS policies on 12 tenant tables, verified with the non-superuser runtime role | ✅ | migration `0002`, `tests/integration/test_rls.py` |

### Phase 2 controls (2026-11-26)

| Control | Status | Evidence |
|---|---|---|
| PKCE S256 + state + single-use 60 s codes, atomic consumption | ✅ | `test_phase2_security.py`: replay, PKCE failure, expiry, 8-way race |
| Code replay revokes the tokens issued from it | ✅ | replay test |
| Fixed same-origin redirect URI (no open redirect) | ✅ | 7 malicious redirect cases |
| One live owner per site and environment (no reassignment) | ✅ | partial unique index + 409 test |
| Clone protection: site-bound tokens (`X-BigShip-Site`), site-checked refresh, UID/site binding; plugin regenerates its UID on site change | ✅ | clone test + plugin `detect_site_change` |
| Immediate revocation via Redis deny-list; **fail closed** when Redis is down (`503`, `fallback: true`) | ✅ | revoke + outage tests |
| Ed25519-signed releases, SHA-256, single-use 5-minute download tokens, private artifact store | ✅ | download and signature tests; real WP download |
| Server-only entitlement decisions; configuration cannot grant a licence; connector cannot PATCH config | ✅ | entitlement-bypass and config-tampering tests |
| Strict PII-free heartbeat schema (unknown fields and free-text errors rejected) | ✅ | forged-heartbeat test |
| VaaS webhooks: HMAC, ±300 s window, event-id dedupe, version ordering | ✅ | webhook test |
| Mock identity and mock VaaS impossible in staging/production (config validation + runtime refusal + route not mounted) | ✅ | unit and contract tests |
| WordPress: `manage_woocommerce` + per-action nonces; OAuth callback protected by single-use state bound to the user | ✅ | real WP test: CSRF 403, subscriber denied |
| WordPress: credentials libsodium-encrypted (salt-derived key), autoload off, never rendered | ✅ | real WP test checks HTML and `wp_options` |
| WordPress: no checkout or payment hooks registered in Phase 2 (`checkout_unaffected` check) | ✅ | integration checklist; real orders placed |

**Residual risks (Phase 2).**
1. A stolen copy of a store's credentials plus a forged site header works until revoked. The site binding stops honest clones, not an attacker who holds the credentials.
2. HS256 is still used locally. Production must use EdDSA (enforced by config).
3. `system_context` is a powerful bypass. Every use is named (`grep system_context`) and must be reviewed in each phase.
4. Mock VaaS consent accepts a typed merchant reference, which is development only (REQUIREMENTS N4).

## 3. Tokens

| Token | Format | Lifetime | Storage on our side |
|---|---|---|---|
| Store access token | JWT; `typ=at+jwt`; alg from config (`EdDSA` recommended in production, `HS256` allowed only outside production) | 15 min | Not stored. `jti` is stored only on revocation (Redis deny-list until exp) |
| Store refresh token | 256-bit random, base64url, `bscr_` prefix | 90 days sliding; rotated on every use | HMAC-SHA256(pepper) only |
| Authorisation code | 256-bit random | 60 s, single use | Redis, key = HMAC(code); consumed with `GETDEL` |
| Customer trusted session | 256-bit random, `bscs_` prefix | Default 30 days, platform maximum configurable, idle timeout | HMAC only |
| OTP | 6 digits, CSPRNG | 5 min; at most 5 attempts per challenge | HMAC(pepper, challenge_id ‖ code) in Redis |
| Download token | 256-bit random | 5 min, single use | HMAC only |
| Decision token | JWT, `typ=decision+jwt`, bound to store, cart_hash, allowed methods | 15 min | Hash in `policy_decisions` |

Prefixes (`bscr_`, `bscs_`) let secret scanners detect leaked tokens.

## 4. Encryption at rest

```
token = "bscenc1" . kek_id . b64url(wrapped_dek) . b64url(nonce) . b64url(ciphertext‖tag)
wrapped_dek = KEK_wrap(kek_id, dek, aad = "bsc-dek|" + kek_id)
ciphertext  = AES-256-GCM(dek, nonce(96-bit random), plaintext, aad = context)
```

- `context` binds a ciphertext to where it lives (for example `customer_addresses.line1_enc|<row id>`). A ciphertext copied into
  another row or column fails authentication.
- **Rotation.** Add a new KEK version, mark it active, and keep the old versions as *decrypt-only*. New writes use the new version.
  `EnvelopeCipher.needs_rewrap()` and `rewrap()` change only the wrapped DEK, so the data is not re-encrypted. A background job can
  walk tables lazily. A KEK may be retired only after a scan shows zero tokens that reference it.
- `LocalKeyProvider` reads base64 KEKs from `BSC_LOCAL_KEKS` and is **refused when `BSC_ENVIRONMENT=production`**.
  `KmsKeyProvider` adapts any client with `encrypt(key_id, plaintext, context)` and `decrypt(...)`, so AWS KMS, GCP KMS or Vault Transit can be
  plugged in without changing callers (Q11).
- Blind index: `bidx1:<key_version>:<hex(HMAC-SHA256(index_key[v], purpose ‖ 0x00 ‖ normalised_value))>`. Lookups compute
  candidates for every live index-key version, so rotation of the index key is possible.

## 5. Rate limits (initial values, configurable)

| Key | Limit |
|---|---|
| OTP send per phone (bidx) | 1 per 30 s, 5 per hour, 10 per day |
| OTP verify per challenge | 5 attempts, then the challenge is burned |
| OTP send per store | 300 per minute (protects merchants' SMS spend) |
| OTP send per shopper IP (store-asserted) | 10 per hour |
| `/plugins/installations`, `/connect/initiate` per IP | 20 per minute |
| `/connect/token` per installation | 10 per minute |
| Authenticated store calls | 600 per minute per store (Kong also enforces a coarse limit) |

## 6. Webhooks

Inbound signature header: `X-BSC-Signature: t=<unix>,v1=<hex>`, where `v1 = HMAC-SHA256(secret, "{t}.{raw_body}")`.
Several `v1=` values are accepted during secret rotation. Requests outside ±300 s are rejected, and an event id seen
within 24 h is acknowledged as a duplicate without being reprocessed. The WooCommerce channel uses its native `X-WC-Webhook-Signature`
(base64 HMAC-SHA256 of the body), which carries no timestamp. There, replay is mitigated by the dedupe key `X-WC-Webhook-Delivery-ID`
and payload idempotency.

## 7. Logging rules

- Never log: OTPs, tokens, secrets, `Authorization` headers, phone numbers, emails, address lines, names, or raw request bodies.
- The redaction filter scrubs keys that match `password|secret|token|otp|code|authorization|cookie|phone|mobile|email|address|line1|line2|landmark|name`
  at any depth, and masks Indian mobile numbers and email patterns inside message strings. It is defence in depth: call sites
  must still not pass PII.
- IP addresses are stored only as keyed hashes in audit logs.

## 8. Known gaps and risks (tracked)

1. Refresh tokens stored in the WordPress database are only as safe as that database. Mitigations: short access-token
   lifetime, reuse detection, disconnect-revokes-all, and the connector encrypts the token with a key derived from `AUTH_KEY`/`SECURE_AUTH_SALT`
   (limited protection, documented honestly).
2. The shopper IP that the connector asserts cannot be verified. Per-phone and per-store limits must therefore hold on their own.
3. HS256 JWTs share a secret between issuer and verifier. Production must use EdDSA so the gateway can verify with a
   public key (JWKS endpoint in Phase 2).
4. Local Compose uses a PostgreSQL superuser, so RLS cannot be tested there until role separation is added (Phase 2).

## 9. Phase 3 controls (2026-11-30)

| Control | Status | Evidence |
|---|---|---|
| OTP abuse controls: cooldown 30 s, per phone 5/h and 10/day, per store 300/min, per checkout 5/10 min, per shopper IP 10/h; 5 attempts then burned; Redis down => fail closed | ✅ | `test_phase3_identity.py` |
| OTP stored as `HMAC(pepper, challenge_id:code)` only; atomic single consumption; bound to store + checkout session; uniform send response | ✅ | same (6-way concurrency test) |
| Customer identity merchant-scoped; phone encrypted; blind-index purpose includes merchant id; RLS on all 10 new tables | ✅ | ADR-010; RLS tests with the runtime role |
| Trusted sessions: store-bound, ≤ 30 days, rotation without extension, reuse => family revoked, fixation defence, step-up re-auth for vault edits | ✅ | ADR-012; session tests |
| Address vault: per-field envelope encryption with row-bound AAD; masked listing; IDOR-safe 404; CHECK-enforced erasure | ✅ | `test_phase3_address_fill.py` |
| Consent: purpose-specific, versioned, revocable; revocation erases ungranted addresses | ✅ | consent tests; E2E "forget" |
| Usage: idempotent ledger; atomic quota upsert; quota only from subscriptions | ✅ | `test_phase3_usage.py` |
| Key rotation: KEK re-wrap job (skips and reports undecryptable tokens), blind-index lazy upgrade | ✅ | rotation test |
| WordPress: BigShip session only in an encrypted HttpOnly SameSite=Lax cookie; CSRF token bound to an HttpOnly checkout cookie + Origin check; `textContent`-only UI; fail-open order hooks; circuit breaker | ✅ | `scripts/wp_address_fill_e2e.py` (36/36) |
| Mock OTP provider and dev inbox impossible outside local/test | ✅ | config + contract tests |
| `Address_Subscription_api` adapter disabled unless external-AI egress is explicitly approved (Q9) | ✅ | config tests; ADDRESS_VAULT_SECURITY §6 |

## 10. Phase 4 controls (2026-12-01)

| Control | Status | Evidence |
|---|---|---|
| Every external provider disabled: a call needs the AI-specific switch (rejected outside local/test), DPA approval, production approval, the declared capability and a closed breaker; hard timeout, strict response validation, failure classes, privacy-safe logs | ✅ | `test_phase4_providers.py` |
| Deterministic validation works with no external service; missing postal reference is "unavailable", never "invalid PIN"; synthetic fixture ignored in staging/production | ✅ | `test_phase4_assessments.py`, `test_phase4_engine.py` |
| Assessment snapshot and review notes envelope-encrypted with row-bound context; reasons, suggestion metadata, audit metadata and analytics are PII-free; retention purge; KEK re-wrap covers both columns | ✅ | `test_phase4_assessments.py`, `test_phase4_analytics.py` (leak tests) |
| Forced RLS on 4 new tenant tables; store-belongs-to-merchant trigger holds under the bypass; append-only review history trigger; scoring rules read-only | ✅ | `test_rls.py`, `test_phase4_assessments.py` |
| Cross-merchant and cross-store access is `404`; analytics cannot be filtered to another merchant's store | ✅ | `test_phase4_api.py`, `test_phase4_analytics.py` |
| Review override only for merchant owner/admin with a reason; store credentials and staff get 403; review concurrency (`412`) and idempotency | ✅ | `test_phase4_assessments.py`, `test_phase4_api.py` |
| Advisory by design: nothing blocks checkout or edits an order; `block_checkout_on_low_quality` is pinned `false`; AI never hooks checkout validation; `request_improvement` never claims delivery | ✅ | contract tests; `wp_address_intelligence_e2e.py` |
| WordPress: per-checkout HttpOnly cookie + CSRF token + Origin check on the checkout proxy; order-screen actions need `edit_shop_orders` and a per-action nonce; `textContent`-only UI; no credential or customer data in page JS | see PHASE_4_REPORT | `wp_address_intelligence_e2e.py` |

Residual risks (Phase 4) are listed in PHASE_4_REPORT. The main ones: rule weights are uncalibrated; the official PIN dataset (Q8) and an approved
provider (Q9) do not exist; the per-IP OTP limit and shared checkout IPs are unchanged from Phase 3.

Residual risks for Phase 3 are in PHASE_3_REPORT §10:
- **F4**: shoppers behind a shared NAT share the per-IP OTP limit.
- **F8**: a stolen session cookie works at that store until it is revoked or expires.

Item 4 of §8 above has been resolved since Phase 2: local Compose uses the restricted runtime role.
