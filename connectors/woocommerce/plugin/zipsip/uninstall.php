<?php
/**
 * Uninstall: revoke the Zipsip connection (best effort) and remove every option, transient and scheduled event.
 *
 * @package Zipsip
 */

defined( 'WP_UNINSTALL_PLUGIN' ) || exit;

require_once __DIR__ . '/includes/core/class-requirements.php';
require_once __DIR__ . '/includes/core/class-store.php';
require_once __DIR__ . '/includes/api/class-api-client.php';

if ( ! defined( 'ZIPSIP_VERSION' ) ) {
	define( 'ZIPSIP_VERSION', '0.6.1' );
}
if ( ZipSip_Store::is_connected() ) {
	ZipSip_Api_Client::request( 'POST', '/connect/revoke', null, array( 'timeout' => 5 ) );
}
foreach ( array( 'zipsip_installation', 'zipsip_credentials', 'zipsip_state', 'zipsip_notice', 'zipsip_refresh_lock', 'zipsip_checkout' ) as $option ) {
	delete_option( $option );
}
wp_clear_scheduled_hook( 'zipsip_heartbeat' );
wp_clear_scheduled_hook( 'zipsip_resync' );
global $wpdb;
// phpcs:ignore WordPress.DB.DirectDatabaseQuery -- one-off cleanup of our own transients on uninstall.
// Address Fill per-checkout state uses the "bsaf_" prefix and Address Intelligence the "bsai_" prefix (no PII: ids, flags and
// HMACs only); the order-screen flash message uses "zipsip_ai_flash_". The per-order result meta (_zipsip_address_intelligence,
// _zipsip_address_fill) is deliberately kept on orders: it holds no address, only a score, a status and Zipsip ids.
$prefixes = array( 'zipsip_', 'bsaf_', 'bsai_', 'zipsip_ai_flash_' );
foreach ( $prefixes as $prefix ) {
	$wpdb->query(
		$wpdb->prepare(
			"DELETE FROM {$wpdb->options} WHERE option_name LIKE %s OR option_name LIKE %s",
			$wpdb->esc_like( '_transient_' . $prefix ) . '%',
			$wpdb->esc_like( '_transient_timeout_' . $prefix ) . '%'
		)
	);
}
