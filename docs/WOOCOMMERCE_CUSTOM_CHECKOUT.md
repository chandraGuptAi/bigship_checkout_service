# Zipsip Checkout (WooCommerce custom checkout)

Connector version **0.6.0**. Code: `connectors/woocommerce/plugin/zipsip/includes/checkout/class-checkout.php`,
`assets/checkout.js`, `assets/checkout.css`, admin section in `admin/class-admin.php`.

Zipsip Checkout is an optional, branded, mobile-first checkout. The merchant switches it on in WordPress, and it
then replaces the WooCommerce checkout page **at the same URL**. No theme, WordPress or WooCommerce file is changed,
no page is created and no redirect is issued.

## Flow

1. The merchant downloads the ZipSip ZIP, uploads it in wp-admin and activates it. The checkout is unchanged.
2. The merchant connects the store with the existing PKCE flow.
3. The plugin syncs entitlements and configuration, and runs the existing integration test.
4. The merchant opens **Preview checkout** under WooCommerce → Zipsip. Only shop managers see the preview, and
   customers keep the native checkout.
5. The merchant ticks **Enable Zipsip Checkout for customers** and saves.
6. Customers on the checkout page now get Zipsip Checkout.

Activation alone never replaces the checkout. Deactivating the plugin switches Zipsip Checkout off, and reactivating
the plugin does not switch it back on.

## How the replacement works

| Checkout page contains | Mechanism | Result |
|---|---|---|
| Checkout block (`woocommerce/checkout`) | `pre_render_block` filter (priority 999) | The block is not rendered, so its scripts are not loaded. Zipsip Checkout renders in its place. |
| `[woocommerce_checkout]` shortcode | `pre_do_shortcode_tag` filter | The shortcode form is not rendered. Zipsip Checkout renders in its place. |
| Neither (page builder, custom markup) | none | The native checkout is kept, and an admin notice explains why. |

`pre_render_block` runs at priority 999 because core's `_wp_add_block_level_preset_styles` (priority 10) returns
`null` on that filter, which would discard an earlier short-circuit.

The native checkout is always used for:

