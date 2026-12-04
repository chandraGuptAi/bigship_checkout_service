<?php
/**
 * Installation identity and registration.
 *
 * The installation UID is generated once per site. If the stored site URL no longer matches site_url() (staging
 * clone, migrated copy), the UID is regenerated and credentials are dropped. A copy can never reuse the original's
 * connection without re-authorisation.
 *
 * @package ZipSip
 */

defined( 'ABSPATH' ) || exit;

final class ZipSip_Installation {

	public static function uid() {
		$inst = ZipSip_Store::installation();
		if ( empty( $inst['uid'] ) ) {
			$inst = array(
				'uid'        => wp_generate_uuid4(),
				'site_url'   => ZipSip_Api_Client::site_identity(),
				'registered' => false,
			);
			ZipSip_Store::save_installation( $inst );
		}
		return $inst['uid'];
	}

	/** @return bool True when a clone or site move was detected and the connection was reset. */
	public static function detect_site_change() {
		$inst = ZipSip_Store::installation();
		if ( empty( $inst['uid'] ) || empty( $inst['site_url'] ) ) {
			return false;
		}
		if ( $inst['site_url'] === ZipSip_Api_Client::site_identity() ) {
			return false;
		}
		ZipSip_Store::clear_credentials();
		ZipSip_Store::clear_state();
		ZipSip_Store::save_installation(
			array(
				'uid'        => wp_generate_uuid4(),
				'site_url'   => ZipSip_Api_Client::site_identity(),
				'registered' => false,
			)
		);
		ZipSip_Store::notice( 'warning', __( 'This site URL changed (for example a staging copy). ZipSip credentials were removed from this copy; connect it separately if needed.', 'zipsip' ) );
		return true;
	}

	public static function environment() {
		$env = defined( 'ZIPSIP_ENVIRONMENT' ) ? (string) ZIPSIP_ENVIRONMENT : 'sandbox';
		return in_array( $env, array( 'sandbox', 'production' ), true ) ? $env : 'sandbox';
	}

	/** Register (idempotent). Sends technical facts only: no customer, order or unrelated site data. */
	public static function register() {
		$payload = array(
			'installation_uid' => self::uid(),
			'site_url'         => ZipSip_Api_Client::site_identity(),
			'environment'      => self::environment(),
			'plugin_version'   => ZIPSIP_VERSION,
			'wp_version'       => ZipSip_Requirements::wp_version(),
			'php_version'      => ZipSip_Requirements::php_version(),
			'capabilities'     => ZipSip_Requirements::capabilities(),
		);
		$wc = ZipSip_Requirements::wc_version();
		if ( $wc ) {
			$payload['wc_version'] = $wc;
		}
		$res = ZipSip_Api_Client::request( 'POST', '/plugins/installations', $payload, array( 'auth' => false, 'timeout' => 5 ) );
		if ( 201 === $res['status'] ) {
			$inst               = ZipSip_Store::installation();
			$inst['registered'] = true;
			ZipSip_Store::save_installation( $inst );
			ZipSip_Store::update_state( array( 'installation_status' => sanitize_text_field( $res['body']['status'] ) ) );
		} elseif ( 409 === $res['status'] && 'installation_site_mismatch' === ZipSip_Api_Client::error_code( $res ) ) {
			// The backend knows this UID from another site: this is a copy. Start over with a new identity.
			ZipSip_Store::save_installation( array() );
			self::uid();
			return self::register();
		}
		return $res;
	}
}
