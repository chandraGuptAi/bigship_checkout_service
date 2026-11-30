<?php
/**
 * Uninstall: revoke the BigShip connection (best effort) and remove every option, transient and scheduled event.
 *
 * @package BigShipCheckout
 */

defined( 'WP_UNINSTALL_PLUGIN' ) || exit;

require_once __DIR__ . '/includes/core/class-requirements.php';
require_once __DIR__ . '/includes/core/class-store.php';
require_once __DIR__ . '/includes/api/class-api-client.php';

if ( ! defined( 'BIGSHIP_CHECKOUT_VERSION' ) ) {
	define( 'BIGSHIP_CHECKOUT_VERSION', '0.1.0' );
}
if ( BigShip_Checkout_Store::is_connected() ) {
	BigShip_Checkout_Api_Client::request( 'POST', '/connect/revoke', null, array( 'timeout' => 5 ) );
}
foreach ( array( 'bigship_checkout_installation', 'bigship_checkout_credentials', 'bigship_checkout_state', 'bigship_checkout_notice', 'bigship_checkout_refresh_lock' ) as $option ) {
	delete_option( $option );
}
wp_clear_scheduled_hook( 'bigship_checkout_heartbeat' );
global $wpdb;
// phpcs:ignore WordPress.DB.DirectDatabaseQuery -- one-off cleanup of our own transients on uninstall.
$wpdb->query( $wpdb->prepare( "DELETE FROM {$wpdb->options} WHERE option_name LIKE %s OR option_name LIKE %s", '_transient_bigship_checkout_%', '_transient_timeout_bigship_checkout_%' ) );
