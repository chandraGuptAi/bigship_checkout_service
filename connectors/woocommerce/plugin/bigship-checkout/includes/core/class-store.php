<?php
/**
 * Option storage. Credentials are encrypted with libsodium using a key derived from this site's WordPress salts,
 * stored with autoload disabled, and never printed, logged or sent to the browser.
 *
 * Limitation (documented): anyone who can read both wp-config.php and the database can decrypt them.
 *
 * @package BigShipCheckout
 */

defined( 'ABSPATH' ) || exit;

final class BigShip_Checkout_Store {

	const OPT_INSTALLATION = 'bigship_checkout_installation';
	const OPT_CREDENTIALS  = 'bigship_checkout_credentials';
	const OPT_STATE        = 'bigship_checkout_state';
	const OPT_NOTICE       = 'bigship_checkout_notice';

	/** @return array{uid?: string, site_url?: string, registered?: bool} */
	public static function installation() {
		$v = get_option( self::OPT_INSTALLATION, array() );
		return is_array( $v ) ? $v : array();
	}

	public static function save_installation( array $data ) {
		update_option( self::OPT_INSTALLATION, $data, false );
	}

	/** Non-secret synchronised state: entitlements, configuration, ETags, timestamps, last results. */
	public static function state() {
		$v = get_option( self::OPT_STATE, array() );
		return is_array( $v ) ? $v : array();
	}

	public static function update_state( array $changes ) {
		update_option( self::OPT_STATE, array_merge( self::state(), $changes ), false );
	}

	public static function clear_state() {
		delete_option( self::OPT_STATE );
	}

	private static function key() {
		$material = ( defined( 'AUTH_KEY' ) ? AUTH_KEY : '' ) . '|' . ( defined( 'SECURE_AUTH_KEY' ) ? SECURE_AUTH_KEY : '' ) . '|' . wp_salt( 'auth' );
		return hash_hmac( 'sha256', 'bigship-checkout-credentials-v1', $material, true );
	}

	/** @return array|null Decrypted credentials, or null when absent or undecryptable. */
	public static function credentials() {
		$blob = get_option( self::OPT_CREDENTIALS, '' );
		if ( ! is_string( $blob ) || '' === $blob || ! function_exists( 'sodium_crypto_secretbox_open' ) ) {
			return null;
		}
		$raw = base64_decode( $blob, true );
		if ( false === $raw || strlen( $raw ) <= SODIUM_CRYPTO_SECRETBOX_NONCEBYTES ) {
			return null;
		}
		$nonce = substr( $raw, 0, SODIUM_CRYPTO_SECRETBOX_NONCEBYTES );
		$plain = sodium_crypto_secretbox_open( substr( $raw, SODIUM_CRYPTO_SECRETBOX_NONCEBYTES ), $nonce, self::key() );
		if ( false === $plain ) {
			return null; // Salts changed (or DB copied to another site): credentials unusable, so reconnect.
		}
		$data = json_decode( $plain, true );
		return is_array( $data ) ? $data : null;
	}

	public static function save_credentials( array $creds ) {
		$nonce = random_bytes( SODIUM_CRYPTO_SECRETBOX_NONCEBYTES );
		$box   = sodium_crypto_secretbox( wp_json_encode( $creds ), $nonce, self::key() );
		update_option( self::OPT_CREDENTIALS, base64_encode( $nonce . $box ), false );
	}

	public static function clear_credentials() {
		delete_option( self::OPT_CREDENTIALS );
	}

	public static function is_connected() {
		$c = self::credentials();
		return is_array( $c ) && ! empty( $c['refresh_token'] ) && ! empty( $c['store_id'] );
	}

	public static function notice( $type, $message ) {
		update_option( self::OPT_NOTICE, array( 'type' => $type, 'message' => $message ), false );
	}

	public static function pop_notice() {
		$n = get_option( self::OPT_NOTICE );
		delete_option( self::OPT_NOTICE );
		return is_array( $n ) ? $n : null;
	}
}
