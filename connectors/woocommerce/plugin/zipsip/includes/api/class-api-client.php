<?php
/**
 * Server-side HTTP client for the Zipsip API.
 *
 * - Runs only in PHP on the WordPress server. Store credentials never reach browser JavaScript.
 * - Short timeouts, no redirects, TLS verification on. Callers treat any failure as "Zipsip unavailable" and
 *   keep normal WooCommerce behaviour.
 * - Access tokens are refreshed under a database lock: the backend treats concurrent reuse of a refresh token as
 *   theft and revokes the whole credential family.
 *
 * @package Zipsip
 */

defined( 'ABSPATH' ) || exit;

final class ZipSip_Api_Client {

	const LOCK_OPTION = 'zipsip_refresh_lock';

	public static function base_url() {
		if ( defined( 'ZIPSIP_API_BASE' ) ) {
			$base = (string) ZIPSIP_API_BASE;
		} else {
			$base = defined( 'ZIPSIP_DEFAULT_API_BASE' ) ? (string) ZIPSIP_DEFAULT_API_BASE : '';
		}
		$base = (string) apply_filters( 'zipsip_api_base', $base );
		$base = rtrim( $base, '/' );
		if ( '' === $base ) {
			return '';
		}
		$scheme = wp_parse_url( $base, PHP_URL_SCHEME );
		if ( 'https' !== $scheme && ! ( 'http' === $scheme && self::allow_http() ) ) {
			return '';
		}
		return $base;
	}

	/** Plain-HTTP API and store URLs are allowed only when explicitly enabled for local development. */
	public static function allow_http() {
		return defined( 'ZIPSIP_ALLOW_HTTP' ) && true === ZIPSIP_ALLOW_HTTP;
	}

	/** Canonical store identity sent to Zipsip: where wp-admin lives (no trailing slash). */
	public static function site_identity() {
		return untrailingslashit( site_url() );
	}

	/**
	 * @param string     $method HTTP method.
	 * @param string     $path   Path below the API base, e.g. "/plugins/heartbeat".
	 * @param array|null $body   JSON body.
	 * @param array      $opts   auth (bool), headers (array), timeout (int).
	 * @return array{status:int, body:array, headers:array, error:?string}
	 */
	public static function request( $method, $path, $body = null, array $opts = array() ) {
		$auth = ! isset( $opts['auth'] ) || $opts['auth'];
		$res  = self::send( $method, $path, $body, $opts, $auth );
		if ( $auth && 401 === $res['status'] && 'token_expired' === self::error_code( $res ) ) {
			if ( self::refresh( true ) ) {
				$res = self::send( $method, $path, $body, $opts, true );
			}
		}
		if ( $auth ) {
			self::handle_credential_errors( $res );
		}
		return $res;
	}

	public static function error_code( array $res ) {
		return isset( $res['body']['error']['code'] ) ? (string) $res['body']['error']['code'] : '';
	}

	private static function send( $method, $path, $body, array $opts, $auth ) {
		$base = self::base_url();
		if ( '' === $base ) {
			return array( 'status' => 0, 'body' => array(), 'headers' => array(), 'error' => 'not_configured' );
		}
		$headers = array(
			'Accept'         => 'application/json',
			'X-BigShip-Site' => self::site_identity(),
			'User-Agent'     => 'Zipsip/' . ZIPSIP_VERSION . '; WordPress/' . ZipSip_Requirements::wp_version(),
		);
		if ( null !== $body ) {
			$headers['Content-Type'] = 'application/json';
		}
		if ( $auth ) {
			$token = self::access_token();
			if ( ! $token ) {
				return array( 'status' => 0, 'body' => array(), 'headers' => array(), 'error' => 'not_connected' );
			}
			$headers['Authorization'] = 'Bearer ' . $token;
		}
		if ( ! empty( $opts['headers'] ) ) {
			$headers = array_merge( $headers, $opts['headers'] );
		}
		$response = wp_remote_request(
			$base . $path,
			array(
				'method'      => $method,
				'headers'     => $headers,
				'body'        => null !== $body ? wp_json_encode( $body ) : null,
				'timeout'     => isset( $opts['timeout'] ) ? (int) $opts['timeout'] : 8,
				'redirection' => 0,
				'sslverify'   => true,
			)
		);
		if ( is_wp_error( $response ) ) {
			// Keep the transport reason (e.g. "cURL error 28: timed out", "cURL error 60: SSL certificate problem") for the admin.
			$detail = substr( sanitize_text_field( $response->get_error_message() ), 0, 200 );
			return array( 'status' => 0, 'body' => array(), 'headers' => array(), 'error' => 'unreachable', 'detail' => $detail );
		}
		$decoded = json_decode( (string) wp_remote_retrieve_body( $response ), true );
		return array(
			'status'  => (int) wp_remote_retrieve_response_code( $response ),
			'body'    => is_array( $decoded ) ? $decoded : array(),
			'headers' => wp_remote_retrieve_headers( $response )->getAll(),
			'error'   => null,
		);
	}

