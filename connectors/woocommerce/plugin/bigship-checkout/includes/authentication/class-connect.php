<?php
/**
 * OAuth-style connection with PKCE (S256) and state.
 *
 * 1. start()    registers the installation and calls /connect/initiate, then redirects the admin's browser to VaaS.
 * 2. VaaS       the merchant logs in and authorises the store (MOCK VaaS in local development).
 * 3. callback() verifies state, exchanges the code server-side, stores encrypted credentials and runs the sync.
 *
 * The merchant never copies secrets and never shares a WordPress password.
 *
 * @package BigShipCheckout
 */

defined( 'ABSPATH' ) || exit;

final class BigShip_Checkout_Connect {

	const TRANSIENT_PREFIX = 'bigship_checkout_connect_';

	/** Console URL to return to after a successful connection started from the BigShip console (empty otherwise). */
	public static $return_url = '';

	private static function b64url( $bytes ) {
		return rtrim( strtr( base64_encode( $bytes ), '+/', '-_' ), '=' );
	}

	public static function pkce_challenge( $verifier ) {
		return self::b64url( hash( 'sha256', $verifier, true ) );
	}

	public static function redirect_uri() {
		// Must equal site identity + fixed callback path; the backend rejects anything else.
		return BigShip_Checkout_Api_Client::site_identity() . '/wp-admin/admin.php?page=bigship-checkout';
	}

	/** @return string|WP_Error URL to send the admin's browser to. */
	public static function start( $return_url = '' ) {
		$reg = BigShip_Checkout_Installation::register();
		if ( 201 !== $reg['status'] ) {
			return new WP_Error( 'bigship_unreachable', self::describe_failure( $reg ) );
		}
		$verifier = self::b64url( random_bytes( 48 ) );
		$state    = self::b64url( random_bytes( 32 ) );
		$res      = BigShip_Checkout_Api_Client::request(
			'POST',
			'/connect/initiate',
			array(
				'installation_uid'      => BigShip_Checkout_Installation::uid(),
				'site_url'              => BigShip_Checkout_Api_Client::site_identity(),
				'redirect_uri'          => self::redirect_uri(),
				'code_challenge'        => self::pkce_challenge( $verifier ),
				'code_challenge_method' => 'S256',
				'state'                 => $state,
				'environment'           => BigShip_Checkout_Installation::environment(),
			),
			array( 'auth' => false )
		);
		if ( 201 !== $res['status'] || empty( $res['body']['authorize_url'] ) ) {
			return new WP_Error( 'bigship_initiate_failed', self::describe_failure( $res ) );
		}
		$url = (string) $res['body']['authorize_url'];
		if ( ! self::is_allowed_authorize_url( $url ) ) {
			return new WP_Error( 'bigship_bad_authorize_url', __( 'BigShip returned an unexpected authorisation address. Connection aborted.', 'bigship-checkout' ) );
		}
		set_transient(
			self::TRANSIENT_PREFIX . hash( 'sha256', $state ),
			array(
				'verifier' => $verifier,
				'user_id'  => get_current_user_id(),
				// Where to send the admin after approval: only the BigShip console host(s), never an arbitrary URL.
				'return'   => ( $return_url && self::is_allowed_authorize_url( $return_url ) ) ? $return_url : '',
			),
			10 * MINUTE_IN_SECONDS
		);
		return $url;
	}

	/** Only send admins to the BigShip consent screen host(s), never to an arbitrary URL. */
	private static function is_allowed_authorize_url( $url ) {
		$parts  = wp_parse_url( $url );
		$scheme = isset( $parts['scheme'] ) ? $parts['scheme'] : '';
		$host   = isset( $parts['host'] ) ? strtolower( $parts['host'] ) : '';
		if ( 'https' !== $scheme && ! ( 'http' === $scheme && BigShip_Checkout_Api_Client::allow_http() ) ) {
			return false;
		}
		$allowed = array( strtolower( (string) wp_parse_url( BigShip_Checkout_Api_Client::base_url(), PHP_URL_HOST ) ) );
		if ( defined( 'BIGSHIP_CHECKOUT_CONNECT_HOSTS' ) ) {
			$allowed = array_merge( $allowed, array_map( 'trim', explode( ',', strtolower( (string) BIGSHIP_CHECKOUT_CONNECT_HOSTS ) ) ) );
		}
		return in_array( $host, array_filter( $allowed ), true );
	}

