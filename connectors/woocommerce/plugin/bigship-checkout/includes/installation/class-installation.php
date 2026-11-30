<?php
/**
 * Installation identity and registration.
 *
 * The installation UID is generated once per site. If the stored site URL no longer matches site_url() (staging
 * clone, migrated copy), the UID is regenerated and credentials are dropped. A copy can never reuse the original's
 * connection without re-authorisation.
 *
 * @package BigShipCheckout
 */

defined( 'ABSPATH' ) || exit;

final class BigShip_Checkout_Installation {

	public static function uid() {
		$inst = BigShip_Checkout_Store::installation();
		if ( empty( $inst['uid'] ) ) {
			$inst = array(
				'uid'        => wp_generate_uuid4(),
				'site_url'   => BigShip_Checkout_Api_Client::site_identity(),
				'registered' => false,
			);
			BigShip_Checkout_Store::save_installation( $inst );
		}
		return $inst['uid'];
	}

	/** @return bool True when a clone or site move was detected and the connection was reset. */
	public static function detect_site_change() {
		$inst = BigShip_Checkout_Store::installation();
		if ( empty( $inst['uid'] ) || empty( $inst['site_url'] ) ) {
			return false;
		}
		if ( $inst['site_url'] === BigShip_Checkout_Api_Client::site_identity() ) {
			return false;
		}
		BigShip_Checkout_Store::clear_credentials();
		BigShip_Checkout_Store::clear_state();
		BigShip_Checkout_Store::save_installation(
			array(
				'uid'        => wp_generate_uuid4(),
				'site_url'   => BigShip_Checkout_Api_Client::site_identity(),
				'registered' => false,
			)
		);
		BigShip_Checkout_Store::notice( 'warning', __( 'This site URL changed (for example a staging copy). BigShip credentials were removed from this copy; connect it separately if needed.', 'bigship-checkout' ) );
		return true;
	}

	public static function environment() {
		$env = defined( 'BIGSHIP_CHECKOUT_ENVIRONMENT' ) ? (string) BIGSHIP_CHECKOUT_ENVIRONMENT : 'sandbox';
		return in_array( $env, array( 'sandbox', 'production' ), true ) ? $env : 'sandbox';
	}

	/** Register (idempotent). Sends technical facts only: no customer, order or unrelated site data. */
	public static function register() {
		$payload = array(
			'installation_uid' => self::uid(),
			'site_url'         => BigShip_Checkout_Api_Client::site_identity(),
			'environment'      => self::environment(),
			'plugin_version'   => BIGSHIP_CHECKOUT_VERSION,
			'wp_version'       => BigShip_Checkout_Requirements::wp_version(),
			'php_version'      => BigShip_Checkout_Requirements::php_version(),
			'capabilities'     => BigShip_Checkout_Requirements::capabilities(),
		);
		$wc = BigShip_Checkout_Requirements::wc_version();
		if ( $wc ) {
			$payload['wc_version'] = $wc;
		}
		$res = BigShip_Checkout_Api_Client::request( 'POST', '/plugins/installations', $payload, array( 'auth' => false, 'timeout' => 5 ) );
		if ( 201 === $res['status'] ) {
			$inst               = BigShip_Checkout_Store::installation();
			$inst['registered'] = true;
			BigShip_Checkout_Store::save_installation( $inst );
			BigShip_Checkout_Store::update_state( array( 'installation_status' => sanitize_text_field( $res['body']['status'] ) ) );
		} elseif ( 409 === $res['status'] && 'installation_site_mismatch' === BigShip_Checkout_Api_Client::error_code( $res ) ) {
			// The backend knows this UID from another site: this is a copy. Start over with a new identity.
			BigShip_Checkout_Store::save_installation( array() );
			self::uid();
			return self::register();
		}
		return $res;
	}
}
