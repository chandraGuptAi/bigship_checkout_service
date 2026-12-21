=== Zipsip ===
Contributors: zipsip
Requires at least: 6.2
Tested up to: 6.7
Requires PHP: 7.4
WC requires at least: 8.0
Stable tag: 1.0.0
License: Proprietary

Connects your WooCommerce store to Zipsip, bringing smarter checkout and address management capabilities to your store. Currently featuring Address Fill for phone-based verification, saved address retrieval and automatic checkout autofill, and Address Risk for AI-powered address quality assessment and identification of potential delivery issues.

== Description ==

It provides:

* Secure store connection (OAuth-style with PKCE). No secret keys to copy, no WordPress passwords shared.
* Server-side entitlement and remote-configuration synchronisation.
* Scheduled health heartbeat, integration test and activation.
* Disconnect with credential revocation.
* Address Fill (0.2.0): mobile number + one-time code, saved-address selection, autofill of billing and shipping
  fields, optional save with explicit consent, for Classic Checkout and Checkout Blocks. Shown only while the
  product is purchased, enabled in Zipsip and reachable; otherwise checkout is exactly the normal WooCommerce one.
* Address Risk (0.3.0, formerly Address Intelligence): advisory address feedback at checkout (quality status, missing details and
  suggestions the customer may apply or ignore), order address assessment, and a review panel on the order screen
  (score, category, reasons, recommended action, freshness, review history and review actions). It never blocks
  checkout, never holds an order and never changes an address by itself. It does not require Address Fill.

All Zipsip requests are made server-side by WordPress. No Zipsip credential reaches the shopper's browser.
Zipsip Checkout (0.6.0): an optional branded, mobile-first checkout that replaces the WooCommerce checkout page in
place (same URL) once the merchant enables it under WooCommerce → Zipsip. WooCommerce still calculates prices,
shipping, taxes and coupons, creates the order and runs the store's own payment methods. Works with the Checkout block
and the classic [woocommerce_checkout] shortcode; order-pay and order-received stay native; "Restore default
WooCommerce checkout" and plugin deactivation bring the native checkout back immediately.
CX Risk (0.4.0): explainable order risk (LOW / MEDIUM / HIGH / INSUFFICIENT_DATA) from this store's own order history. Advisory by default; COD is hidden and refused only when the merchant enables risk-based COD controls. Prepaid is never restricted. New customers are neutral.

Not distributed through the WordPress.org directory. Download it from VaaS. This build is a development
pre-release and is not production-ready.

== Configuration ==

Add to wp-config.php:

    define( 'ZIPSIP_API_BASE', 'https://<zipsip-api-host>/api/v1' );
    // Local development only:
    // define( 'ZIPSIP_ALLOW_HTTP', true );
    // define( 'ZIPSIP_CONNECT_HOSTS', 'localhost' );
    // define( 'ZIPSIP_ENVIRONMENT', 'sandbox' );

== Changelog ==

= 1.0.0 =
* First live release (v1), connects to the live Zipsip API (zipsipapi.bigship.direct).

= 0.6.1 =
* Connects to the live Zipsip API (zipsipapi.bigship.direct).
* Updated plugin description.

= 0.6.0 =
* Zipsip Checkout: branded single-page checkout on the existing checkout page (Checkout block or classic shortcode),
  built on the WooCommerce Store API. Contact, delivery address (PIN code, house, area, landmark), WooCommerce shipping
  rates, the merchant's payment methods, order summary with quantity, coupons, taxes and totals.
* Off by default. Settings: enable/disable, preview (shop managers only), logo, primary colour, Address Autofill,
  Mobile OTP and Address Intelligence switches (only when the product is operational), COD and prepaid availability
  (enforced server-side while enabled), restore default checkout.
* Mobile-first Address Fill: the form opens empty; a valid mobile number sends the code automatically (six-digit boxes,
  SMS autofill, auto-verify), a trusted device skips the code, and saved addresses appear as a dropdown under the
  number with an option to enter and save a new one.
* Reuses Address Fill and Address Risk through their existing REST routes; fail-open if Zipsip is unreachable.
* Safe fallbacks: native checkout for order-pay / order-received, an empty cart, an unrecognised checkout page
  (admin notice explains why) and ?zipsip_native=1; deactivation switches Zipsip Checkout off.

= 0.5.0 =
* Renamed to Zipsip: plugin name, slug and folder (zipsip), admin page (page=zipsip), REST namespace (zipsip/v1),
  wp-config constants (ZIPSIP_*). This is a new plugin slug: deactivate and delete "BigShip Checkout" before installing.

= 0.4.2 =
* When Zipsip cannot be reached, the admin notice shows the network reason reported by WordPress (timeout, SSL,
  connection refused) so the cause can be fixed.

= 0.4.1 =
* The Zipsip API address is built in: no wp-config.php change is needed after Activate. ZIPSIP_API_BASE
  in wp-config.php still overrides it (local development and testing).

= 0.4.0 =
* CX Risk for Classic Checkout and Checkout Blocks: order placed / cancelled events to Zipsip, optional risk-based COD
  restriction enforced server-side (payment list and final order validation), optional prepaid incentive message.
* Fail-open on any Zipsip error. Delivery and RTO are never reported by the plugin. Cross-merchant data is not shared.

= 0.3.0 =
* Address Intelligence for Classic Checkout and Checkout Blocks: debounced, stale-response-safe address feedback;
  suggestions applied only on the customer's click; outcome recorded for analytics; manual entry always possible.
* Order address assessment after order placement (HPOS-safe order meta) and an order-screen review panel with
  authorised review actions (capability + nonce). "Request improvement" is recorded only; no message is sent.
* Address Fill behaviour unchanged. CX Risk still pending. Advisory mode only.

= 0.2.0 =
* Address Fill for Classic Checkout and Checkout Blocks (phone OTP, trusted session, saved addresses, consented save,
  manual fallback). Fail-open on any Zipsip error, outage, disconnect or expired subscription.
* Activation check "checkout_unaffected" now allows hooks of operational, bundled modules only.

= 0.1.0 =
* Phase 2 connector: connection, entitlements, configuration, heartbeat, activation, disconnect.
