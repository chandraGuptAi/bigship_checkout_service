<?php
/**
 * Address Fill checkout integration (Classic Checkout and Checkout Blocks).
 *
 * Security model (docs/WOOCOMMERCE_ADDRESS_FILL.md):
 * - The shopper's browser talks only to this WordPress site. Every Zipsip call is server-to-server with the store
 *   credential; no Zipsip credential or customer session token ever reaches JavaScript.
 * - The Zipsip customer session lives in an HttpOnly, SameSite=Lax cookie, encrypted with a key derived from this
 *   site's salts. A second HttpOnly cookie identifies the checkout; Zipsip only ever sees an HMAC of it.
 * - REST calls need a CSRF token bound to that checkout cookie, plus a same-origin Origin header when present.
 * - Hooks are registered only when the entitlement, server configuration, connector capability and backend health
 *   allow it. Every failure path leaves the normal WooCommerce checkout untouched (fail-open).
 *
 * @package Zipsip
 */

defined( 'ABSPATH' ) || exit;

final class ZipSip_Address_Fill {

	const NS             = 'zipsip/v1';
	const CS_COOKIE      = 'zipsip_af_cs';
	const SESSION_COOKIE = 'zipsip_af';
	const BACKOFF        = 'zipsip_af_backoff';
	const STATE_TTL      = 7200;
	const CALL_TIMEOUT   = 5;

	/** Whether Address Fill may run at all on this request (all gates). */
	public static function should_run() {
		if ( ! ZipSip_Store::is_connected() || ! ZipSip_Modules::is_active( 'ADDRESS_FILL' ) ) {
			return false;
		}
		$settings = self::settings();
		if ( empty( $settings['otp_login'] ) ) {
			return false;
		}
		return ! get_transient( self::BACKOFF );
	}

	/** Server-validated Address Fill settings from the synchronised configuration document. */
	public static function settings() {
		$state = ZipSip_Store::state();
		$m     = isset( $state['config']['modules']['ADDRESS_FILL'] ) ? $state['config']['modules']['ADDRESS_FILL'] : array();
		if ( empty( $m['operational'] ) || empty( $m['enabled'] ) ) {
			return array();
		}
		return isset( $m['settings'] ) && is_array( $m['settings'] ) ? $m['settings'] : array();
	}

	public static function init() {
		if ( ! self::should_run() ) {
			return;
		}
		add_action( 'rest_api_init', array( __CLASS__, 'routes' ) );
		$caps = ZipSip_Requirements::capabilities();
		add_action( 'template_redirect', array( __CLASS__, 'ensure_checkout_cookie' ) );
		if ( ! empty( $caps['classic_checkout'] ) ) {
			add_action( 'woocommerce_before_checkout_billing_form', array( __CLASS__, 'render_classic' ), 5 );
			add_action( 'woocommerce_checkout_order_processed', array( __CLASS__, 'classic_order_processed' ), 20, 3 );
		}
		if ( ! empty( $caps['checkout_blocks'] ) ) {
			add_filter( 'render_block_woocommerce/checkout', array( __CLASS__, 'render_blocks' ), 10, 1 );
			add_action( 'woocommerce_store_api_checkout_order_processed', array( __CLASS__, 'blocks_order_processed' ), 20, 1 );
		}
	}

	// ------------------------------------------------------------------------------------------------ cookies

	private static function key( $context ) {
		$material = ( defined( 'AUTH_KEY' ) ? AUTH_KEY : '' ) . '|' . ( defined( 'SECURE_AUTH_KEY' ) ? SECURE_AUTH_KEY : '' ) . '|' . wp_salt( 'auth' );
		return hash_hmac( 'sha256', $context, $material, true );
	}

	private static function set_cookie( $name, $value, $expires ) {
		$opts = array(
			'expires'  => (int) $expires,
			'path'     => COOKIEPATH ? COOKIEPATH : '/',
			'domain'   => COOKIE_DOMAIN ? COOKIE_DOMAIN : '',
			'secure'   => is_ssl(),
			'httponly' => true,
			'samesite' => 'Lax',
		);
		if ( ! headers_sent() ) {
			setcookie( $name, $value, $opts );
		}
		$_COOKIE[ $name ] = $value;
	}

