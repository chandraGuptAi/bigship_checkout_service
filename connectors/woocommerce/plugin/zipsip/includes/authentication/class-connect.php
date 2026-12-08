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
 * @package Zipsip
 */

defined( 'ABSPATH' ) || exit;

final class ZipSip_Connect {

	const TRANSIENT_PREFIX = 'zipsip_connect_';

	/** Console URL to return to after a successful connection started from the Zipsip console (empty otherwise). */
	public static $return_url = '';

	private static function b64url( $bytes ) {
		return rtrim( strtr( base64_encode( $bytes ), '+/', '-_' ), '=' );
	}

	public static function pkce_challenge( $verifier ) {
		return self::b64url( hash( 'sha256', $verifier, true ) );
	}

	public static function redirect_uri() {
		// Must equal site identity + fixed callback path; the backend rejects anything else.
		return ZipSip_Api_Client::site_identity() . '/wp-admin/admin.php?page=zipsip';
	}

	/** @return string|WP_Error URL to send the admin's browser to. */
	public static function start( $return_url = '' ) {
		$reg = ZipSip_Installation::register();
		if ( 201 !== $reg['status'] ) {
			return new WP_Error( 'zipsip_unreachable', self::describe_failure( $reg ) );
		}
		$verifier = self::b64url( random_bytes( 48 ) );
		$state    = self::b64url( random_bytes( 32 ) );
		$res      = ZipSip_Api_Client::request(
			'POST',
			'/connect/initiate',
			array(
				'installation_uid'      => ZipSip_Installation::uid(),
				'site_url'              => ZipSip_Api_Client::site_identity(),
				'redirect_uri'          => self::redirect_uri(),
				'code_challenge'        => self::pkce_challenge( $verifier ),
				'code_challenge_method' => 'S256',
				'state'                 => $state,
				'environment'           => ZipSip_Installation::environment(),
			),
			array( 'auth' => false )
		);
		if ( 201 !== $res['status'] || empty( $res['body']['authorize_url'] ) ) {
			return new WP_Error( 'zipsip_initiate_failed', self::describe_failure( $res ) );
		}
		$url = (string) $res['body']['authorize_url'];
		if ( ! self::is_allowed_authorize_url( $url ) ) {
			return new WP_Error( 'zipsip_bad_authorize_url', __( 'Zipsip returned an unexpected authorisation address. Connection aborted.', 'zipsip' ) );
		}
		set_transient(
			self::TRANSIENT_PREFIX . hash( 'sha256', $state ),
			array(
				'verifier' => $verifier,
				'user_id'  => get_current_user_id(),
				// Where to send the admin after approval: only the Zipsip console host(s), never an arbitrary URL.
				'return'   => ( $return_url && self::is_allowed_authorize_url( $return_url ) ) ? $return_url : '',
			),
			10 * MINUTE_IN_SECONDS
		);
		return $url;
	}

	/** Only send admins to the Zipsip consent screen host(s), never to an arbitrary URL. */
	private static function is_allowed_authorize_url( $url ) {
		$parts  = wp_parse_url( $url );
		$scheme = isset( $parts['scheme'] ) ? $parts['scheme'] : '';
		$host   = isset( $parts['host'] ) ? strtolower( $parts['host'] ) : '';
		$allowed = array( strtolower( (string) wp_parse_url( ZipSip_Api_Client::base_url(), PHP_URL_HOST ) ) );
		$hosts   = defined( 'ZIPSIP_CONNECT_HOSTS' ) ? (string) ZIPSIP_CONNECT_HOSTS : ( defined( 'ZIPSIP_DEFAULT_CONNECT_HOSTS' ) ? (string) ZIPSIP_DEFAULT_CONNECT_HOSTS : '' );
		$allowed = array_filter( array_merge( $allowed, array_map( 'trim', explode( ',', strtolower( $hosts ) ) ) ) );
		if ( ! in_array( $host, $allowed, true ) ) {
			return false;
		}
		// HTTPS only. Plain HTTP is accepted for a loopback console (the merchant's own machine, test builds) or when
		// explicitly enabled for local development.
		$loopback = in_array( $host, array( 'localhost', '127.0.0.1' ), true );
		return 'https' === $scheme || ( 'http' === $scheme && ( $loopback || ZipSip_Api_Client::allow_http() ) );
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
			return new WP_Error( 'zipsip_state', __( 'The connection attempt expired or did not start here. Please try again.', 'zipsip' ) );
		}
		if ( $error ) {
			return new WP_Error( 'zipsip_denied', __( 'The connection was not authorised in Zipsip.', 'zipsip' ) );
		}
		$res = ZipSip_Api_Client::request(
			'POST',
			'/connect/token',
			array(
				'grant_type'       => 'authorization_code',
				'code'             => $code,
				'code_verifier'    => $pending['verifier'],
				'installation_uid' => ZipSip_Installation::uid(),
				'redirect_uri'     => self::redirect_uri(),
			),
			array( 'auth' => false )
		);
		if ( 200 !== $res['status'] ) {
			return new WP_Error( 'zipsip_token', self::describe_failure( $res ) );
		}
		ZipSip_Api_Client::store_tokens( $res['body'] );
		self::$return_url = isset( $pending['return'] ) ? (string) $pending['return'] : '';
		ZipSip_Store::update_state(
			array(
				'connection_status' => 'connected',
				'connected_at'      => time(),
				'last_error'        => null,
			)
		);
		ZipSip_Plugin::schedule_heartbeat();
		ZipSip_Sync::run_activation_flow();
		return true;
	}

	/** Disconnect: revoke server-side first (best effort), then always forget local credentials. */
	public static function disconnect() {
		if ( ZipSip_Store::is_connected() ) {
			ZipSip_Api_Client::request( 'POST', '/connect/revoke', null, array( 'timeout' => 5 ) );
		}
		ZipSip_Store::clear_credentials();
		ZipSip_Store::update_state(
			array(
				'connection_status' => 'disconnected',
				'entitlements'      => null,
				'config'            => null,
				'entitlements_etag' => null,
				'config_etag'       => null,
				'installation_status' => 'DISCONNECTED',
			)
		);
		wp_clear_scheduled_hook( ZipSip_Heartbeat::HOOK );
	}

	private static function describe_failure( array $res ) {
		if ( 'not_configured' === $res['error'] ) {
			return __( 'Zipsip API endpoint is not configured.', 'zipsip' );
		}
		if ( 'unreachable' === $res['error'] ) {
			$msg = __( 'Zipsip could not be reached. Your normal checkout is unaffected; try again later.', 'zipsip' );
			if ( ! empty( $res['detail'] ) ) {
				/* translators: %s: network error reported by WordPress, e.g. "cURL error 28: Connection timed out". */
				$msg .= ' ' . sprintf( __( 'Reason: %s', 'zipsip' ), $res['detail'] );
			}
			return $msg;
		}
		$code = ZipSip_Api_Client::error_code( $res );
		/* translators: %s: error code from Zipsip. */
		return sprintf( __( 'Zipsip returned an error (%s).', 'zipsip' ), $code ? $code : (string) $res['status'] );
	}
}
