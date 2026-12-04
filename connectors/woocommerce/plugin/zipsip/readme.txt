=== ZipSip ===
Contributors: zipsip
Requires at least: 6.2
Tested up to: 6.7
Requires PHP: 7.4
WC requires at least: 8.0
Stable tag: 0.5.0
License: Proprietary

Connects a WooCommerce store to ZipSip (Address Fill, Address Intelligence, CX Risk).

== Description ==

It provides:

* Secure store connection (OAuth-style with PKCE). No secret keys to copy, no WordPress passwords shared.
* Server-side entitlement and remote-configuration synchronisation.
* Scheduled health heartbeat, integration test and activation.
* Disconnect with credential revocation.
* Address Fill (0.2.0): mobile number + one-time code, saved-address selection, autofill of billing and shipping
  fields, optional save with explicit consent, for Classic Checkout and Checkout Blocks. Shown only while the
  product is purchased, enabled in ZipSip and reachable; otherwise checkout is exactly the normal WooCommerce one.
* Address Intelligence (0.3.0): advisory address feedback at checkout (quality status, missing details and
  suggestions the customer may apply or ignore), order address assessment, and a review panel on the order screen
  (score, category, reasons, recommended action, freshness, review history and review actions). It never blocks
  checkout, never holds an order and never changes an address by itself. It does not require Address Fill.

All ZipSip requests are made server-side by WordPress. No ZipSip credential reaches the shopper's browser.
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

= 0.5.0 =
* Renamed to ZipSip: plugin name, slug and folder (zipsip), admin page (page=zipsip), REST namespace (zipsip/v1),
  wp-config constants (ZIPSIP_*). This is a new plugin slug: deactivate and delete "BigShip Checkout" before installing.

= 0.4.2 =
* When ZipSip cannot be reached, the admin notice shows the network reason reported by WordPress (timeout, SSL,
  connection refused) so the cause can be fixed.

= 0.4.1 =
* The ZipSip API address is built in: no wp-config.php change is needed after Activate. ZIPSIP_API_BASE
  in wp-config.php still overrides it (local development and testing).

= 0.4.0 =
* CX Risk for Classic Checkout and Checkout Blocks: order placed / cancelled events to ZipSip, optional risk-based COD
  restriction enforced server-side (payment list and final order validation), optional prepaid incentive message.
* Fail-open on any ZipSip error. Delivery and RTO are never reported by the plugin. Cross-merchant data is not shared.

= 0.3.0 =
* Address Intelligence for Classic Checkout and Checkout Blocks: debounced, stale-response-safe address feedback;
  suggestions applied only on the customer's click; outcome recorded for analytics; manual entry always possible.
* Order address assessment after order placement (HPOS-safe order meta) and an order-screen review panel with
  authorised review actions (capability + nonce). "Request improvement" is recorded only; no message is sent.
* Address Fill behaviour unchanged. CX Risk still pending. Advisory mode only.

= 0.2.0 =
* Address Fill for Classic Checkout and Checkout Blocks (phone OTP, trusted session, saved addresses, consented save,
  manual fallback). Fail-open on any ZipSip error, outage, disconnect or expired subscription.
* Activation check "checkout_unaffected" now allows hooks of operational, bundled modules only.

= 0.1.0 =
* Phase 2 connector: connection, entitlements, configuration, heartbeat, activation, disconnect.