	private static function is_checkout_page() {
		if ( function_exists( 'is_checkout' ) && is_checkout() ) {
			return true;
		}
		$post = get_post();
		return $post && ( has_shortcode( (string) $post->post_content, 'woocommerce_checkout' ) || has_block( 'woocommerce/checkout', $post ) );
	}

	/** Per-checkout identifier: random, HttpOnly, never readable by page JavaScript. */
	public static function ensure_checkout_cookie() {
		if ( self::is_checkout_page() && ! self::checkout_id() ) {
			self::set_cookie( self::CS_COOKIE, rtrim( strtr( base64_encode( random_bytes( 32 ) ), '+/', '-_' ), '=' ), 0 );
		}
	}

	private static function checkout_id() {
		$v = isset( $_COOKIE[ self::CS_COOKIE ] ) ? (string) wp_unslash( $_COOKIE[ self::CS_COOKIE ] ) : ''; // phpcs:ignore WordPress.Security.ValidatedSanitizedInput.InputNotSanitized -- validated by regex.
		return preg_match( '/^[A-Za-z0-9_-]{40,64}$/', $v ) ? $v : '';
	}

	/** What Zipsip receives as the checkout binding: an HMAC of the cookie, never the cookie itself. */
	private static function checkout_binding( $cs ) {
		return rtrim( strtr( base64_encode( hash_hmac( 'sha256', 'cs|' . $cs, self::key( 'zipsip-af-binding-v1' ), true ) ), '+/', '-_' ), '=' );
	}

	public static function csrf_token( $cs, $tick = null ) {
		$tick = null === $tick ? (int) floor( time() / 43200 ) : (int) $tick;
		return hash_hmac( 'sha256', 'bsaf|' . $cs . '|' . $tick, wp_salt( 'nonce' ) );
	}

	/** Customer session token from the encrypted cookie, or null. */
	private static function session() {
		$blob = isset( $_COOKIE[ self::SESSION_COOKIE ] ) ? (string) wp_unslash( $_COOKIE[ self::SESSION_COOKIE ] ) : ''; // phpcs:ignore WordPress.Security.ValidatedSanitizedInput.InputNotSanitized -- authenticated decryption below.
		$raw  = '' !== $blob ? base64_decode( strtr( $blob, '-_', '+/' ), true ) : false;
		if ( false === $raw || strlen( $raw ) <= SODIUM_CRYPTO_SECRETBOX_NONCEBYTES ) {
			return null;
		}
		$plain = sodium_crypto_secretbox_open( substr( $raw, SODIUM_CRYPTO_SECRETBOX_NONCEBYTES ), substr( $raw, 0, SODIUM_CRYPTO_SECRETBOX_NONCEBYTES ), self::key( 'zipsip-af-session-v1' ) );
		$data  = false !== $plain ? json_decode( $plain, true ) : null;
		if ( ! is_array( $data ) || empty( $data['t'] ) || (int) $data['e'] <= time() ) {
			return null;
		}
		return $data;
	}

	/**
	 * Keyed hash of a 10-digit Indian mobile, or '' when the input is not one. Lets a returning shopper on the same
	 * device be recognised by number without keeping the number itself anywhere (cookie or transient).
	 */
	private static function phone_hash( $phone ) {
		$digits = substr( preg_replace( '/\D/', '', (string) $phone ), -10 );
		return preg_match( '/^[6-9]\d{9}$/', $digits ) ? hash_hmac( 'sha256', 'phone|' . $digits, self::key( 'zipsip-af-phone-v1' ) ) : '';
	}

	private static function store_session( $token, $expires_at_iso, $phone_hash = '', $issued = null ) {
		$exp   = strtotime( (string) $expires_at_iso );
		$exp   = $exp ? $exp : time() + 7200;
		$nonce = random_bytes( SODIUM_CRYPTO_SECRETBOX_NONCEBYTES );
		$data  = array( 't' => (string) $token, 'e' => $exp, 'i' => $issued ? $issued : time() );
		if ( '' !== (string) $phone_hash ) {
			$data['p'] = (string) $phone_hash;
		}
		$box   = sodium_crypto_secretbox( wp_json_encode( $data ), $nonce, self::key( 'zipsip-af-session-v1' ) );
		self::set_cookie( self::SESSION_COOKIE, rtrim( strtr( base64_encode( $nonce . $box ), '+/', '-_' ), '=' ), $exp );
	}

