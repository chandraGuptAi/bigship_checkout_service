<?php
/**
 * Runtime compatibility checks (PHP, WordPress, WooCommerce, libsodium, HTTPS).
 *
 * @package BigShipCheckout
 */

defined( 'ABSPATH' ) || exit;

final class BigShip_Checkout_Requirements {

	/**
	 * @return array<string, array{ok: bool, label: string, detail: string}>
	 */
	public static function checks() {
		global $wp_version;
		$wc_version = defined( 'WC_VERSION' ) ? WC_VERSION : null;
		$site       = site_url();
		$is_https   = 0 === strpos( $site, 'https://' );
		return array(
			'php_compatible'       => array(
				'ok'     => version_compare( PHP_VERSION, BIGSHIP_CHECKOUT_MIN_PHP, '>=' ),
				'label'  => 'PHP ' . BIGSHIP_CHECKOUT_MIN_PHP . '+',
				'detail' => self::php_version(),
			),
			'wordpress_compatible' => array(
				'ok'     => version_compare( $wp_version, BIGSHIP_CHECKOUT_MIN_WP, '>=' ),
				'label'  => 'WordPress ' . BIGSHIP_CHECKOUT_MIN_WP . '+',
				'detail' => (string) $wp_version,
			),
			'woocommerce_active'   => array(
				'ok'     => class_exists( 'WooCommerce' ) && $wc_version && version_compare( $wc_version, BIGSHIP_CHECKOUT_MIN_WC, '>=' ),
				'label'  => 'WooCommerce ' . BIGSHIP_CHECKOUT_MIN_WC . '+ active',
				'detail' => $wc_version ? $wc_version : 'not active',
			),
			'sodium_available'     => array(
				'ok'     => function_exists( 'sodium_crypto_secretbox' ),
				'label'  => 'libsodium (credential encryption)',
				'detail' => function_exists( 'sodium_crypto_secretbox' ) ? 'available' : 'missing',
			),
			'https_site'           => array(
				'ok'     => $is_https || BigShip_Checkout_Api_Client::allow_http(),
				'label'  => 'HTTPS site URL',
				'detail' => $is_https ? 'yes' : ( BigShip_Checkout_Api_Client::allow_http() ? 'http allowed for local development only' : 'no' ),
			),
			'api_configured'       => array(
				'ok'     => (bool) BigShip_Checkout_Api_Client::base_url(),
				'label'  => 'BigShip API endpoint configured',
				'detail' => BigShip_Checkout_Api_Client::base_url() ? 'configured' : 'define BIGSHIP_CHECKOUT_API_BASE in wp-config.php',
			),
		);
	}

	public static function all_ok() {
		foreach ( self::checks() as $c ) {
			if ( ! $c['ok'] ) {
				return false;
			}
		}
		return true;
	}

	/** PHP version reduced to digits (e.g. "8.2.12"), as the backend schema expects. */
	public static function php_version() {
		return preg_match( '/^\d+\.\d+\.\d+/', PHP_VERSION, $m ) ? $m[0] : '0.0.0';
	}

	public static function wp_version() {
		global $wp_version;
		return preg_match( '/^\d+(\.\d+){0,2}/', (string) $wp_version, $m ) ? $m[0] : '0';
	}

	public static function wc_version() {
		return defined( 'WC_VERSION' ) && preg_match( '/^\d+(\.\d+){0,2}/', WC_VERSION, $m ) ? $m[0] : null;
	}

	/** Connector capabilities reported to BigShip (support, not usage). */
	public static function capabilities() {
		$hpos = false;
		if ( class_exists( '\Automattic\WooCommerce\Utilities\OrderUtil' ) ) {
			$hpos = \Automattic\WooCommerce\Utilities\OrderUtil::custom_orders_table_usage_is_enabled();
		}
		return array(
			'classic_checkout' => class_exists( 'WooCommerce' ),
			'checkout_blocks'  => class_exists( '\Automattic\WooCommerce\Blocks\Package' ),
			'hpos'             => (bool) $hpos,
		);
	}
}
