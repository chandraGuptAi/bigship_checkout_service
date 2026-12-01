# WooCommerce Integration

The connector is a **separate PHP + JavaScript WordPress plugin** (slug `bigship-checkout`). This service is its backend.
Sample payloads and local testing are in `connectors/woocommerce/README.md`.

## 1. Connector architecture

```
bigship-checkout/
  bigship-checkout.php            bootstrap; declares HPOS + Blocks compatibility; requirement checks
  includes/
    class-requirements.php        PHP ≥ 7.4, WP ≥ 6.2, WC ≥ 8.0, sodium, openssl, HTTPS site URL
    class-api-client.php          wp_remote_request wrapper: timeouts (connect 2 s / total 4 s on checkout), retries for GET only, auth refresh
    class-credentials.php         encrypted option storage; refresh lock (prevents concurrent rotation)
    class-connect.php             PKCE + state; admin screen at admin.php?page=bigship-checkout
    class-heartbeat.php           WP-Cron every 12 h + on settings save; health self-tests
    class-updater.php             update-check, signature verification, upgrader hooks
    class-entitlements.php        cached entitlements + config by ETag; feature gating
    rest/                         /wp-json/bigship/v1/* — the shopper-facing proxy (ADR-002), nonce + rate limit
    checkout/classic/             hooks for woocommerce_checkout_fields, woocommerce_after_checkout_validation, payment gateway filter
    checkout/blocks/              IntegrationInterface, Store API ExtendSchema, React components, checkout filters
    orders/                       order event emitter (HPOS-safe CRUD APIs only)
```

## 2. Installation lifecycle

States: `REGISTERED → PENDING_AUTHORIZATION → AUTHORIZED → CONFIGURING → TESTING → ACTIVE`, plus `INACTIVE`, `SUSPENDED` and `DISCONNECTED`.

| From | Event | To | Triggered by |
|---|---|---|---|
| — | `POST /plugins/installations` | REGISTERED | Plugin activation (first run) |
| REGISTERED, DISCONNECTED | `POST /connect/initiate` | PENDING_AUTHORIZATION | Merchant clicks "Connect" |
| PENDING_AUTHORIZATION | code exchanged at `/connect/token` | AUTHORIZED | Plugin |
| PENDING_AUTHORIZATION | merchant denies / request expires | REGISTERED | Backend |
| AUTHORIZED | first config fetch | CONFIGURING | Plugin |
| CONFIGURING | merchant saves config, checklist starts | TESTING | Plugin |
| TESTING | `POST /plugins/activation` with all checks passed | ACTIVE | Plugin |
| ACTIVE, TESTING, CONFIGURING | `POST /plugins/deactivation` | INACTIVE | WP deactivate hook |
| INACTIVE | authenticated heartbeat / reactivation | previous state | Plugin |
| any authorised | refresh-token reuse, abuse, operator action | SUSPENDED | Backend |
| SUSPENDED | operator reinstates | AUTHORIZED | Operator |
| any | `/connect/revoke`, store disconnect | DISCONNECTED | Merchant / plugin |

Rules from the brief:
- A recorded download does **not** create an installation.
- Registration does **not** authorise anything.
- Only authenticated heartbeats update `last_heartbeat_at`. Health is `stale` after 48 h without one. WP-Cron depends on site traffic,
  so staleness is a warning, not a suspension.
- Installation status, subscription status and per-product activation are reported separately.

## 3. Connection flow (OAuth-style with PKCE)

```
Plugin (WP admin)                 BigShip service                      VaaS (merchant logged in)
 1 generate installation_uid (UUIDv4, stored once)
 2 POST /plugins/installations ─────► REGISTERED
 3 code_verifier (64 random bytes), state (32 bytes) → stored in transient (10 min)
   POST /connect/initiate {uid, site_url, redirect_uri, S256 challenge, sha256(state)}
                                    ─► validates redirect_uri origin == site_url origin & fixed path
                                       returns authorize_url (VaaS) + connect_request_id
 4 browser redirect ────────────────────────────────────────────────────► VaaS consent page
                                    ◄── GET /connect/requests/{id} (merchant token)
 5                                  ◄── POST /connect/authorize approve (merchant token)
                                       • binds store (merchant, env, host) — rejects host owned by another merchant
                                       • code = 256-bit, Redis TTL 60 s
                                       returns redirect_to = redirect_uri?code=…&state=…
 6 ◄──────────────────────────────────────────────────────────── browser redirected back to wp-admin
 7 verify state (constant-time), then POST /connect/token {code, code_verifier, installation_uid, redirect_uri}
                                    ─► GETDEL code; PKCE verify; issue access + refresh + webhook secret
 8 store credentials encrypted in wp_options; fetch entitlements + config; run checklist; POST /plugins/activation
```

- The merchant never copies keys and never shares a WordPress password. Nothing is installed remotely.
- Replay: a second exchange of the same code returns `410 authorization_code_used` and revokes all credentials issued from it.
- One active owner per (environment, host) blocks the takeover of a store connected under another merchant.
  Moving a store needs a disconnect by the current owner, or operator action.