	private static function clear_session() {
		self::set_cookie( self::SESSION_COOKIE, '', time() - 3600 );
		unset( $_COOKIE[ self::SESSION_COOKIE ] );
	}

	// --------------------------------------------------------------------------------- per-checkout state

	private static function state_key( $cs ) {
		return 'bsaf_' . substr( hash_hmac( 'sha256', $cs, self::key( 'zipsip-af-state-v1' ) ), 0, 40 );
	}

	private static function get_state( $cs ) {
		$v = $cs ? get_transient( self::state_key( $cs ) ) : false;
		return is_array( $v ) ? $v : array();
	}

	private static function put_state( $cs, array $changes ) {
		set_transient( self::state_key( $cs ), array_merge( self::get_state( $cs ), $changes ), self::STATE_TTL );
	}

	// -------------------------------------------------------------------------------------------- rendering

	private static function enqueue( $mode ) {
		$cs = self::checkout_id();
		if ( ! $cs ) {
			return false; // no checkout cookie (e.g. page cache served without template_redirect): stay out of the way
		}
		$base = plugins_url( 'assets/', ZIPSIP_FILE );
		wp_enqueue_style( 'zipsip-af', $base . 'address-fill.css', array(), ZipSip_Plugin::asset_version( 'assets/address-fill.css' ) );
		wp_enqueue_script( 'zipsip-af', $base . 'address-fill.js', 'blocks' === $mode ? array( 'wp-data' ) : array( 'jquery' ), ZipSip_Plugin::asset_version( 'assets/address-fill.js' ), true );
		$settings = self::settings();
		wp_add_inline_script(
			'zipsip-af',
			'window.ZipSipAF = ' . wp_json_encode(
				array(
					'rest'       => esc_url_raw( rest_url( self::NS . '/af/' ) ),
					'token'      => self::csrf_token( $cs ),
					'mode'       => $mode,
					'hasSession' => null !== self::session(),
					'retrieval'  => ! empty( $settings['saved_address_retrieval'] ),
					'store'      => wp_specialchars_decode( get_bloginfo( 'name' ), ENT_QUOTES ),
					'i18n'       => self::strings(),
				)
			) . ';',
			'before'
		);
		return true;
	}

	/**
	 * Browser configuration for Zipsip Checkout, which drives the same REST routes with its own UI. Null when Address
	 * Fill may not run on this request (same gates as the native widget).
	 */
	public static function client_config() {
		$cs = self::should_run() ? self::checkout_id() : '';
		if ( ! $cs ) {
			return null;
		}
		$settings = self::settings();
		return array(
			'rest'       => esc_url_raw( rest_url( self::NS . '/af/' ) ),
			'token'      => self::csrf_token( $cs ),
			'hasSession' => null !== self::session(),
			'retrieval'  => ! empty( $settings['saved_address_retrieval'] ),
		);
	}

	private static function container( $mode ) {
		return '<div id="zipsip-af" class="zipsip-af" data-mode="' . esc_attr( $mode ) . '" hidden></div>';
	}

	public static function render_classic() {
		if ( self::enqueue( 'classic' ) ) {
			echo self::container( 'classic' ); // phpcs:ignore WordPress.Security.EscapeOutput.OutputNotEscaped -- static markup, attribute escaped.
		}
	}

	public static function render_blocks( $content ) {
		return self::enqueue( 'blocks' ) ? self::container( 'blocks' ) . $content : $content;
	}