	private static function access_token() {
		$c = ZipSip_Store::credentials();
		if ( ! $c ) {
			return null;
		}
		if ( empty( $c['access_token'] ) || (int) $c['access_expires_at'] - 60 <= time() ) {
			if ( ! self::refresh( false ) ) {
				return null;
			}
			$c = ZipSip_Store::credentials();
		}
		return $c ? $c['access_token'] : null;
	}

	/**
	 * Rotate the refresh token. Serialised with an atomic add_option() lock so two PHP workers never present the
	 * same refresh token (which the backend would treat as reuse and revoke).
	 */
	public static function refresh( $force ) {
		$c = ZipSip_Store::credentials();
		if ( ! $c ) {
			return false;
		}
		$lock = get_option( self::LOCK_OPTION );
		if ( $lock && (int) $lock < time() - 30 ) {
			delete_option( self::LOCK_OPTION ); // stale lock from a crashed request
		}
		if ( ! add_option( self::LOCK_OPTION, (string) time(), '', false ) ) {
			// Another worker is refreshing. Wait briefly, then reuse whatever it stored.
			usleep( 1500000 );
			$fresh = ZipSip_Store::credentials();
			return $fresh && (int) $fresh['access_expires_at'] - 60 > time();
		}
		try {
			$c = ZipSip_Store::credentials(); // re-read under the lock
			if ( ! $force && $c && (int) $c['access_expires_at'] - 60 > time() ) {
				return true;
			}
			$inst = ZipSip_Store::installation();
			$res  = self::send(
				'POST',
				'/connect/refresh',
				array(
					'grant_type'       => 'refresh_token',
					'refresh_token'    => $c['refresh_token'],
					'installation_uid' => isset( $inst['uid'] ) ? $inst['uid'] : '',
					'site_url'         => self::site_identity(),
				),
				array(),
				false
			);
			if ( 200 !== $res['status'] ) {
				self::handle_credential_errors( $res );
				return false;
			}
			self::store_tokens( $res['body'], $c );
			return true;
		} finally {
			delete_option( self::LOCK_OPTION );
		}
	}

	public static function store_tokens( array $t, array $previous = array() ) {
		ZipSip_Store::save_credentials(
			array(
				'store_id'          => sanitize_text_field( $t['store_id'] ),
				'environment'       => sanitize_key( $t['environment'] ),
				'access_token'      => (string) $t['access_token'],
				'access_expires_at' => time() + (int) $t['expires_in'],
				'refresh_token'     => (string) $t['refresh_token'],
				'webhook_secret'    => isset( $t['webhook_secret'] ) ? (string) $t['webhook_secret'] : ( isset( $previous['webhook_secret'] ) ? $previous['webhook_secret'] : '' ),
			)
		);
	}

	/** Server-side revocation, reuse detection or clone detection: drop local credentials and ask for a reconnect. */
	private static function handle_credential_errors( array $res ) {
		$code = self::error_code( $res );
		if ( in_array( $code, array( 'token_revoked', 'refresh_token_reused', 'site_mismatch', 'invalid_grant', 'installation_suspended', 'installation_disconnected' ), true ) ) {
			ZipSip_Store::clear_credentials();
			ZipSip_Store::update_state( array( 'connection_status' => 'disconnected', 'last_error' => $code ) );
			ZipSip_Store::notice( 'warning', __( 'Zipsip disconnected this store. Reconnect to restore Zipsip features. Normal checkout is unaffected.', 'zipsip' ) );
		}
	}
}