	/**
	 * Handle the browser returning from VaaS with ?code&state (or ?error&state).
	 *
	 * @return true|WP_Error|null Null if this request is not a callback.
	 */
	public static function callback() {
		// phpcs:disable WordPress.Security.NonceVerification.Recommended -- OAuth callback: the one-time state is the CSRF token.
		if ( empty( $_GET['state'] ) || ( empty( $_GET['code'] ) && empty( $_GET['error'] ) ) ) {
			return null;
		}
		$state = sanitize_text_field( wp_unslash( $_GET['state'] ) );
		$code  = isset( $_GET['code'] ) ? sanitize_text_field( wp_unslash( $_GET['code'] ) ) : '';
		$error = isset( $_GET['error'] ) ? sanitize_key( wp_unslash( $_GET['error'] ) ) : '';
		// phpcs:enable
		$key     = self::TRANSIENT_PREFIX . hash( 'sha256', $state );
		$pending = get_transient( $key );
		delete_transient( $key ); // single use, whatever happens next
		if ( ! is_array( $pending ) || (int) $pending['user_id'] !== get_current_user_id() ) {
			return new WP_Error( 'bigship_state', __( 'The connection attempt expired or did not start here. Please try again.', 'bigship-checkout' ) );
		}
		if ( $error ) {
			return new WP_Error( 'bigship_denied', __( 'The connection was not authorised in BigShip.', 'bigship-checkout' ) );
		}
		$res = BigShip_Checkout_Api_Client::request(
			'POST',
			'/connect/token',
			array(
				'grant_type'       => 'authorization_code',
				'code'             => $code,
				'code_verifier'    => $pending['verifier'],
				'installation_uid' => BigShip_Checkout_Installation::uid(),
				'redirect_uri'     => self::redirect_uri(),
			),
			array( 'auth' => false )
		);
		if ( 200 !== $res['status'] ) {
			return new WP_Error( 'bigship_token', self::describe_failure( $res ) );
		}
		BigShip_Checkout_Api_Client::store_tokens( $res['body'] );
		self::$return_url = isset( $pending['return'] ) ? (string) $pending['return'] : '';
		BigShip_Checkout_Store::update_state(
			array(
				'connection_status' => 'connected',
				'connected_at'      => time(),
				'last_error'        => null,
			)
		);
		BigShip_Checkout_Plugin::schedule_heartbeat();
		BigShip_Checkout_Sync::run_activation_flow();
		return true;
	}

	/** Disconnect: revoke server-side first (best effort), then always forget local credentials. */
	public static function disconnect() {
		if ( BigShip_Checkout_Store::is_connected() ) {
			BigShip_Checkout_Api_Client::request( 'POST', '/connect/revoke', null, array( 'timeout' => 5 ) );
		}
		BigShip_Checkout_Store::clear_credentials();
		BigShip_Checkout_Store::update_state(
			array(
				'connection_status' => 'disconnected',
				'entitlements'      => null,
				'config'            => null,
				'entitlements_etag' => null,
				'config_etag'       => null,
				'installation_status' => 'DISCONNECTED',
			)
		);
		wp_clear_scheduled_hook( BigShip_Checkout_Heartbeat::HOOK );
	}

	private static function describe_failure( array $res ) {
		if ( 'not_configured' === $res['error'] ) {
			return __( 'BigShip API endpoint is not configured.', 'bigship-checkout' );
		}
		if ( 'unreachable' === $res['error'] ) {
			return __( 'BigShip could not be reached. Your normal checkout is unaffected; try again later.', 'bigship-checkout' );
		}
		$code = BigShip_Checkout_Api_Client::error_code( $res );
		/* translators: %s: error code from BigShip. */
		return sprintf( __( 'BigShip returned an error (%s).', 'bigship-checkout' ), $code ? $code : (string) $res['status'] );
	}
}