## 4. Checkout behaviour

### Common rules (both checkout types)
- Before rendering anything, check the cached entitlements. Hide each feature that is not entitled. Never block checkout.
- Every BigShip call has a hard timeout. On a timeout, error or `fallback:true`, hide BigShip UI and continue the normal flow.
- The customer's typed or edited address always wins. The connector fills fields only after the customer selects or confirms.
- Risk reasons are never sent to the shopper. Only `allowed_methods` and shopper-safe actions are applied.
- **Server-side revalidation.** On order submission the connector calls `/cx-risk/decisions/verify` (or re-decides) in PHP.
  It never trusts JS state.
  - Classic: in `woocommerce_after_checkout_validation`. Payment gateways are filtered in `woocommerce_available_payment_gateways`.
  - Blocks: in `woocommerce_store_api_checkout_update_order_from_request` (validate) and the payment-method filter on the Store API
    `checkout` route.
- If the risk service is unavailable at submission, apply the merchant `fallback_policy`, which defaults to allowing all methods.

### Classic Checkout
- Inject the phone-first Address Fill UI with the `woocommerce_before_checkout_billing_form` hook plus enqueued JS. Fill standard
  `billing_*` and `shipping_*` fields so other plugins keep working.
- Payment-method availability refreshes through `update_checkout` after a decision.

### Checkout Blocks
- Register an `IntegrationInterface` script. Use `ExtendSchema` to add a `bigship` namespace to the cart/checkout endpoint data
  (`decision_token`, `assessment_ref`).
- Use `@woocommerce/blocks-checkout` slot-fills for UI. Write addresses with `wp.data.dispatch('wc/store/cart').setShippingAddress`,
  only after the customer confirms.
- Payment availability comes from the server-side gateway filter, never from JS hiding alone.

### HPOS
- Declare compatibility with `FeaturesUtil::declare_compatibility('custom_order_tables', __FILE__, true)`.
- Use only `wc_get_order()`, `$order->get_meta()` / `update_meta_data()` / `save()`. Never `get_post_meta` or direct `wp_posts` queries.
- Run tests with HPOS on, with HPOS off, and with sync mode on.

## 5. Events from the connector

The connector posts `/events/orders` (batched, with an `Idempotency-Key` per event: `"{store_id}:{order_id}:{event}:{revision}"`) for
`order.created`, `order.updated`, `order.cancelled`, `payment.completed`, `checkout.started`, `address.confirmed`, and
`plugin.*`. If the post fails, events are queued in a custom table and retried by WP-Cron with backoff, capped at 1000 rows.
WooCommerce does not reliably know about delivery or RTO outcomes, so those come from BigShip ERP (Q7).

## 6. Updates

1. `pre_set_site_transient_update_plugins` calls `GET /plugins/update-check` (at most every 12 h) and injects `package` = a short-lived
   URL.
2. `upgrader_pre_download` downloads the ZIP itself, verifies the SHA-256 and verifies the Ed25519 signature over
   `"bigship-checkout|{version}|{sha256}"` with `sodium_crypto_sign_verify_detached` against public keys **bundled in the plugin**
   (two key slots for rotation). On any mismatch it aborts the upgrade.
3. Below `min_supported`, the backend returns `426 plugin_upgrade_required` for feature calls. The connector shows an admin notice and
   falls back to the normal checkout.
4. Automatic background updates are opt-in by the merchant (standard WP auto-update toggle). BigShip never pushes code.

## 7. Connector security requirements

- Capability `manage_woocommerce` and nonces on every admin action. Shopper REST routes are protected by a nonce and per-session limits.
- No secrets in front-end JS, `localStorage` or HTML. Customer session tokens go only in an HttpOnly, Secure, SameSite=Lax cookie.
- Escape all output and sanitise all input, and use `$wpdb->prepare`.
- The shopper REST routes are excluded from page caches (`Cache-Control: no-store`, plus `DONOTCACHEPAGE`).
- On uninstall, call `/connect/revoke`, then delete options and tables.

## 8. Phase 2 connector: as implemented (v0.1.0, development pre-release)

Source: `connectors/woocommerce/plugin/bigship-checkout/`. Build: `python scripts/build_plugin_zip.py` →
`dist/bigship-checkout-v0.1.0.zip` (reproducible; tests excluded). Register in the local release registry:
`python scripts/publish_release.py dist/bigship-checkout-v0.1.0.zip`.

