# WooCommerce Address Fill Integration (connector v0.2.0, Phase 3G)

How the existing `bigship-checkout` plugin adds Address Fill to Classic Checkout and Checkout Blocks. There is no second
plugin. Code: `connectors/woocommerce/plugin/bigship-checkout/includes/address-fill/class-address-fill.php`,
`assets/address-fill.js`, `assets/address-fill.css`. Real end-to-end test: `scripts/wp_address_fill_e2e.py`
(36 steps, results in `docs/phase3/wp_address_fill_results.json`).

## 1. When the widget appears (all gates must pass)

| Gate | Source |
|---|---|
| Store connected (credentials present) | `BigShip_Checkout_Store::is_connected()` |
| Module bundled in this build | `BigShip_Checkout_Modules::IMPLEMENTED = ['ADDRESS_FILL']` (Address Intelligence and CX Risk are not bundled, so they never hook) |
| Server reports the module **operational** | Synchronised entitlements: licence valid, assigned, store and installation connected, implemented, enabled by the merchant, connector not below the minimum |
| Merchant settings | Synchronised config: `ADDRESS_FILL.operational && enabled`, `otp_login = true` |
| Connector capability | `classic_checkout` → Classic hooks, `checkout_blocks` → Blocks hooks |
| Backend health | No circuit-breaker transient `bigship_checkout_af_backoff`. It is set for 60 s by any transport error or 5xx |

When a gate fails, **no hook is registered** and checkout is plain WooCommerce. If the backend answers
`entitlement_required` or `feature_disabled` at run time, the plugin marks the module non-operational locally at once
and schedules a resync (`bigship_checkout_resync`).

## 2. Hooks

| Checkout | Render | Fill fields | Order hook |
|---|---|---|---|
| Classic (`[woocommerce_checkout]`) | `woocommerce_before_checkout_billing_form` | DOM: `billing_*` and `shipping_*` via jQuery `.val().trigger('change')`, country before state, then `update_checkout` | `woocommerce_checkout_order_processed` |
| Blocks (`woocommerce/checkout`) | `render_block_woocommerce/checkout` (container before the block) | `wp.data.dispatch('wc/store/cart').setBillingAddress()` / `setShippingAddress()` | `woocommerce_store_api_checkout_order_processed` |

No payment-gateway hook is registered. `checkout_unaffected` (an activation check) now means: every BigShip callback on a
checkout hook belongs to an active, bundled module, and none is on `woocommerce_available_payment_gateways`.

## 3. Request path and secrets

```
Browser JS ──(same origin, X-BigShip-AF-Token)──► /wp-json/bigship-checkout/v1/af/*  (PHP)
                                                     │  store JWT + X-BigShip-Site (server-side only)
                                                     │  X-BigShip-Customer-Session (from encrypted cookie)
                                                     │  X-BigShip-Shopper-IP (WC_Geolocation)
                                                     ▼
                                     BigShip Checkout Service /api/v1/customers/*, /address-fill/*, /consents
```

| Item | Where it lives |
|---|---|
| Store access/refresh tokens | WordPress options, libsodium-encrypted (Phase 2). Never sent to the browser |
| BigShip customer session token | Cookie `bigship_af`: `secretbox(json{t, e, i, p})` (`p`: HMAC of the OTP-verified number) with a key derived from `AUTH_KEY`, `SECURE_AUTH_KEY` and the auth salt. **HttpOnly**, `SameSite=Lax`, `Secure` on HTTPS, expires with the session (≤ 30 days) |
| Checkout identifier | Cookie `bigship_af_cs`: 256-bit random, HttpOnly, session cookie, set on `template_redirect` for checkout pages. BigShip only receives `HMAC(site key, cs)` as `checkout_session` |
| Per-checkout state | Transient `bsaf_<hmac>` (2 h): challenge id, selected address id + field fingerprint (HMAC), save preference, notice version, consent id. No address text and no phone |
| JS config (`window.BigShipAF`) | REST base, CSRF token, mode, `hasSession`, `retrieval`, store name, UI strings. Nothing else (E2E-verified allow-list) |

## 4. WordPress REST routes (namespace `bigship-checkout/v1`)

All require `X-BigShip-AF-Token = HMAC(wp_salt('nonce'), "bsaf|" + cs + "|" + 12h-tick)` (current or previous tick),
the `bigship_af_cs` cookie, and an `Origin` matching the site host when the browser sends one. Otherwise the answer is `403`.

