# Customer Authentication (Address Fill, Phase 3A–3C)

How a shopper proves control of a phone number at one store and gets a trusted session there. Decisions:
ARCHITECTURE ADR-010 to ADR-012. Tests: `tests/integration/test_phase3_identity.py`.

> **Mocked:** the OTP provider. `BSC_OTP_PROVIDER=mock` sends nothing. It keeps the latest code per phone in a
> Redis dev inbox for the OTP lifetime, readable at `/dev/mock-otp/inbox`, which is mounted only in local/test.
> Configuration refuses the mock in staging and production. The real SMS provider (DLT templates, sender id,
> cost owner) is open question **Q4**. With `BSC_OTP_PROVIDER=disabled`, OTP send answers `503` with
> `fallback: true` and checkout continues normally.

## 1. Flow

```
Shopper browser ──► WordPress (store domain, first-party) ──► BigShip Checkout Service
  phone            POST /customers/otp/send   {phone, checkout_session}            → 202 {challenge_id, …}
  code             POST /customers/otp/verify {challenge_id, code, checkout_session} → {session_token, expires_at}
                   (WordPress keeps session_token server-side, in an encrypted HttpOnly cookie; never in JS)
  later visits     X-BigShip-Customer-Session: <token> on every Address Fill call
```

Every call carries the store's access JWT (`Authorization`, `X-BigShip-Site`). Every route also requires an
operational `ADDRESS_FILL` entitlement (`require_product`).

## 2. Identity

| Item | Rule |
|---|---|
| Normalisation | E.164. Indian mobiles: 10 digits starting 6–9, accepted as `98…`, `098…`, `9198…`, `+91 98…-…`, `0091…`, full-width digits. Other country codes only if listed in `BSC_OTP_ALLOWED_COUNTRY_CODES` (default `91`) |
| Storage | `customer_identities.value_enc`: envelope-encrypted (AES-256-GCM, context bound to the row) |
| Lookup | `value_bidx = HMAC(index_key[v], "customer-phone|<merchant_id>" ‖ 0x00 ‖ e164)`. Lookups try every live key version and upgrade old ones in place |
| Scope | Per merchant (ADR-010). Unique `(merchant_id, kind, value_bidx)`. RLS on all customer tables |
| Creation | Only after a successful OTP verification. Concurrent first logins converge on one customer (savepoint + unique index) |
| Errors | Never echo the submitted number. Issues are `invalid_format`, `not_a_mobile_number` and `country_not_supported` |

## 3. OTP

| Property | Value / mechanism |
|---|---|
| Code | CSPRNG, `BSC_OTP_LENGTH` digits (minimum 6, D5) |
| Stored | `HMAC(pepper, "otp" ‖ challenge_id ":" code)` only. The phone is stored encrypted in the challenge |
| Lifetime | `BSC_OTP_TTL_S` (300 s) |
| Attempts | `BSC_OTP_MAX_ATTEMPTS` (5). After that the challenge is `failed`, even for the right code |
| Consumption | One conditional `UPDATE … RETURNING` that counts the attempt and consumes the challenge exactly once (6-way concurrent test: one success) |
| Persistence of failures | The counted attempt is committed before the `400 otp_invalid` response |
| Binding | Store id, plus `checkout_session`: an opaque value the connector derives from the WooCommerce session. A code cannot be redeemed at another store or from another browser session |
| Resend | Another send supersedes the pending challenge for that phone at that store. Cooldown `BSC_OTP_RESEND_COOLDOWN_S` (30 s) |
| Uniform response | Same status and fields for known and unknown numbers. No customer row is created by sending |
| Responses and logs | The code never appears in API responses or logs. The mock inbox key is a keyed hash of the phone |

### Rate limits (Redis, atomic fixed window; Redis down ⇒ `503`, `fallback: true`)