	public static function strings() {
		return array(
			'title'        => __( 'Fill your address faster', 'zipsip' ),
			'phone'        => __( 'Mobile number', 'zipsip' ),
			'send'         => __( 'Send code', 'zipsip' ),
			'continue'     => __( 'Continue', 'zipsip' ),
			'welcomeBack'  => __( 'Welcome back! Enter your mobile number to fill your saved address.', 'zipsip' ),
			'code'         => __( 'Enter the 6-digit code', 'zipsip' ),
			'verify'       => __( 'Verify', 'zipsip' ),
			'resend'       => __( 'Resend code', 'zipsip' ),
			'change'       => __( 'Change number', 'zipsip' ),
			'sent'         => __( 'We sent a code to your mobile number.', 'zipsip' ),
			'saved'        => __( 'Your saved addresses', 'zipsip' ),
			'use'          => __( 'Use this address', 'zipsip' ),
			'other'        => __( 'Use another saved address', 'zipsip' ),
			'manual'       => __( 'Enter a different address', 'zipsip' ),
			'none'         => __( 'No saved addresses yet. Fill in the form below.', 'zipsip' ),
			'filled'       => __( 'Address filled in. Check it and edit anything below before placing your order.', 'zipsip' ),
			'save'         => __( 'Save this address for faster checkout at this store', 'zipsip' ),
			'notice'       => __( 'We save this address for your next checkout at this store. It is stored encrypted and you can remove it any time.', 'zipsip' ),
			'signout'      => __( 'Not you? Sign out', 'zipsip' ),
			'forget'       => __( 'Forget my saved addresses', 'zipsip' ),
			'forgotten'    => __( 'Your saved addresses were removed.', 'zipsip' ),
			'invalidPhone' => __( 'Enter a valid 10-digit mobile number.', 'zipsip' ),
			'invalidCode'  => __( 'That code did not work. Check it or request a new one.', 'zipsip' ),
			'wait'         => __( 'Please wait a moment before requesting another code.', 'zipsip' ),
			'unavailable'  => __( 'Quick address fill is unavailable right now. Please continue with the form below.', 'zipsip' ),
			'default'      => __( 'Default', 'zipsip' ),
		);
	}

	// ------------------------------------------------------------------------------------------------- REST

	public static function routes() {
		$args = array( 'permission_callback' => array( __CLASS__, 'permission' ) );
		register_rest_route( self::NS, '/af/otp/send', $args + array( 'methods' => 'POST', 'callback' => array( __CLASS__, 'rest_otp_send' ) ) );
		register_rest_route( self::NS, '/af/otp/verify', $args + array( 'methods' => 'POST', 'callback' => array( __CLASS__, 'rest_otp_verify' ) ) );
		register_rest_route( self::NS, '/af/recognize', $args + array( 'methods' => 'POST', 'callback' => array( __CLASS__, 'rest_recognize' ) ) );
		register_rest_route( self::NS, '/af/addresses', $args + array( 'methods' => 'GET', 'callback' => array( __CLASS__, 'rest_addresses' ) ) );
		register_rest_route(
			self::NS,
			'/af/addresses/(?P<id>[0-9a-f-]{36})/select',
			$args + array( 'methods' => 'POST', 'callback' => array( __CLASS__, 'rest_select' ) )
		);
		register_rest_route( self::NS, '/af/save', $args + array( 'methods' => 'POST', 'callback' => array( __CLASS__, 'rest_save_preference' ) ) );
		register_rest_route( self::NS, '/af/logout', $args + array( 'methods' => 'POST', 'callback' => array( __CLASS__, 'rest_logout' ) ) );
		register_rest_route( self::NS, '/af/forget', $args + array( 'methods' => 'POST', 'callback' => array( __CLASS__, 'rest_forget' ) ) );
	}

	/** CSRF: token bound to the HttpOnly checkout cookie, plus same-origin Origin/Referer when the browser sends one. */
	public static function permission( WP_REST_Request $request ) {
		$cs    = self::checkout_id();
		$token = (string) $request->get_header( 'x_zipsip_af_token' );
		if ( ! $cs || '' === $token ) {
			return new WP_Error( 'zipsip_af_forbidden', 'Forbidden', array( 'status' => 403 ) );
		}
		$tick = (int) floor( time() / 43200 );
		if ( ! hash_equals( self::csrf_token( $cs, $tick ), $token ) && ! hash_equals( self::csrf_token( $cs, $tick - 1 ), $token ) ) {
			return new WP_Error( 'zipsip_af_forbidden', 'Forbidden', array( 'status' => 403 ) );
		}
		$origin = (string) $request->get_header( 'origin' );
		if ( '' !== $origin && strtolower( (string) wp_parse_url( $origin, PHP_URL_HOST ) ) !== strtolower( (string) wp_parse_url( home_url(), PHP_URL_HOST ) ) ) {
			return new WP_Error( 'zipsip_af_forbidden', 'Forbidden', array( 'status' => 403 ) );
		}
		return true;
	}

