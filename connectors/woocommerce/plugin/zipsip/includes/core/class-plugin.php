<?php
/**
 * Bootstrap and lifecycle hooks.
 *
 * @package ZipSip
 */

defined( 'ABSPATH' ) || exit;

final class ZipSip_Plugin {

	public static function boot() {
		add_action( ZipSip_Heartbeat::HOOK, array( 'ZipSip_Heartbeat', 'run_cron' ) );
		add_action( 'admin_init', array( 'ZipSip_Installation', 'detect_site_change' ) );
		add_action( 'zipsip_resync', array( 'ZipSip_Sync', 'sync' ) );
		if ( is_admin() ) {
			ZipSip_Admin::init();
		}
		// Checkout hooks only for modules that ship in this build AND that ZipSip reports operational (fail-open).
		ZipSip_Address_Fill::init();
		ZipSip_Address_Intelligence::init(); // independent of Address Fill (separate entitlement)
		ZipSip_Cx_Risk::init(); // independent of both; advisory unless the merchant enables COD controls
	}

	public static function activate() {
		if ( version_compare( PHP_VERSION, ZIPSIP_MIN_PHP, '<' ) || version_compare( get_bloginfo( 'version' ), ZIPSIP_MIN_WP, '<' ) ) {
			deactivate_plugins( plugin_basename( ZIPSIP_FILE ) );
			wp_die(
				esc_html__( 'ZipSip requires PHP 7.4+ and WordPress 6.2+.', 'zipsip' ),
				esc_html__( 'Plugin activation failed', 'zipsip' ),
				array( 'back_link' => true )
			);
		}
		ZipSip_Installation::uid();
		// Best-effort registration (short timeout). Activation never depends on ZipSip being reachable.
		if ( ZipSip_Api_Client::base_url() ) {
			ZipSip_Installation::register();
		}
		if ( ZipSip_Store::is_connected() ) {
			self::schedule_heartbeat();
			ZipSip_Heartbeat::send(); // reactivation: the backend restores the previous lifecycle state
		}
	}

	public static function deactivate() {
		wp_clear_scheduled_hook( ZipSip_Heartbeat::HOOK );
		if ( ZipSip_Store::is_connected() ) {
			// Credentials are kept so reactivation resumes the connection; the backend marks the installation INACTIVE.
			ZipSip_Api_Client::request( 'POST', '/plugins/deactivation', null, array( 'timeout' => 4 ) );
		}
	}

	public static function schedule_heartbeat() {
		if ( ! wp_next_scheduled( ZipSip_Heartbeat::HOOK ) ) {
			wp_schedule_event( time() + HOUR_IN_SECONDS, 'twicedaily', ZipSip_Heartbeat::HOOK );
		}
	}
}