| Limit | Default | Setting |
|---|---|---|
| Resend cooldown per phone per store | 1 / 30 s | `BSC_OTP_RESEND_COOLDOWN_S` |
| Per phone | 5 / hour, 10 / day | `BSC_OTP_SEND_PER_PHONE_HOUR`, `…_DAY` |
| Per store | 300 / minute | `BSC_OTP_SEND_PER_STORE_MINUTE` |
| Per checkout session | 5 / 10 minutes | `BSC_OTP_SEND_PER_CHECKOUT_10MIN` |
| Per shopper IP (store-asserted `X-BigShip-Shopper-IP`) | 10 / hour sends, 30 / 10 min verifies | `BSC_OTP_SEND_PER_IP_HOUR`, `BSC_OTP_VERIFY_PER_IP_10MIN` |

The shopper IP cannot be verified (SECURITY_MODEL §8.2). It is a secondary control only, and the per-phone and
per-store limits hold on their own.

## 4. Trusted sessions

| Property | Value / mechanism |
|---|---|
| Token | `bscs_` + 256-bit random. Only `HMAC(pepper, "customer-session" ‖ token)` is stored |
| Binding | One store. A token presented at another store is indistinguishable from an unknown token (D7: OTP at each new store) |
| Lifetime | `min(store trusted_session_days, BSC_TRUSTED_SESSION_MAX_DAYS)`. The platform maximum is 30 days (D6, enforced in config, in the config PATCH and in `SessionService.issue`). Two hours if the merchant disabled trusted sessions |
| Refresh | `POST /customers/session/refresh` rotates the token. The absolute expiry is inherited, never extended |
| Reuse detection | A rotated token presented within 60 s is rejected. After 60 s it revokes the whole family, and that revocation is committed before the `401` |
| Logout | `POST /customers/session/revoke` |
| Merchant revoke-all | `POST /stores/{id}/customer-sessions/revoke` (merchant token). Another merchant gets `404` |
| Store disconnect | Revokes every session of the store in the disconnect transaction |
| Fixation | Tokens are server-generated only. A login always issues a new family and revokes whatever session the request carried |
| Re-authentication | Vault changes (address edit and delete) need an OTP within `BSC_CUSTOMER_REAUTH_WINDOW_S` (15 min). Step-up: `otp/send` with `purpose=reauth` plus the session. The code goes to the phone **on file** (any submitted phone is ignored) and can only be redeemed by the same session family. On success the token rotates with a fresh `authenticated_at` |

## 5. Endpoints

| Method | Path | Auth | Result |
|---|---|---|---|
| POST | `/customers/otp/send` | store + ADDRESS_FILL | `202 {challenge_id, expires_in_s, resend_after_s, delivery:"sent"}` |
| POST | `/customers/otp/verify` | store + ADDRESS_FILL (+ optional customer session) | `200 {session_token, expires_at, authenticated_at, returning_customer, trusted}` |
| GET | `/customers/session` | store + customer | `{active, expires_at, authenticated_at, reauthentication_required}` |
| POST | `/customers/session/refresh` | store + customer | `{session_token, expires_at}` |
| POST | `/customers/session/revoke` | store + customer | `204` |
| POST | `/stores/{store_id}/customer-sessions/revoke` | merchant | `{revoked_sessions}` |

Errors: `otp_invalid` (400; one message for wrong, expired, used or burned), `validation_failed` (422, field
path only), `rate_limited` (429 + `Retry-After`), `feature_disabled` (403, merchant switched OTP login off,
`fallback`), `entitlement_required` (403, `fallback`), `customer_session_invalid` (401, `fallback`),
`otp_unavailable` / `otp_delivery_unavailable` (503, `fallback`).

## 6. Residual risks

1. A stolen session token together with the store's credentials works until expiry or revocation. The WordPress side keeps it
   in an HttpOnly, SameSite=Lax cookie, encrypted with a key derived from the site salts.
2. The verify `UPDATE` compares keyed hashes in SQL, which is not constant-time. The attacker cannot choose or observe
   HMAC outputs, so no practical oracle exists. Documented for review.
3. The mock dev inbox exists only in local/test. In those environments, anyone who can reach the API can read codes. Never expose
   a local API publicly.