	private static function shopper_ip() {
		return class_exists( 'WC_Geolocation' ) ? (string) WC_Geolocation::get_ip_address() : '';
	}

	/** Server-to-server call with the store credential and, when present, the customer session. */
	private static function call( $method, $path, $body = null, $with_session = true ) {
		$headers = array();
		$ip      = self::shopper_ip();
		if ( $ip ) {
			$headers['X-BigShip-Shopper-IP'] = $ip;
		}
		$s = $with_session ? self::session() : null;
		if ( $s ) {
			$headers['X-BigShip-Customer-Session'] = $s['t'];
		}
		$res = ZipSip_Api_Client::request( $method, $path, $body, array( 'timeout' => self::CALL_TIMEOUT, 'headers' => $headers ) );
		$code = ZipSip_Api_Client::error_code( $res );
		if ( 0 === $res['status'] || $res['status'] >= 500 ) {
			set_transient( self::BACKOFF, 1, 60 ); // circuit breaker: hide the widget on the next page loads
		}
		if ( 401 === $res['status'] && 'customer_session_invalid' === $code ) {
			self::clear_session();
		}
		if ( 403 === $res['status'] && in_array( $code, array( 'entitlement_required', 'feature_disabled' ), true ) ) {
			// The server says no: stop offering the widget now and pick up the new state on the next sync.
			$state = ZipSip_Store::state();
			if ( isset( $state['entitlements']['products']['ADDRESS_FILL'] ) ) {
				$state['entitlements']['products']['ADDRESS_FILL']['operational'] = false;
				ZipSip_Store::update_state( array( 'entitlements' => $state['entitlements'] ) );
			}
			if ( ! wp_next_scheduled( 'zipsip_resync' ) ) {
				wp_schedule_single_event( time() + 5, 'zipsip_resync' );
			}
		}
		return $res;
	}

	/** Browser-facing response: our own codes and messages only; backend details never pass through. */
	private static function reply( array $res, array $ok_body = array() ) {
		$status = (int) $res['status'];
		if ( $status >= 200 && $status < 300 ) {
			return new WP_REST_Response( array_merge( array( 'ok' => true ), $ok_body ), 200 );
		}
		$code = ZipSip_Api_Client::error_code( $res );
		$map  = array(
			'otp_invalid'              => array( 400, 'invalid_code' ),
			'validation_failed'        => array( 400, 'invalid_input' ),
			'rate_limited'             => array( 429, 'rate_limited' ),
			'customer_session_invalid' => array( 401, 'session_expired' ),
			'reauthentication_required' => array( 403, 'reauthentication_required' ),
			'not_found'                => array( 404, 'not_found' ),
		);
		$out  = isset( $map[ $code ] ) ? $map[ $code ] : array( 503, 'unavailable' );
		$body = array( 'ok' => false, 'code' => $out[1], 'fallback' => 503 === $out[0] || ! empty( $res['body']['error']['fallback'] ) );
		if ( 'rate_limited' === $out[1] && isset( $res['headers']['retry-after'] ) ) {
			$body['retry_after'] = (int) ( is_array( $res['headers']['retry-after'] ) ? end( $res['headers']['retry-after'] ) : $res['headers']['retry-after'] );
		}
		return new WP_REST_Response( $body, $out[0] );
	}

