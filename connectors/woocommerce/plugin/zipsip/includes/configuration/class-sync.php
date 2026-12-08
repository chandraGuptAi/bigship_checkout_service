<?php
/**
 * Entitlement and remote-configuration synchronisation (conditional GET with ETags), plus the integration
 * checklist that leads to activation.
 *
 * The server is the source of truth for entitlements. Local WordPress settings cannot grant or enable anything.
 *
 * @package Zipsip
 */

defined( 'ABSPATH' ) || exit;

final class ZipSip_Sync {

	/** @return array{ok: bool, entitlements: string, config: string} Outcome per resource (updated | unchanged | failed). */
	public static function sync() {
		$creds = ZipSip_Store::credentials();
		if ( ! $creds ) {
			return array( 'ok' => false, 'entitlements' => 'failed', 'config' => 'failed' );
		}
		$store_id = rawurlencode( $creds['store_id'] );
		$state    = ZipSip_Store::state();
		$out      = array( 'ok' => true );
		foreach ( array( 'entitlements' => "/stores/{$store_id}/entitlements", 'config' => "/stores/{$store_id}/config" ) as $name => $path ) {
			$etag    = isset( $state[ $name . '_etag' ] ) && ! empty( $state[ $name ] ) ? $state[ $name . '_etag' ] : null;
			$headers = $etag ? array( 'If-None-Match' => $etag ) : array();
			$res     = ZipSip_Api_Client::request( 'GET', $path, null, array( 'headers' => $headers ) );
			if ( 304 === $res['status'] ) {
				$out[ $name ] = 'unchanged';
			} elseif ( 200 === $res['status'] ) {
				$etag_header = isset( $res['headers']['etag'] ) ? $res['headers']['etag'] : null;
				ZipSip_Store::update_state(
					array(
						$name           => $res['body'],
						$name . '_etag' => is_array( $etag_header ) ? end( $etag_header ) : $etag_header,
					)
				);
				$out[ $name ] = 'updated';
			} else {
				$out[ $name ] = 'failed';
				$out['ok']    = false;
			}
		}
		if ( $out['ok'] ) {
			$state = ZipSip_Store::state();
			ZipSip_Store::update_state(
				array(
					'last_sync_at'        => time(),
					'installation_status' => isset( $state['entitlements']['installation_status'] ) ? $state['entitlements']['installation_status'] : null,
				)
			);
		}
		return $out;
	}

	/**
	 * True when every Zipsip callback on a checkout or payment hook belongs to an active, bundled module. A module
	 * that is not operational (or not bundled) must never touch checkout. Payment availability hooks stay forbidden
	 * for every module in this release (CX Risk is not implemented), and Address Intelligence may never hook checkout
 * validation (it is advisory and must not block an order).
	 */
	public static function checkout_unaffected() {
		global $wp_filter;
		$hooks = array(
			'woocommerce_checkout_fields',
			'woocommerce_after_checkout_validation',
			'woocommerce_available_payment_gateways',
			'woocommerce_checkout_process',
			'woocommerce_store_api_checkout_update_order_from_request',
			'woocommerce_before_checkout_billing_form',
		);
		foreach ( $hooks as $hook ) {
			if ( empty( $wp_filter[ $hook ] ) ) {
				continue;
			}
			foreach ( $wp_filter[ $hook ]->callbacks as $callbacks ) {
				foreach ( $callbacks as $cb ) {
					$fn = $cb['function'];
					$id = is_array( $fn ) ? ( is_object( $fn[0] ) ? get_class( $fn[0] ) : (string) $fn[0] ) : ( is_string( $fn ) ? $fn : '' );
					if ( 0 !== stripos( $id, 'Zipsip' ) ) {
						continue;
					}
					$owners  = array( 'ZipSip_Address_Fill' => 'ADDRESS_FILL', 'ZipSip_Address_Intelligence' => 'ADDRESS_INTELLIGENCE' );
					if ( 'ZipSip_Checkout' === $id && 'woocommerce_available_payment_gateways' === $hook ) {
						continue; // merchant's own COD / prepaid switches; inert unless Zipsip Checkout is switched on
					}
					$allowed = isset( $owners[ $id ] ) && ZipSip_Modules::is_active( $owners[ $id ] )
						&& 'woocommerce_available_payment_gateways' !== $hook
						&& ! ( 'ZipSip_Address_Intelligence' === $id && in_array( $hook, array( 'woocommerce_after_checkout_validation', 'woocommerce_checkout_process' ), true ) );
					if ( ! $allowed ) {
						return false;
					}
				}
			}
		}
		return true;
	}

	/**
	 * Integration checklist then activation. Client checks are honest local observations; the server re-checks
	 * authorisation, entitlement, configuration and version before moving the installation to ACTIVE.
	 */
	public static function run_activation_flow() {
		$reqs     = ZipSip_Requirements::checks();
		$sync     = self::sync();
		$hb       = ZipSip_Heartbeat::send();
		$checks   = array(
			'php_compatible'       => $reqs['php_compatible']['ok'],
			'wordpress_compatible' => $reqs['wordpress_compatible']['ok'],
			'woocommerce_active'   => $reqs['woocommerce_active']['ok'],
			'credentials_valid'    => 'failed' !== $sync['entitlements'],
			'entitlements_synced'  => 'failed' !== $sync['entitlements'],
			'configuration_synced' => 'failed' !== $sync['config'],
			'heartbeat_sent'       => 200 === $hb['status'],
			'checkout_unaffected'  => self::checkout_unaffected(),
		);
		$res      = ZipSip_Api_Client::request( 'POST', '/plugins/activation', array( 'checks' => $checks ) );
		$activated = 200 === $res['status'] && ! empty( $res['body']['activated'] );
		ZipSip_Store::update_state(
			array(
				'last_checklist'      => array(
					'client'    => $checks,
					'server'    => isset( $res['body']['server_checks'] ) ? $res['body']['server_checks'] : array(),
					'failed'    => isset( $res['body']['failed_checks'] ) ? $res['body']['failed_checks'] : array(),
					'activated' => $activated,
					'at'        => time(),
				),
				'installation_status' => isset( $res['body']['installation_status'] ) ? $res['body']['installation_status'] : null,
			)
		);
		self::sync(); // pick up the new revision after the lifecycle change
		return $activated;
	}
}