- the order-pay endpoint (payment retry, hosted gateways)
- the order-received endpoint (confirmation)
- an empty cart (WooCommerce's own message)
- admin, AJAX, REST and feed requests
- `?zipsip_native=1`, which Zipsip Checkout links to as "Use the standard checkout".

**Gates.** All of these must be true at runtime: the merchant switch is on, the store is connected, the compatibility
checks pass, the Store API is present, the checkout page is published and recognised, and at least one usable
payment method exists. If any gate fails while the merchant switch is on, the native checkout is shown and a
wp-admin notice explains why. The checks are listed in `ZipSip_Checkout::blockers()`.

## Data flow and source of truth

```
Browser ── WooCommerce Store API (/wp-json/wc/store/v1: cart, update-customer, select-shipping-rate,
        │                          apply/remove-coupon, update/remove-item, checkout)
        └─ ZipSip REST (/wp-json/zipsip/v1/af/*, /ai/*)  ──server-to-server──►  API Gateway ► bigship_checkout_service
```

WooCommerce stays the source of truth for:

- cart and cart session
- products and variations, prices, stock
- coupons, taxes, shipping rates
- customer accounts
- order creation (draft order reuse, HPOS), order and payment status
- refunds.

The browser sends only customer input. `POST /checkout` makes WooCommerce recalculate every amount server-side.
No price, discount, shipping or total sent by the browser is trusted, and none is sent.

## Payments

Payments go through the merchant's own WooCommerce gateways: the Store API runs `process_payment`. There is no second
payment flow.

- **COD, bank transfer, cheque:** the order is placed directly.
- **Redirect and hosted gateways (Razorpay and similar):** the gateway returns a redirect, which the checkout
  follows. The usual flow continues on the gateway's page or on WooCommerce's order-pay page. Signature and webhook
  verification stay inside the gateway plugin.
- **Gateways that need their own fields on the page** (`has_fields()` is true, e.g. embedded card fields): these are
  not offered in Zipsip Checkout. The payment step links to the standard checkout instead.
  `zipsip_checkout_gateway_supported` can override this per gateway.
- **Failure:** the gateway's message is shown, and the customer can pick a method and retry. WooCommerce reuses the
  same draft order, so no duplicate is created.
- **Uncertain outcome** (network dropped during `POST /checkout`): the request is never resent automatically. The
  cart is re-read first. If it is empty, the order was placed. If it is not, the customer is asked to check their
  email before paying again.
- **Double submit:** a placing flag blocks it, and WooCommerce's draft-order reuse prevents duplicates.

### COD and prepaid switches

These apply only while Zipsip Checkout is active. They remove gateways in `woocommerce_available_payment_gateways`,
so a tampered request is rejected by WooCommerce itself. CX Risk COD rules still apply on top.

## Bigship services

| Capability | Used how | When |
|---|---|---|
| Store auth, entitlements, config | existing sync (`ZipSip_Sync`) | always |
| Address Fill: OTP, saved addresses, consented save | existing `zipsip/v1/af/*` routes, new UI | Product operational, plus the Address Autofill switch and the Mobile OTP switch |
| Address Intelligence: quality, reasons, suggestions | existing `zipsip/v1/ai/*` routes | Product operational, checkout assistance on, plus the Address Intelligence switch |
| CX Risk (COD policy) | existing hooks: gateway list and Store API validation | Product operational |
| PIN serviceability, delivery estimate | **not available**: no Bigship API exists | Only WooCommerce shipping zones decide availability. A delivery time is shown only if the shipping method reports one. |

A local switch can only narrow what Zipsip reports operational, never widen it.

### Mobile number and saved addresses

- The checkout opens with an empty mobile number and address, even if the cart session holds earlier details, so a
  shared device never shows someone else's data. A logged-in customer gets only their account name and email.
- A valid 10-digit Indian number starts Address Fill by itself. There is no button.
  - **On a device that verified this number before** (trusted session, up to 30 days), the saved addresses load
    without a code.
  - **On any other device**, a code is sent automatically. The customer types it in six boxes, or the phone's SMS
    autofill fills them, and it is verified as soon as all six digits are in. A resend link appears after 30
    seconds.
  - **If the service asks to wait** (the same number had a code moments ago), the checkout counts down and sends the
    code by itself.
- Saved addresses appear as a dropdown under the mobile number, showing masked previews:
  - choosing one reveals it and fills the form;
  - "+ Enter a new address" clears the form;
  - leaving the dropdown alone keeps the form free for a new address.

  For a new address, the customer may tick **Save this address**. This is explicit consent, never pre-ticked.
- Whether a number has saved addresses is never revealed without a verified code: the code request has the same
  answer for every number.
- Every checkout that enters a number sends a code (SMS cost), unless that device is already trusted. The service's
  OTP limits apply: per number, per IP and per store.

## Settings (WooCommerce → Zipsip → Zipsip Checkout)

The settings are stored in the `zipsip_checkout` option (autoload off) and removed on uninstall:

- enable/disable
- logo URL (empty means the site logo)
- primary colour
- Address Autofill, Mobile OTP verification and Address Intelligence: a switch is disabled, with the reason shown,
  when its feature is not operational
- COD and prepaid availability.

The page also shows:

- the checkout customers currently get
- store connection status
- the detected checkout page type
- every enabled gateway with "Supported" or "Standard checkout only"
- the list of blockers
- **Preview checkout**
- **Restore default WooCommerce checkout**.

## Security

- **Admin actions:** `admin-post.php` with a per-action nonce and the `manage_woocommerce` capability. Preview is
  also limited to `manage_woocommerce`.
- **Store API:** WooCommerce nonce (the `Nonce` header, refreshed from each response) and the cart session cookie.
- **ZipSip REST:** the existing CSRF token bound to the HttpOnly checkout cookie, plus a same-origin `Origin` check.
- **Credentials:** no Bigship or payment credential reaches the browser. The page configuration holds only public
  data: gateway id, title and plain-text description, country and state lists, branding, and CSRF tokens.
- **Output escaping:** all output is escaped (PHP `esc_*`, and JS `esc()` and `plain()`). Store API strings are
  reduced to text before they are rendered.
- **PII:** nothing is logged by the checkout code.
- **Rate limiting:** OTP and address calls are rate-limited by the Zipsip service. The Store API follows
  WooCommerce's own rate-limit settings.

## Failure handling

- **Zipsip unreachable:** Address Fill shows a friendly message, Address Risk hides itself, and checkout continues.
  The existing 60-second backoff transients apply.
- **Cart cannot load, or the script is slow** (more than 8 s): the page shows a "Use the standard checkout" link.
- **No JavaScript:** a `<noscript>` link to the standard checkout is shown.
- **Manual restore:** the restore button in admin, or deactivating the plugin.

## Testing

`python scripts/wp_custom_checkout_e2e.py` runs on a real local WordPress and WooCommerce (`scripts/wp_local_setup.sh`)
against a running checkout service. Results go to `docs/phase6/wp_custom_checkout_results.json`, and screenshots to
`docs/phase6/screenshots/`.

Mocked by design:

- merchant plan purchase (`BSC_MOCK_PAYMENTS`)
- OTP SMS (the dev inbox)
- two test-only gateways, installed as a mu-plugin and removed afterwards: one always declines, one redirects to
  order-pay.

Real:

- WordPress, WooCommerce, ZIP upload, PHP
- Store API, orders (HPOS)
- the checkout service, PostgreSQL.

## Known limitations and pending items

- No dedicated product or entitlement for the checkout UI exists. It is gated on a connected store. A paid
  "checkout" product needs a product code on the backend and in VaaS (business decision).
- No PIN serviceability or estimated-delivery API exists in Bigship services, so none is shown.
- No PIN-to-city/state autocomplete endpoint exists outside Address Intelligence suggestions.
- Gateways with on-page card fields are sent to the standard checkout.
- Not tested with a real online gateway (no test credentials in this environment).
- Express buttons (Apple Pay, Google Pay), account creation at checkout, and extra checkout fields added by other
  plugins are not shown in Zipsip Checkout. Stores that need them can keep the native checkout.
- The terms checkbox is enforced in the browser, as in the Checkout block.