	public static function rest_otp_send( WP_REST_Request $r ) {
		$cs    = self::checkout_id();
		$phone = substr( preg_replace( '/[^0-9+\s-]/', '', (string) $r->get_param( 'phone' ) ), 0, 20 );
		$res   = self::call( 'POST', '/customers/otp/send', array( 'phone' => $phone, 'checkout_session' => self::checkout_binding( $cs ), 'purpose' => 'login' ), false );
		if ( 202 === $res['status'] ) {
			self::put_state( $cs, array( 'challenge' => sanitize_text_field( $res['body']['challenge_id'] ), 'phone_hash' => self::phone_hash( $phone ) ) );
			return self::reply( array( 'status' => 200 ), array( 'resend_after_s' => (int) $res['body']['resend_after_s'], 'expires_in_s' => (int) $res['body']['expires_in_s'] ) );
		}
		return self::reply( $res );
	}

	public static function rest_otp_verify( WP_REST_Request $r ) {
		$cs    = self::checkout_id();
		$state = self::get_state( $cs );
		$code  = preg_replace( '/\D/', '', (string) $r->get_param( 'code' ) );
		if ( empty( $state['challenge'] ) || ! preg_match( '/^\d{6,8}$/', $code ) ) {
			return new WP_REST_Response( array( 'ok' => false, 'code' => 'invalid_code' ), 400 );
		}
		$res = self::call( 'POST', '/customers/otp/verify', array( 'challenge_id' => $state['challenge'], 'code' => $code, 'checkout_session' => self::checkout_binding( $cs ) ) );
		if ( 200 === $res['status'] && ! empty( $res['body']['session_token'] ) ) {
			self::store_session( $res['body']['session_token'], $res['body']['expires_at'], isset( $state['phone_hash'] ) ? $state['phone_hash'] : '' );
			self::put_state( $cs, array( 'challenge' => null, 'phone_hash' => null ) );
			return self::reply( $res, array( 'returning_customer' => ! empty( $res['body']['returning_customer'] ) ) );
		}
		return self::reply( $res );
	}

	/**
	 * Same-device returning shopper: the number they typed matches the one this device verified by OTP, so the
	 * trusted session can be used without a new OTP. Any other number (or an older cookie without the hash) gets
	 * match=false and goes through OTP. The number is compared as a keyed hash and never stored.
	 */
	public static function rest_recognize( WP_REST_Request $r ) {
		$s    = self::session();
		$hash = self::phone_hash( (string) $r->get_param( 'phone' ) );
		if ( '' === $hash ) {
			return new WP_REST_Response( array( 'ok' => false, 'code' => 'invalid_input' ), 400 );
		}
		$match = $s && ! empty( $s['p'] ) && hash_equals( (string) $s['p'], $hash );
		return new WP_REST_Response( array( 'ok' => true, 'match' => (bool) $match ), 200 );
	}

	private static function maybe_refresh_session() {
		$s = self::session();
		if ( $s && isset( $s['i'] ) && time() - (int) $s['i'] > DAY_IN_SECONDS ) {
			$res = self::call( 'POST', '/customers/session/refresh' );
			if ( 200 === $res['status'] && ! empty( $res['body']['session_token'] ) ) {
				self::store_session( $res['body']['session_token'], $res['body']['expires_at'], isset( $s['p'] ) ? $s['p'] : '' );
			}
		}
	}

	public static function rest_addresses() {
		if ( ! self::session() ) {
			return new WP_REST_Response( array( 'ok' => false, 'code' => 'session_expired' ), 401 );
		}
		self::maybe_refresh_session();
		$res = self::call( 'GET', '/address-fill/addresses' );
		if ( 200 !== $res['status'] ) {
			return self::reply( $res );
		}
		$cs = self::checkout_id();
		self::put_state(
			$cs,
			array(
				'notice'     => sanitize_text_field( $res['body']['current_notice_version'] ),
				'consent_id' => isset( $res['body']['consent']['id'] ) ? sanitize_text_field( $res['body']['consent']['id'] ) : null,
				// The merchant's plan includes saving: a new or edited address is saved after the order. The checkout shows
				// the notice next to the address list instead of a checkbox.
				'save'       => true,
			)
		);
		$items = array();
		foreach ( (array) $res['body']['items'] as $it ) {
			$items[] = array(
				'id'         => sanitize_text_field( $it['id'] ),
				'label'      => isset( $it['label'] ) ? (string) $it['label'] : '',
				'is_default' => ! empty( $it['is_default'] ),
				'name'       => (string) ( isset( $it['name'] ) ? $it['name'] : $it['name_preview'] ),
				'line1'      => (string) ( isset( $it['line1'] ) ? $it['line1'] : $it['line1_preview'] ),
				'line2'      => isset( $it['line2'] ) ? (string) $it['line2'] : '',
				'landmark'   => isset( $it['landmark'] ) ? (string) $it['landmark'] : '',
				'city'       => (string) $it['city'],
				'state'      => (string) $it['state_code'],
				'state_name' => isset( $it['state_name'] ) ? (string) $it['state_name'] : '',
				'postcode'   => (string) $it['pincode'],
			);
		}
		return self::reply( $res, array( 'items' => $items, 'has_consent' => ! empty( $res['body']['consent'] ) ) );
	}

