<?php
/**
 * Bootstrap and lifecycle hooks.
 *
 * @package BigShipCheckout
 */

defined( 'ABSPATH' ) || exit;

final class BigShip_Checkout_Plugin {

	public static function boot() {
		add_action( BigShip_Checkout_Heartbeat::HOOK, array( 'BigShip_Checkout_Heartbeat', 'run_cron' ) );
		add_action( 'admin_init', array( 'BigShip_Checkout_Installation', 'detect_site_change' ) );
		add_action( 'bigship_checkout_resync', array( 'BigShip_Checkout_Sync', 'sync' ) );
		if ( is_admin() ) {
			BigShip_Checkout_Admin::init();
		}
		// Checkout hooks only for modules that ship in this build AND that BigShip reports operational (fail-open).
		BigShip_Checkout_Address_Fill::init();
		BigShip_Checkout_Address_Intelligence::init(); // independent of Address Fill (separate entitlement)
		BigShip_Checkout_Cx_Risk::init(); // independent of both; advisory unless the merchant enables COD controls
	}

	public static function activate() {
		if ( version_compare( PHP_VERSION, BIGSHIP_CHECKOUT_MIN_PHP, '<' ) || version_compare( get_bloginfo( 'version' ), BIGSHIP_CHECKOUT_MIN_WP, '<' ) ) {
			deactivate_plugins( plugin_basename( BIGSHIP_CHECKOUT_FILE ) );
			wp_die(
				esc_html__( 'BigShip Checkout requires PHP 7.4+ and WordPress 6.2+.', 'bigship-checkout' ),
				esc_html__( 'Plugin activation failed', 'bigship-checkout' ),
				array( 'back_link' => true )
			);
		}
		BigShip_Checkout_Installation::uid();
		// Best-effort registration (short timeout). Activation never depends on BigShip being reachable.
		if ( BigShip_Checkout_Api_Client::base_url() ) {
			BigShip_Checkout_Installation::register();
		}
		if ( BigShip_Checkout_Store::is_connected() ) {
			self::schedule_heartbeat();
			BigShip_Checkout_Heartbeat::send(); // reactivation: the backend restores the previous lifecycle state
		}
	}

	public static function deactivate() {
		wp_clear_scheduled_hook( BigShip_Checkout_Heartbeat::HOOK );
		if ( BigShip_Checkout_Store::is_connected() ) {
			// Credentials are kept so reactivation resumes the connection; the backend marks the installation INACTIVE.
			BigShip_Checkout_Api_Client::request( 'POST', '/plugins/deactivation', null, array( 'timeout' => 4 ) );
		}
	}

	public static function schedule_heartbeat() {
		if ( ! wp_next_scheduled( BigShip_Checkout_Heartbeat::HOOK ) ) {
			wp_schedule_event( time() + HOUR_IN_SECONDS, 'twicedaily', BigShip_Checkout_Heartbeat::HOOK );
		}
	}
}
