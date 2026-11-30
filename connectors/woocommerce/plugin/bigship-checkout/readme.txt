=== BigShip Checkout ===
Contributors: bigship
Requires at least: 6.2
Tested up to: 6.7
Requires PHP: 7.4
WC requires at least: 8.0
Stable tag: 0.1.0
License: Proprietary

Connects a WooCommerce store to BigShip Checkout (Address Fill, Address Intelligence, CX Risk).

== Description ==

Phase 2 connector. It provides:

* Secure store connection (OAuth-style with PKCE). No secret keys to copy, no WordPress passwords shared.
* Server-side entitlement and remote-configuration synchronisation.
* Scheduled health heartbeat, integration test and activation.
* Disconnect with credential revocation.

This release does NOT add OTP or address widgets to checkout and does NOT change COD or payment availability.
Product features become available only in later releases, after their BigShip modules are implemented and tested.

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

= 0.1.0 =
* Phase 2 connector: connection, entitlements, configuration, heartbeat, activation, disconnect.
