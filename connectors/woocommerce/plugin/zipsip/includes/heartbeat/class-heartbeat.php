<?php
/**
 * Scheduled, authenticated heartbeat. Technical health facts only: no customer, order or unrelated site data.
 * WP-Cron depends on site traffic, so the backend treats a missed heartbeat as "stale", never as "uninstalled".
 *
 * @package ZipSip
 */

defined( 'ABSPATH' ) || exit;

final class ZipSip_Heartbeat {

	const HOOK = 'zipsip_heartbeat';

	/** @return array API response. */
	public static function send() {
		if ( ! ZipSip_Store::is_connected() ) {
			return array( 'status' => 0, 'body' => array(), 'headers' => array(), 'error' => 'not_connected' );
		}
		$state   = ZipSip_Store::state();
		$payload = array(
			'plugin_version'     => ZIPSIP_VERSION,
			'wp_version'         => ZipSip_Requirements::wp_version(),
			'php_version'        => ZipSip_Requirements::php_version(),
			'config_revision'    => isset( $state['config']['revision'] ) ? (int) $state['config']['revision'] : null,
			'capabilities'       => ZipSip_Requirements::capabilities(),
			'operational_status' => ZipSip_Requirements::all_ok() ? 'ok' : 'degraded',
		);
		$wc = ZipSip_Requirements::wc_version();
		if ( $wc ) {
			$payload['wc_version'] = $wc;
		}
		if ( ! empty( $state['last_sync_at'] ) ) {
			$payload['last_sync_at'] = gmdate( 'c', (int) $state['last_sync_at'] );
		}
		if ( ! empty( $state['last_error'] ) && preg_match( '/^[a-z0-9_.-]{1,64}$/', (string) $state['last_error'] ) ) {
			$payload['error_code'] = $state['last_error'];
		}
		$res = ZipSip_Api_Client::request( 'POST', '/plugins/heartbeat', $payload, array( 'timeout' => 5 ) );
		if ( 200 === $res['status'] ) {
			$changes = array(
				'last_heartbeat_at'   => time(),
				'health'              => sanitize_key( $res['body']['health'] ),
				'installation_status' => sanitize_text_field( $res['body']['installation_status'] ),
				'update'              => isset( $res['body']['update'] ) ? $res['body']['update'] : null,
			);
			ZipSip_Store::update_state( $changes );
			if ( ! empty( $res['body']['config_stale'] ) ) {
				ZipSip_Sync::sync(); // new purchase or config change: pull it without reinstalling
			}
		} else {
			ZipSip_Store::update_state( array( 'last_heartbeat_error' => $res['error'] ? $res['error'] : (string) $res['status'] ) );
		}
		return $res;
	}

	public static function run_cron() {
		self::send();
	}
}