	/** Map a Zipsip address to WooCommerce checkout field names. */
	private static function to_wc( array $a ) {
		$line2 = trim( implode( ', ', array_filter( array( isset( $a['line2'] ) ? $a['line2'] : '', isset( $a['landmark'] ) ? $a['landmark'] : '' ) ) ) );
		$phone = isset( $a['phone'] ) ? preg_replace( '/^\+91/', '', (string) $a['phone'] ) : '';
		return array(
			'first_name' => (string) $a['first_name'],
			'last_name'  => (string) ( isset( $a['last_name'] ) ? $a['last_name'] : '' ),
			'company'    => (string) ( isset( $a['company'] ) ? $a['company'] : '' ),
			'address_1'  => (string) $a['line1'],
			'address_2'  => $line2,
			'city'       => (string) $a['city'],
			'state'      => (string) $a['state_code'],
			'postcode'   => (string) $a['pincode'],
			'country'    => 'IN',
			'phone'      => $phone,
		);
	}

	/** Fingerprint of the fields we filled, to tell "used as is" from "edited" at order time (no PII stored). */
	private static function fingerprint( array $wc ) {
		$parts = array();
		foreach ( array( 'first_name', 'last_name', 'address_1', 'address_2', 'city', 'state', 'postcode' ) as $k ) {
			$parts[] = strtolower( preg_replace( '/\W+/u', '', isset( $wc[ $k ] ) ? (string) $wc[ $k ] : '' ) );
		}
		return hash_hmac( 'sha256', implode( '|', $parts ), self::key( 'zipsip-af-fp-v1' ) );
	}

	public static function rest_select( WP_REST_Request $r ) {
		$cs  = self::checkout_id();
		$id  = strtolower( (string) $r->get_param( 'id' ) );
		$res = self::call( 'POST', '/address-fill/addresses/' . rawurlencode( $id ) . '/select', array( 'checkout_session' => self::checkout_binding( $cs ) ) );
		if ( 200 !== $res['status'] ) {
			return self::reply( $res );
		}
		$wc = self::to_wc( $res['body'] );
		self::put_state( $cs, array( 'selected' => array( 'id' => $id, 'fp' => self::fingerprint( $wc ) ) ) );
		return self::reply( $res, array( 'address' => $wc ) );
	}

	public static function rest_save_preference( WP_REST_Request $r ) {
		$cs    = self::checkout_id();
		$state = self::get_state( $cs );
		$save  = (bool) $r->get_param( 'save' );
		if ( $save && empty( $state['notice'] ) ) {
			return new WP_REST_Response( array( 'ok' => false, 'code' => 'session_expired' ), 401 );
		}
		self::put_state( $cs, array( 'save' => $save ) );
		return new WP_REST_Response( array( 'ok' => true, 'save' => $save ), 200 );
	}

	public static function rest_logout() {
		if ( self::session() ) {
			self::call( 'POST', '/customers/session/revoke' );
		}
		self::clear_session();
		self::put_state( self::checkout_id(), array( 'selected' => null, 'save' => false, 'consent_id' => null ) );
		return new WP_REST_Response( array( 'ok' => true ), 200 );
	}

