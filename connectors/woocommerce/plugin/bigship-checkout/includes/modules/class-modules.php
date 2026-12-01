<?php
/**
 * Product module registry.
 *
 * A module may only attach checkout hooks when (a) the server reports it operational and (b) its implementation
 * ships in this plugin. Since 0.4.0 Address Fill, Address Intelligence and CX Risk all ship.
 *
 * @package BigShipCheckout
 */

defined( 'ABSPATH' ) || exit;

final class BigShip_Checkout_Modules {

	/** Implementations bundled in this plugin build. */
	const IMPLEMENTED = array( 'ADDRESS_FILL', 'ADDRESS_INTELLIGENCE', 'CX_RISK' );

	public static function definitions() {
		return array(
			'ADDRESS_FILL'         => array(
				'name'        => __( 'Address Fill', 'bigship-checkout' ),
				'description' => __( 'Phone and OTP recognition with consented saved-address retrieval and basic address assistance.', 'bigship-checkout' ),
			),
			'ADDRESS_INTELLIGENCE' => array(
				'name'        => __( 'Address Intelligence', 'bigship-checkout' ),
				'description' => __( 'Advisory address quality feedback at checkout (customer-confirmed suggestions) and order address review for the merchant. Never blocks checkout or holds orders.', 'bigship-checkout' ),
			),
			'CX_RISK'              => array(
				'name'        => __( 'CX Risk', 'bigship-checkout' ),
				'description' => __( 'Explainable order risk from the order history of this store, with merchant-configured COD and prepaid policies. Advisory by default; COD is restricted only when you enable it.', 'bigship-checkout' ),
			),
		);
	}

	/** Server-reported status merged with local implementation availability (for display only). */
	public static function status( $code ) {
		$state = BigShip_Checkout_Store::state();
		$p     = isset( $state['entitlements']['products'][ $code ] ) ? $state['entitlements']['products'][ $code ] : null;
		$cfg   = isset( $state['config']['modules'][ $code ] ) ? $state['config']['modules'][ $code ] : null;
		return array(
			'known'                => is_array( $p ),
			'purchased'            => $p ? (bool) $p['purchased'] : false,
			'licensed'             => $p ? (bool) $p['licensed'] : false,
			'subscription_status'  => $p ? $p['subscription_status'] : null,
			'enabled'              => $cfg ? (bool) $cfg['enabled'] : false,
			'implementation_ready' => in_array( $code, self::IMPLEMENTED, true ) && $p && ! empty( $p['implementation_ready'] ),
			'reason'               => $p ? (string) $p['reason'] : 'not_synced',
			'active'               => self::is_active( $code ),
		);
	}

	/** True only for a bundled implementation that the server reports operational. */
	public static function is_active( $code ) {
		if ( ! in_array( $code, self::IMPLEMENTED, true ) ) {
			return false;
		}
		$state = BigShip_Checkout_Store::state();
		return ! empty( $state['entitlements']['products'][ $code ]['operational'] );
	}
}
