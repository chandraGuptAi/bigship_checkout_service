<?php
/**
 * Product module registry.
 *
 * Phase 2 deliberately registers NO checkout, address, OTP or payment hooks. A module may only attach its hooks
 * when (a) the server reports it operational and (b) its implementation ships in this plugin. Neither holds for
 * any module in this release, so is_active() is always false here.
 *
 * @package BigShipCheckout
 */

defined( 'ABSPATH' ) || exit;

final class BigShip_Checkout_Modules {

	/** Implementations bundled in this plugin build. Empty until Phases 3-5. */
	const IMPLEMENTED = array();

	public static function definitions() {
		return array(
			'ADDRESS_FILL'         => array(
				'name'        => __( 'Address Fill', 'bigship-checkout' ),
				'description' => __( 'Phone and OTP recognition with consented saved-address retrieval and basic address assistance.', 'bigship-checkout' ),
			),
			'ADDRESS_INTELLIGENCE' => array(
				'name'        => __( 'Address Intelligence', 'bigship-checkout' ),
				'description' => __( 'Address quality scoring with reasons, verification and merchant review.', 'bigship-checkout' ),
			),
			'CX_RISK'              => array(
				'name'        => __( 'CX Risk', 'bigship-checkout' ),
				'description' => __( 'Explainable order risk with merchant-configured COD and prepaid policies.', 'bigship-checkout' ),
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

	/** Never true in Phase 2: no module code ships, whatever the server says. */
	public static function is_active( $code ) {
		if ( ! in_array( $code, self::IMPLEMENTED, true ) ) {
			return false;
		}
		$state = BigShip_Checkout_Store::state();
		return ! empty( $state['entitlements']['products'][ $code ]['operational'] );
	}
}
