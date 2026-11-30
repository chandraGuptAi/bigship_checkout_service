=== BigShip Checkout ===
Contributors: bigship
Requires at least: 6.2
Tested up to: 6.7
Requires PHP: 7.4
WC requires at least: 8.0
Stable tag: 0.2.0
License: Proprietary

Connects a WooCommerce store to BigShip Checkout (Address Fill, Address Intelligence, CX Risk).

== Description ==

It provides:

* Secure store connection (OAuth-style with PKCE). No secret keys to copy, no WordPress passwords shared.
* Server-side entitlement and remote-configuration synchronisation.
* Scheduled health heartbeat, integration test and activation.
* Disconnect with credential revocation.
* Address Fill (0.2.0): mobile number + one-time code, saved-address selection, autofill of billing and shipping
  fields, optional save with explicit consent, for Classic Checkout and Checkout Blocks. Shown only while the
  product is purchased, enabled in BigShip and reachable; otherwise checkout is exactly the normal WooCommerce one.

All BigShip requests are made server-side by WordPress. No BigShip credential reaches the shopper's browser.
COD and payment availability are not changed. Address Intelligence and CX Risk are implementation pending.

Not distributed through the WordPress.org directory. Download it from VaaS. This build is a development
pre-release and is not production-ready.

== Configuration ==

Add to wp-config.php:

    define( 'BIGSHIP_CHECKOUT_API_BASE', 'https://<bigship-api-host>/api/v1' );
    // Local development only:
    // define( 'BIGSHIP_CHECKOUT_ALLOW_HTTP', true );
    // define( 'BIGSHIP_CHECKOUT_CONNECT_HOSTS', 'localhost' );
    // define( 'BIGSHIP_CHECKOUT_ENVIRONMENT', 'sandbox' );

== Changelog ==

= 0.2.0 =
* Address Fill for Classic Checkout and Checkout Blocks (phone OTP, trusted session, saved addresses, consented save,
  manual fallback). Fail-open on any BigShip error, outage, disconnect or expired subscription.
* Activation check "checkout_unaffected" now allows hooks of operational, bundled modules only.

= 0.1.0 =
* Phase 2 connector: connection, entitlements, configuration, heartbeat, activation, disconnect.