| Route | Calls BigShip | Returns to the browser |
|---|---|---|
| `POST /af/otp/send {phone}` | `/customers/otp/send` | `{ok, resend_after_s, expires_in_s}` |
| `POST /af/otp/verify {code}` | `/customers/otp/verify` (challenge id from state) | `{ok, returning_customer}`. Sets the session cookie, which also carries `p` = HMAC of the verified number (never the number) |
| `POST /af/recognize {phone}` | none | `{ok, match}`: `match` is true only when this device holds a live session whose `p` equals the HMAC of the typed number |
| `GET /af/addresses` | `/address-fill/addresses` (session refreshed when older than 24 h) | Masked previews only |
| `POST /af/addresses/{id}/select` | `/address-fill/addresses/{id}/select` | Address in WooCommerce field names (needed to fill the form) |
| `POST /af/save {save}` | none | Records the opt-in for the order hook |
| `POST /af/logout` | `/customers/session/revoke` | Clears the cookie |
| `POST /af/forget` | `DELETE /consents/{id}` | `{ok, erased}` |

Backend errors are mapped to the plugin's own codes (`invalid_code`, `invalid_input`, `rate_limited` + `retry_after`,
`session_expired`, `not_found`, `unavailable` + `fallback`). Backend messages never pass through.

## 5. Shopper flow

1. **First visit (or a new device/browser)**: **phone** → **code** (6 digits; resend button after the cooldown; "change
   number"). If the shopper has saved addresses at this store, the default (else the most recent) is filled at once.
2. **Returning shopper on the same device (trusted session)**: "Welcome back" + **phone only** → **Continue**. If the number
   matches the one this device verified (`/af/recognize`), the default saved address is filled **without OTP**. A
   different number, or a session cookie from before this change (no `p`), goes through OTP as in step 1. A number alone
   never unlocks an address on a device that has not verified it.
3. After an autofill, **Use another saved address** (shown when there are several) opens the masked list; **Use this
   address** fills billing (and shipping, when shown). The shopper can edit any field.
4. **Enter a different address** keeps the shopper signed in and leaves the form to them (manual entry).
5. **Save this address for faster checkout at this store**: an explicit checkbox, **unticked by default**, with the notice text.
6. **Not you? Sign out** and **Forget my saved addresses** are always offered after sign-in.

Every dynamic string is set with `textContent`. Address data reaches the form through `.value` or the Blocks data
store, never `innerHTML`.

## 6. At order placement (fail-open)

`after_order()` runs only if the widget was used on this checkout and the billing country is `IN`:
- `source` is `saved` when the order's billing fields still match the fingerprint of the address filled in, `edited` when
  they differ, and `manual` when no saved address was used.
- `POST /address-fill/confirm` is sent (customer session if present). This meters `address_confirmation`.
- If the shopper ticked save and has a session, `POST /address-fill/addresses` runs with consent and the current notice
  version. An **edited** address is saved as a new entry, and the original stays.
- PII-free order meta `_bigship_address_fill` = `saved` | `edited` | `manual`, plus `+saved`. It is written via `WC_Order`
  (HPOS-safe).
- Every exception is swallowed. Each call has a 5 s timeout. The order is never blocked or altered.

## 7. Failure behaviour (all verified in the real WordPress)

| Situation | Result |
|---|---|
| BigShip API down | The widget shows "Quick address fill is unavailable…" and hides. Blocks and Classic orders complete. The circuit breaker hides the widget for 60 s |
| Subscription expired | After sync, or on the first `entitlement_required`: no widget. Orders complete |
| Store disconnected | No credentials, so no hooks. The backend revoked all customer sessions |
| Rate limited / wrong code | Inline message. The form is untouched |
| Page cache served without the checkout cookie | The widget does not render (no cookie, no token) |

## 8. Upgrade from v0.1.0

Upload the v0.2.0 ZIP in WP Admin and choose "Replace current with uploaded". Credentials, installation id and
lifecycle state are kept. The next heartbeat reports `0.2.0`. The merchant then enables Address Fill in BigShip, and the
plugin picks it up on sync, with no reconnect. E2E-verified. The plugin-side automatic updater (signature check before
install) is still Phase 7.

## 9. Not tested yet

- Older WordPress/WooCommerce (N1), HPOS **off**, multisite, HTTPS stores, full-page-cache plugins, themes other than
  the default block theme, and non-COD gateways.
- Shipping-address-only layouts on Blocks: the test store sells a product with a billing-only layout. Shipping is filled when present, but this was not
  E2E-tested.
