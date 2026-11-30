<?php
/**
 * Scheduled, authenticated heartbeat. Technical health facts only: no customer, order or unrelated site data.
 * WP-Cron depends on site traffic, so the backend treats a missed heartbeat as "stale", never as "uninstalled".
 *
 * @package BigShipCheckout
 */

defined( 'ABSPATH' ) || exit;

final class BigShip_Checkout_Heartbeat {

	const HOOK = 'bigship_checkout_heartbeat';

	/** @return array API response. */
	public static function send() {
		if ( ! BigShip_Checkout_Store::is_connected() ) {
			return array( 'status' => 0, 'body' => array(), 'headers' => array(), 'error' => 'not_connected' );
		}
		$state   = BigShip_Checkout_Store::state();
		$payload = array(
			'plugin_version'     => BIGSHIP_CHECKOUT_VERSION,
			'wp_version'         => BigShip_Checkout_Requirements::wp_version(),
			'php_version'        => BigShip_Checkout_Requirements::php_version(),
			'config_revision'    => isset( $state['config']['revision'] ) ? (int) $state['config']['revision'] : null,
			'capabilities'       => BigShip_Checkout_Requirements::capabilities(),
			'operational_status' => BigShip_Checkout_Requirements::all_ok() ? 'ok' : 'degraded',
		);
		$wc = BigShip_Checkout_Requirements::wc_version();
		if ( $wc ) {
			$payload['wc_version'] = $wc;
		}
		if ( ! empty( $state['last_sync_at'] ) ) {
			$payload['last_sync_at'] = gmdate( 'c', (int) $state['last_sync_at'] );
		}
		if ( ! empty( $state['last_error'] ) && preg_match( '/^[a-z0-9_.-]{1,64}$/', (string) $state['last_error'] ) ) {
			$payload['error_code'] = $state['last_error'];
		}
		$res = BigShip_Checkout_Api_Client::request( 'POST', '/plugins/heartbeat', $payload, array( 'timeout' => 5 ) );
		if ( 200 === $res['status'] ) {
			$changes = array(
				'last_heartbeat_at'   => time(),
				'health'              => sanitize_key( $res['body']['health'] ),
				'installation_status' => sanitize_text_field( $res['body']['installation_status'] ),
				'update'              => isset( $res['body']['update'] ) ? $res['body']['update'] : null,
			);
			BigShip_Checkout_Store::update_state( $changes );
			if ( ! empty( $res['body']['config_stale'] ) ) {
				BigShip_Checkout_Sync::sync(); // new purchase or config change: pull it without reinstalling
			}
		} else {
			BigShip_Checkout_Store::update_state( array( 'last_heartbeat_error' => $res['error'] ? $res['error'] : (string) $res['status'] ) );
		}
		return $res;
	}

	public static function run_cron() {
		self::send();
	}
}