| Concern | Implementation |
|---|---|
| Bootstrap | `bigship-checkout.php`: header (`Requires Plugins: woocommerce`, WP 6.2+, PHP 7.4+, WC 8.0+), declares HPOS + Blocks compatibility |
| Compatibility | `includes/core/class-requirements.php`: PHP, WP, WooCommerce, libsodium, HTTPS (http only with `BIGSHIP_CHECKOUT_ALLOW_HTTP`), API configured |
| Installation ID | `includes/installation/class-installation.php`: UUIDv4 once per site; regenerated and credentials dropped when `site_url()` changes (clone) |
| Connect | `includes/authentication/class-connect.php`: PKCE S256 + state (10-minute transient bound to the WP user), consent host allow-list, server-side code exchange, revoke |
| Credentials | `includes/core/class-store.php`: libsodium secretbox, key from WP salts, autoload off |
| API client | `includes/api/class-api-client.php`: server-side only, no redirects, TLS verify, timeouts; refresh serialised with an `add_option` lock |
| Sync | `includes/configuration/class-sync.php`: entitlements and config with `If-None-Match`; checklist → `/plugins/activation` |
| Heartbeat | `includes/heartbeat/class-heartbeat.php`: WP-Cron `twicedaily` plus on demand; PII-free payload |
| Products | `includes/modules/class-modules.php`: 3 cards (purchased, licence, enabled, implementation pending); **`is_active()` is always false in Phase 2; no checkout hooks** |
| Admin | `admin/class-admin.php`: WooCommerce → BigShip Checkout; setup wizard, status, compatibility, last checklist; Connect / Sync / Run integration test / Send heartbeat / Disconnect (nonces + `manage_woocommerce`) |
| Lifecycle | activation registers (best effort), deactivation reports INACTIVE (keeps credentials), reactivation heartbeat restores state, uninstall revokes and deletes everything |

wp-config constants: `BIGSHIP_CHECKOUT_API_BASE` (required), `BIGSHIP_CHECKOUT_ENVIRONMENT` (`sandbox`\|`production`),
and for local development only: `BIGSHIP_CHECKOUT_ALLOW_HTTP`, `BIGSHIP_CHECKOUT_CONNECT_HOSTS`.

**Verified locally (real WordPress 7.1.5, WooCommerce 11.3.1, PHP 8.2.36, HPOS on):** `scripts/wp_integration_test.py`, 39/39
steps (docs/phase2/wp_integration_results.json). **Not yet verified:** older WP/WC versions allowed by the header,
HPOS off or sync mode, multisite, real VaaS, HTTPS stores behind real certificates, object caches, multi-server WordPress.

**Known limitation:** `update-check` metadata is implemented server-side. The plugin does not yet hook WordPress's
updater (`pre_set_site_transient_update_plugins` / signature check before install), which is deferred to the first
real update (Phase 7).

## 9. Phase 3 connector (v0.2.0, development pre-release)

Address Fill for Classic Checkout and Checkout Blocks is documented in `WOOCOMMERCE_ADDRESS_FILL.md`. That document covers gates, hooks,
cookies, the REST proxy, order hooks and failure behaviour. The connector still registers no payment-gateway hooks.
Address Intelligence and CX Risk remain "implementation pending" in the plugin, and `IMPLEMENTED` contains only
`ADDRESS_FILL`.

## 10. Phase 4 connector (v0.3.0, development pre-release)

`IMPLEMENTED` is now `ADDRESS_FILL` and `ADDRESS_INTELLIGENCE`; CX Risk stays pending. Address Intelligence is independent of Address Fill:
each registers its own hooks only when its own entitlement is operational, the merchant enabled it, the build implements it, the
connector capability exists and BigShip answered recently (60 s circuit breaker, fail-open).

| Area | Behaviour |
|---|---|
| Classic Checkout | `woocommerce_checkout_after_customer_details` renders `#bigship-ai`; fields are read from `#billing_*` / `#shipping_*` |
| Checkout Blocks | `render_block_woocommerce/checkout` adds the container; fields are read and written through `wc/store/cart` |
| Browser to WordPress | `POST /wp-json/bigship-checkout/v1/ai/assess` and `/ai/outcome`. CSRF token bound to the HttpOnly `bigship_ai_cs` cookie, same-origin `Origin` check. BigShip sees only an HMAC of that cookie |
| WordPress to BigShip | server-side with the store credential: `POST /address-intelligence/score` (checkout), `/orders/assess` (order), `GET /orders/{id}` and `POST /reviews/{id}/actions` (order screen) |
| JavaScript | debounced 900 ms; `AbortController` plus a sequence number so a stale response never replaces a newer one; `textContent` only; no change to any field without the shopper's click; panel is `aria-live="polite"`, buttons are real `<button>`s, usable at 320 px |
| Order hooks | `woocommerce_checkout_order_processed` (Classic) and `woocommerce_store_api_checkout_order_processed` (Blocks); result stored with `WC_Order::update_meta_data('_bigship_address_intelligence', ...)` (score, status, ids, rule version, time; no address). HPOS-safe |
| Order screen | meta box on `woocommerce_page_wc-orders` (HPOS) and `shop_order` (legacy): score, category, reasons, recommended action, freshness (rules, dataset, stale marker), review state and history, and review actions behind `edit_shop_orders` plus a per-action nonce; sends `If-Match` and an `Idempotency-Key` |
| Never | block checkout, hook `woocommerce_after_checkout_validation` or `woocommerce_checkout_process`, hook payment gateways, change an address, hold an order, message the customer |
| Activation check | `checkout_unaffected` allows hooks of operational bundled modules only; Address Intelligence is additionally refused on checkout-validation hooks |

State suggestions come from BigShip as names and are mapped to WooCommerce state codes before they are offered; an unmappable value is dropped.