	public static function rest_forget() {
		$cs    = self::checkout_id();
		$state = self::get_state( $cs );
		if ( empty( $state['consent_id'] ) || ! preg_match( '/^[0-9a-f-]{36}$/', (string) $state['consent_id'] ) ) {
			return new WP_REST_Response( array( 'ok' => false, 'code' => 'not_found' ), 404 );
		}
		$res = self::call( 'DELETE', '/consents/' . rawurlencode( $state['consent_id'] ) );
		if ( 200 === $res['status'] ) {
			self::put_state( $cs, array( 'consent_id' => null, 'selected' => null, 'save' => false ) );
		}
		return self::reply( $res, array( 'erased' => isset( $res['body']['addresses_erased'] ) ? (int) $res['body']['addresses_erased'] : 0 ) );
	}

	// ----------------------------------------------------------------------------------------- order hooks

	public static function classic_order_processed( $order_id, $posted, $order = null ) {
		$order = $order instanceof WC_Order ? $order : wc_get_order( $order_id );
		if ( $order ) {
			self::after_order( $order );
		}
	}

	public static function blocks_order_processed( $order ) {
		if ( $order instanceof WC_Order ) {
			self::after_order( $order );
		}
	}

	/**
	 * Record how the address was filled and, if the customer opted in, save it. Never blocks or alters the order:
	 * every error is swallowed, and only a PII-free source marker is stored on the order (HPOS-safe API).
	 */
	public static function after_order( WC_Order $order ) {
		try {
			$cs    = self::checkout_id();
			$state = self::get_state( $cs );
			if ( ! $cs || empty( $state ) || 'IN' !== $order->get_billing_country() ) {
				return; // the widget was never used on this checkout: nothing to record
			}
			$wc      = array(
				'first_name' => $order->get_billing_first_name(),
				'last_name'  => $order->get_billing_last_name(),
				'address_1'  => $order->get_billing_address_1(),
				'address_2'  => $order->get_billing_address_2(),
				'city'       => $order->get_billing_city(),
				'state'      => $order->get_billing_state(),
				'postcode'   => $order->get_billing_postcode(),
			);
			$address = array(
				'first_name' => $wc['first_name'],
				'last_name'  => $wc['last_name'],
				'company'    => $order->get_billing_company(),
				'line1'      => $wc['address_1'],
				'line2'      => $wc['address_2'],
				'city'       => $wc['city'],
				'state'      => $wc['state'],
				'pincode'    => $wc['postcode'],
				'phone'      => $order->get_billing_phone(),
				'country'    => 'IN',
			);
			$address = array_filter( $address, static function ( $v ) { return null !== $v && '' !== $v; } );
			$session = self::session();
			$source  = 'manual';
			$addr_id = null;
			if ( $session && ! empty( $state['selected']['id'] ) ) {
				$addr_id = $state['selected']['id'];
				$source  = hash_equals( (string) $state['selected']['fp'], self::fingerprint( $wc ) ) ? 'saved' : 'edited';
			}
			$confirm = array( 'checkout_session' => self::checkout_binding( $cs ), 'source' => $source, 'address' => $address );
			$number  = preg_replace( '/[^A-Za-z0-9._#\/-]/', '', (string) $order->get_order_number() );
			if ( '' !== $number ) {
				$confirm['order_ref'] = substr( $number, 0, 64 ); // lets the seller match the checkout to the order in the console
			}
			if ( $addr_id ) {
				$confirm['address_id'] = $addr_id;
			}
			self::call( 'POST', '/address-fill/confirm', $confirm );
			$saved = false;
			if ( $session && ! empty( $state['save'] ) && ! empty( $state['notice'] ) && 'saved' !== $source ) {
				$res   = self::call(
					'POST',
					'/address-fill/addresses',
					array( 'address' => $address, 'consent' => array( 'address_save' => true, 'notice_version' => $state['notice'] ), 'make_default' => false )
				);
				$saved = in_array( (int) $res['status'], array( 200, 201 ), true );
			}
			$order->update_meta_data( '_zipsip_address_fill', $source . ( $saved ? '+saved' : '' ) );
			$order->save();
			delete_transient( self::state_key( $cs ) );
		} catch ( \Throwable $e ) {
			// Fail-open: Address Fill must never break order placement.
			unset( $e );
		}
	}
}
