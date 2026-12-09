<?php
/**
 * Address Intelligence (connector 0.3.0): checkout address feedback, order address assessment and the merchant
 * review panel on the order screen. Advisory only.
 *
 * Rules (docs/ADDRESS_INTELLIGENCE.md):
 * - Runs only when the entitlement is operational, the merchant enabled the module, this build implements it, the
 *   connector capability exists and Zipsip answered recently (backoff otherwise). Address Fill is not required.
 * - The shopper's browser talks only to this site's REST routes. Every Zipsip call is server-to-server with the
 *   store credential; nothing secret reaches JavaScript. A per-checkout HttpOnly cookie binds the CSRF token, and
 *   Zipsip only sees an HMAC of it.
 * - Never blocks checkout, never holds an order, never changes an address by itself: suggestions are applied only
 *   when the customer clicks them, and the order assessment is recorded as order meta through WC_Order (HPOS-safe).
 * - Every failure leaves WooCommerce untouched (fail-open).
 *
 * @package Zipsip
 */

defined( 'ABSPATH' ) || exit;

final class ZipSip_Address_Intelligence {

	const NS           = 'zipsip/v1';
	const CS_COOKIE    = 'zipsip_ai_cs';
	const BACKOFF      = 'zipsip_ai_backoff';
	const META         = '_zipsip_address_intelligence';
	const STATE_TTL    = 7200;
	const CALL_TIMEOUT = 4;
	const ADMIN_ACTION = 'zipsip_ai_review';

	/** All gates: connection, operational entitlement (server), bundled implementation, merchant switch. */
	public static function is_available() {
		return ZipSip_Store::is_connected() && ZipSip_Modules::is_active( 'ADDRESS_INTELLIGENCE' ) && array() !== self::settings();
	}

	/** Server-validated settings from the synchronised configuration document (empty when not operational/enabled). */
	public static function settings() {
		$state = ZipSip_Store::state();
		$m     = isset( $state['config']['modules']['ADDRESS_INTELLIGENCE'] ) ? $state['config']['modules']['ADDRESS_INTELLIGENCE'] : array();
		if ( empty( $m['operational'] ) || empty( $m['enabled'] ) ) {
			return array();
		}
		$s = isset( $m['settings'] ) && is_array( $m['settings'] ) ? $m['settings'] : array();
		return array_merge( array( 'checkout_assistance' => true, 'order_review' => true, 'flag_low_quality_addresses' => true ), $s );
	}

	public static function init() {
		// The order screen panel also shows history after a licence lapses (read-only), so it is registered whenever
		// the store is connected and this build implements the module; the server decides what it may return.
		if ( is_admin() && ZipSip_Store::is_connected() && in_array( 'ADDRESS_INTELLIGENCE', ZipSip_Modules::IMPLEMENTED, true ) ) {
			add_action( 'add_meta_boxes', array( __CLASS__, 'register_meta_box' ), 10, 2 );
			add_action( 'admin_post_' . self::ADMIN_ACTION, array( __CLASS__, 'handle_admin_action' ) );
			// WooCommerce → Orders list: "Address Risk Score" column (HPOS and legacy post-based orders).
			add_filter( 'manage_woocommerce_page_wc-orders_columns', array( __CLASS__, 'add_orders_column' ) );
			add_action( 'manage_woocommerce_page_wc-orders_custom_column', array( __CLASS__, 'render_orders_column' ), 10, 2 );
			add_filter( 'manage_edit-shop_order_columns', array( __CLASS__, 'add_orders_column' ) );
			add_action( 'manage_shop_order_posts_custom_column', array( __CLASS__, 'render_orders_column' ), 10, 2 );
		}
		if ( ! self::is_available() || get_transient( self::BACKOFF ) ) {
			return;
		}
		$settings = self::settings();
		$caps     = ZipSip_Requirements::capabilities();
		if ( ! empty( $settings['checkout_assistance'] ) ) {
			add_action( 'rest_api_init', array( __CLASS__, 'routes' ) );
			add_action( 'template_redirect', array( __CLASS__, 'ensure_checkout_cookie' ) );
			if ( ! empty( $caps['classic_checkout'] ) ) {
				add_action( 'woocommerce_checkout_after_customer_details', array( __CLASS__, 'render_classic' ), 5 );
			}
			if ( ! empty( $caps['checkout_blocks'] ) ) {
				add_filter( 'render_block_woocommerce/checkout', array( __CLASS__, 'render_blocks' ), 20, 1 );
			}
		}
		if ( ! empty( $settings['order_review'] ) ) {
			add_action( 'woocommerce_checkout_order_processed', array( __CLASS__, 'classic_order_processed' ), 30, 3 );
			add_action( 'woocommerce_store_api_checkout_order_processed', array( __CLASS__, 'blocks_order_processed' ), 30, 1 );
		}
	}

	// ------------------------------------------------------------------------------------------- checkout id

	private static function key( $context ) {
		$material = ( defined( 'AUTH_KEY' ) ? AUTH_KEY : '' ) . '|' . ( defined( 'SECURE_AUTH_KEY' ) ? SECURE_AUTH_KEY : '' ) . '|' . wp_salt( 'auth' );
		return hash_hmac( 'sha256', $context, $material, true );
	}

	private static function is_checkout_page() {
		if ( function_exists( 'is_checkout' ) && is_checkout() ) {
			return true;
		}
		$post = get_post();
		return $post && ( has_shortcode( (string) $post->post_content, 'woocommerce_checkout' ) || has_block( 'woocommerce/checkout', $post ) );
	}

	public static function ensure_checkout_cookie() {
		if ( self::is_checkout_page() && ! self::checkout_id() && ! headers_sent() ) {
			$v = rtrim( strtr( base64_encode( random_bytes( 32 ) ), '+/', '-_' ), '=' );
			setcookie( self::CS_COOKIE, $v, array( 'expires' => 0, 'path' => COOKIEPATH ? COOKIEPATH : '/', 'domain' => COOKIE_DOMAIN ? COOKIE_DOMAIN : '', 'secure' => is_ssl(), 'httponly' => true, 'samesite' => 'Lax' ) );
			$_COOKIE[ self::CS_COOKIE ] = $v;
		}
	}

	private static function checkout_id() {
		$v = isset( $_COOKIE[ self::CS_COOKIE ] ) ? (string) wp_unslash( $_COOKIE[ self::CS_COOKIE ] ) : ''; // phpcs:ignore WordPress.Security.ValidatedSanitizedInput.InputNotSanitized -- validated by regex.
		return preg_match( '/^[A-Za-z0-9_-]{40,64}$/', $v ) ? $v : '';
	}

	/** What Zipsip receives: an HMAC of the cookie (never the cookie itself). */
	private static function checkout_binding( $cs ) {
		return rtrim( strtr( base64_encode( hash_hmac( 'sha256', 'ai|' . $cs, self::key( 'zipsip-ai-binding-v1' ), true ) ), '+/', '-_' ), '=' );
	}

	public static function csrf_token( $cs, $tick = null ) {
		$tick = null === $tick ? (int) floor( time() / 43200 ) : (int) $tick;
		return hash_hmac( 'sha256', 'bsai|' . $cs . '|' . $tick, wp_salt( 'nonce' ) );
	}

	private static function state_key( $cs ) {
		return 'bsai_' . substr( hash_hmac( 'sha256', $cs, self::key( 'zipsip-ai-state-v1' ) ), 0, 40 );
	}

	private static function get_state( $cs ) {
		$v = $cs ? get_transient( self::state_key( $cs ) ) : false;
		return is_array( $v ) ? $v : array();
	}

	private static function put_state( $cs, array $changes ) {
		if ( $cs ) {
			set_transient( self::state_key( $cs ), array_merge( self::get_state( $cs ), $changes ), self::STATE_TTL );
		}
	}

	// -------------------------------------------------------------------------------------------- rendering

	private static function enqueue( $mode ) {
		$cs = self::checkout_id();
		if ( ! $cs ) {
			return false;
		}
		$base = plugins_url( 'assets/', ZIPSIP_FILE );
		wp_enqueue_style( 'zipsip-ai', $base . 'address-intelligence.css', array(), ZipSip_Plugin::asset_version( 'assets/address-intelligence.css' ) );
		wp_enqueue_script( 'zipsip-ai', $base . 'address-intelligence.js', 'blocks' === $mode ? array( 'wp-data' ) : array( 'jquery' ), ZipSip_Plugin::asset_version( 'assets/address-intelligence.js' ), true );
		wp_add_inline_script(
			'zipsip-ai',
			'window.ZipSipAI = ' . wp_json_encode(
				array(
					'rest'     => esc_url_raw( rest_url( self::NS . '/ai/' ) ),
					'token'    => self::csrf_token( $cs ),
					'mode'     => $mode,
					'debounce' => 900,
					'i18n'     => self::strings(),
				)
			) . ';',
			'before'
		);
		return true;
	}

	/** Browser configuration for Zipsip Checkout (same REST routes, its own UI). Null when checkout assistance is off. */
	public static function client_config() {
		$settings = self::is_available() && ! get_transient( self::BACKOFF ) ? self::settings() : array();
		$cs       = ! empty( $settings['checkout_assistance'] ) ? self::checkout_id() : '';
		if ( ! $cs ) {
			return null;
		}
		return array(
			'rest'  => esc_url_raw( rest_url( self::NS . '/ai/' ) ),
			'token' => self::csrf_token( $cs ),
		);
	}

	private static function container( $mode ) {
		return '<div id="zipsip-ai" class="zipsip-ai" data-mode="' . esc_attr( $mode ) . '" aria-live="polite" hidden></div>';
	}

	public static function render_classic() {
		if ( self::enqueue( 'classic' ) ) {
			echo self::container( 'classic' ); // phpcs:ignore WordPress.Security.EscapeOutput.OutputNotEscaped -- static markup, attribute escaped.
		}
	}

	public static function render_blocks( $content ) {
		return self::enqueue( 'blocks' ) ? $content . self::container( 'blocks' ) : $content;
	}

	private static function strings() {
		return array(
			'title'      => __( 'Delivery address check', 'zipsip' ),
			'checking'   => __( 'Checking your address…', 'zipsip' ),
			'good'       => __( 'Your address looks complete.', 'zipsip' ),
			'attention'  => __( 'Please check your address. A few details could help your delivery:', 'zipsip' ),
			'incomplete' => __( 'Your address may be missing details needed for delivery:', 'zipsip' ),
			'unable'     => __( 'We could not check this address automatically. Please make sure it is complete.', 'zipsip' ),
			'suggest'    => __( 'Suggested corrections (applied only if you choose):', 'zipsip' ),
			'use'        => __( 'Use', 'zipsip' ),
			'useAll'     => __( 'Apply suggestions', 'zipsip' ),
			'keep'       => __( 'Keep my address as entered', 'zipsip' ),
			'applied'    => __( 'Suggestion applied. Please review the field before placing your order.', 'zipsip' ),
			'kept'       => __( 'Your address is kept exactly as you entered it.', 'zipsip' ),
			'optional'   => __( 'This check is optional. You can place your order at any time.', 'zipsip' ),
			'fields'     => array(
				'city'     => __( 'City', 'zipsip' ),
				'state'    => __( 'State', 'zipsip' ),
				'pincode'  => __( 'PIN code', 'zipsip' ),
				'line1'    => __( 'Address line 1', 'zipsip' ),
				'line2'    => __( 'Address line 2', 'zipsip' ),
				'landmark' => __( 'Landmark', 'zipsip' ),
			),
		);
	}

	// ------------------------------------------------------------------------------------------------- REST

	public static function routes() {
		$args = array( 'permission_callback' => array( __CLASS__, 'permission' ) );
		register_rest_route( self::NS, '/ai/assess', $args + array( 'methods' => 'POST', 'callback' => array( __CLASS__, 'rest_assess' ) ) );
		register_rest_route( self::NS, '/ai/outcome', $args + array( 'methods' => 'POST', 'callback' => array( __CLASS__, 'rest_outcome' ) ) );
	}

	/** CSRF token bound to the HttpOnly checkout cookie, plus a same-origin Origin header when the browser sends one. */
	public static function permission( WP_REST_Request $request ) {
		$cs    = self::checkout_id();
		$token = (string) $request->get_header( 'x_zipsip_ai_token' );
		$tick  = (int) floor( time() / 43200 );
		if ( ! $cs || '' === $token || ( ! hash_equals( self::csrf_token( $cs, $tick ), $token ) && ! hash_equals( self::csrf_token( $cs, $tick - 1 ), $token ) ) ) {
			return new WP_Error( 'zipsip_ai_forbidden', 'Forbidden', array( 'status' => 403 ) );
		}
		$origin = (string) $request->get_header( 'origin' );
		if ( '' !== $origin && strtolower( (string) wp_parse_url( $origin, PHP_URL_HOST ) ) !== strtolower( (string) wp_parse_url( home_url(), PHP_URL_HOST ) ) ) {
			return new WP_Error( 'zipsip_ai_forbidden', 'Forbidden', array( 'status' => 403 ) );
		}
		return true;
	}

	/** Server-to-server call. Repeated outages trip a short backoff that hides the panel on the next page loads. */
	private static function call( $method, $path, $body = null, array $headers = array() ) {
		$res  = ZipSip_Api_Client::request( $method, $path, $body, array( 'timeout' => self::CALL_TIMEOUT, 'headers' => $headers ) );
		$code = ZipSip_Api_Client::error_code( $res );
		if ( 0 === $res['status'] || $res['status'] >= 500 ) {
			set_transient( self::BACKOFF, 1, 60 );
		}
		if ( 403 === $res['status'] && in_array( $code, array( 'entitlement_required', 'feature_disabled', 'quota_exceeded' ), true ) ) {
			$state = ZipSip_Store::state();
			if ( 'quota_exceeded' !== $code && isset( $state['entitlements']['products']['ADDRESS_INTELLIGENCE'] ) ) {
				$state['entitlements']['products']['ADDRESS_INTELLIGENCE']['operational'] = false;
				ZipSip_Store::update_state( array( 'entitlements' => $state['entitlements'] ) );
			}
			if ( ! wp_next_scheduled( 'zipsip_resync' ) ) {
				wp_schedule_single_event( time() + 5, 'zipsip_resync' );
			}
		}
		return $res;
	}

	/** WooCommerce field values -> Zipsip address (only the fields we need; no phone or e-mail). */
	private static function from_wc( array $f ) {
		$get = static function ( $k, $max ) use ( $f ) {
			return isset( $f[ $k ] ) && is_scalar( $f[ $k ] ) ? mb_substr( sanitize_text_field( (string) $f[ $k ] ), 0, $max ) : '';
		};
		$a = array(
			'first_name' => $get( 'first_name', 80 ),
			'last_name'  => $get( 'last_name', 80 ),
			'company'    => $get( 'company', 120 ),
			'line1'      => $get( 'address_1', 200 ),
			'line2'      => $get( 'address_2', 200 ),
			'city'       => $get( 'city', 80 ),
			'state'      => $get( 'state', 64 ),
			'pincode'    => $get( 'postcode', 12 ),
			'country'    => 'IN',
		);
		return array_filter( $a, static function ( $v ) { return '' !== $v; } );
	}

	/** Map Zipsip suggestion field names to WooCommerce field keys. */
	private static function wc_field( $field ) {
		$map = array( 'line1' => 'address_1', 'line2' => 'address_2', 'city' => 'city', 'state' => 'state', 'pincode' => 'postcode' );
		return isset( $map[ $field ] ) ? $map[ $field ] : null;
	}

	/** WooCommerce Indian state code for a state name or code ('' when unknown). */
	private static function state_code( $name ) {
		$states = function_exists( 'WC' ) && WC()->countries ? WC()->countries->get_states( 'IN' ) : array();
		if ( ! is_array( $states ) ) {
			return '';
		}
		if ( isset( $states[ strtoupper( $name ) ] ) ) {
			return strtoupper( $name );
		}
		foreach ( $states as $code => $label ) {
			if ( 0 === strcasecmp( html_entity_decode( (string) $label ), $name ) ) {
				return (string) $code;
			}
		}
		return '';
	}

	public static function rest_assess( WP_REST_Request $r ) {
		$cs      = self::checkout_id();
		$fields  = (array) $r->get_param( 'address' );
		$country = isset( $fields['country'] ) ? strtoupper( (string) $fields['country'] ) : 'IN';
		if ( 'IN' !== $country ) {
			return new WP_REST_Response( array( 'ok' => true, 'status' => 'not_applicable' ), 200 );
		}
		$address = self::from_wc( $fields );
		if ( empty( $address['line1'] ) || empty( $address['pincode'] ) ) {
			return new WP_REST_Response( array( 'ok' => true, 'status' => 'waiting' ), 200 ); // not enough typed yet
		}
		$res = self::call( 'POST', '/address-intelligence/score', array( 'address' => $address, 'checkout_session' => self::checkout_binding( $cs ) ) );
		if ( ! in_array( (int) $res['status'], array( 200, 201 ), true ) ) {
			return new WP_REST_Response( array( 'ok' => false, 'fallback' => true ), 200 ); // the browser just hides the panel
		}
		$b           = $res['body'];
		$suggestions = array();
		foreach ( (array) ( isset( $b['suggestions'] ) ? $b['suggestions'] : array() ) as $s ) {
			$key = self::wc_field( isset( $s['field'] ) ? $s['field'] : '' );
			if ( ! $key || ! isset( $s['suggested'] ) ) {
				continue;
			}
			$value = (string) $s['suggested'];
			if ( 'state' === $key ) {
				$value = self::state_code( $value ); // WooCommerce state fields hold codes, Zipsip suggests names
				if ( '' === $value ) {
					continue; // never offer a value the checkout form cannot hold
				}
			}
			$suggestions[] = array( 'field' => $key, 'label_field' => (string) $s['field'], 'suggested' => (string) $s['suggested'], 'value' => $value, 'reason' => (string) $s['reason'] );
		}
		$reasons = array();
		foreach ( (array) $b['reasons'] as $c ) {
			if ( in_array( $c['status'], array( 'INVALID', 'MISSING_INFORMATION', 'AMBIGUOUS' ), true ) && 'INFO' !== $c['severity'] ) {
				$reasons[] = array( 'code' => (string) $c['code'], 'message' => (string) $c['message'], 'field' => (string) $c['field'] );
			}
		}
		self::put_state( $cs, array( 'assessment_id' => sanitize_text_field( $b['assessment_id'] ), 'suggestions' => count( $suggestions ), 'outcome' => null ) );
		return new WP_REST_Response(
			array(
				'ok'          => true,
				'status'      => (string) $b['quality_status'],
				'reasons'     => array_slice( $reasons, 0, 6 ),
				'suggestions' => $suggestions,
			),
			200
		);
	}

	/** The customer chose: accepted / partially_accepted / dismissed. Recorded once per assessment (analytics). */
	public static function rest_outcome( WP_REST_Request $r ) {
		$cs      = self::checkout_id();
		$state   = self::get_state( $cs );
		$outcome = (string) $r->get_param( 'outcome' );
		if ( empty( $state['assessment_id'] ) || empty( $state['suggestions'] ) || ! in_array( $outcome, array( 'accepted', 'partially_accepted', 'dismissed' ), true ) ) {
			return new WP_REST_Response( array( 'ok' => false ), 400 );
		}
		if ( ! empty( $state['outcome'] ) ) {
			return new WP_REST_Response( array( 'ok' => true ), 200 );
		}
		$res = self::call( 'POST', '/address-intelligence/assessments/' . rawurlencode( $state['assessment_id'] ) . '/suggestion-outcome', array( 'outcome' => $outcome ) );
		if ( 200 === (int) $res['status'] ) {
			self::put_state( $cs, array( 'outcome' => $outcome ) );
		}
		return new WP_REST_Response( array( 'ok' => 200 === (int) $res['status'] ), 200 );
	}

	// ----------------------------------------------------------------------------------------- order hooks

	public static function classic_order_processed( $order_id, $posted, $order = null ) {
		$order = $order instanceof WC_Order ? $order : wc_get_order( $order_id );
		if ( $order ) {
			self::assess_order( $order );
		}
	}

	public static function blocks_order_processed( $order ) {
		if ( $order instanceof WC_Order ) {
			self::assess_order( $order );
		}
	}

	/** Shipping address when the order ships to a different address, otherwise billing. */
	private static function order_address( WC_Order $order ) {
		$use_shipping = $order->has_shipping_address();
		$g            = static function ( $field ) use ( $order, $use_shipping ) {
			$m = ( $use_shipping ? 'get_shipping_' : 'get_billing_' ) . $field;
			return (string) $order->$m();
		};
		return array(
			'country' => $g( 'country' ),
			'fields'  => array(
				'first_name' => $g( 'first_name' ),
				'last_name'  => $g( 'last_name' ),
				'company'    => $g( 'company' ),
				'address_1'  => $g( 'address_1' ),
				'address_2'  => $g( 'address_2' ),
				'city'       => $g( 'city' ),
				'state'      => $g( 'state' ),
				'postcode'   => $g( 'postcode' ),
			),
		);
	}

	/**
	 * Assess the order's delivery address and remember the result on the order. Never blocks, holds or edits the
	 * order: every error is swallowed and the merchant can re-run it from the order screen.
	 */
	public static function assess_order( WC_Order $order ) {
		try {
			$a = self::order_address( $order );
			if ( 'IN' !== strtoupper( $a['country'] ) ) {
				return null;
			}
			$body = array( 'order_ref' => (string) $order->get_id(), 'address' => self::from_wc( $a['fields'] ) );
			$cs   = self::checkout_id();
			if ( $cs ) {
				$body['checkout_session'] = self::checkout_binding( $cs );
			}
			$res = self::call( 'POST', '/address-intelligence/orders/assess', $body );
			if ( ! in_array( (int) $res['status'], array( 200, 201 ), true ) ) {
				return null;
			}
			$b = $res['body'];
			$order->update_meta_data(
				self::META,
				array(
					'assessment_id' => sanitize_text_field( $b['assessment_id'] ),
					'review_id'     => isset( $b['review_id'] ) ? sanitize_text_field( (string) $b['review_id'] ) : '',
					'score'         => isset( $b['quality_score'] ) ? (int) $b['quality_score'] : null,
					'status'        => sanitize_key( strtolower( (string) $b['quality_status'] ) ),
					'rule_version'  => sanitize_text_field( (string) $b['rule_version'] ),
					'assessed_at'   => time(),
				)
			);
			$order->save();
			if ( $cs ) {
				delete_transient( self::state_key( $cs ) );
			}
			return $b;
		} catch ( \Throwable $e ) {
			unset( $e ); // fail-open: never break order placement
			return null;
		}
	}

	// ------------------------------------------------------------------------------------- merchant panel

	public static function register_meta_box( $screen_id, $order = null ) {
		if ( ! current_user_can( 'edit_shop_orders' ) ) {
			return;
		}
		$screens = array( 'shop_order' );
		if ( function_exists( 'wc_get_page_screen_id' ) ) {
			$screens[] = wc_get_page_screen_id( 'shop-order' );
		}
		foreach ( array_unique( $screens ) as $screen ) {
			add_meta_box( 'zipsip-ai-order', __( 'Zipsip Address Risk Score', 'zipsip' ), array( __CLASS__, 'render_meta_box' ), $screen, 'normal', 'default' );
		}
	}

	/** Adds the Address Risk Score column to the orders list, after the order status. */
	public static function add_orders_column( $columns ) {
		$out = array();
		foreach ( $columns as $key => $name ) {
			$out[ $key ] = $name;
			if ( 'order_status' === $key ) {
				$out['zipsip_address_risk'] = __( 'Address Risk Score', 'zipsip' );
			}
		}
		if ( ! isset( $out['zipsip_address_risk'] ) ) {
			$out['zipsip_address_risk'] = __( 'Address Risk Score', 'zipsip' );
		}
		return $out;
	}

	/** Prints the stored score (no remote call): "92 · High quality", or a dash when the order was never assessed. */
	public static function render_orders_column( $column, $post_or_order ) {
		if ( 'zipsip_address_risk' !== $column ) {
			return;
		}
		$order = $post_or_order instanceof WC_Order ? $post_or_order : wc_get_order( $post_or_order );
		$m     = $order ? $order->get_meta( self::META ) : null;
		if ( ! is_array( $m ) || ! isset( $m['score'] ) || null === $m['score'] ) {
			echo '<span aria-hidden="true">–</span>';
			return;
		}
		$status = strtoupper( (string) ( isset( $m['status'] ) ? $m['status'] : '' ) );
		$colors = array( 'HIGH_QUALITY' => '#17935a', 'NEEDS_ATTENTION' => '#b26a00', 'INCOMPLETE' => '#c62828' );
		$color  = isset( $colors[ $status ] ) ? $colors[ $status ] : '#646970';
		printf(
			'<b style="color:%1$s">%2$d</b> <small style="color:%1$s">%3$s</small>',
			esc_attr( $color ),
			(int) $m['score'],
			esc_html( '' !== $status ? self::label( $status ) : '' )
		);
	}

	private static function label( $status ) {
		$labels = array(
			'HIGH_QUALITY'     => __( 'High quality', 'zipsip' ),
			'NEEDS_ATTENTION'  => __( 'Needs attention', 'zipsip' ),
			'INCOMPLETE'       => __( 'Incomplete', 'zipsip' ),
			'UNABLE_TO_ASSESS' => __( 'Unable to assess', 'zipsip' ),
		);
		return isset( $labels[ $status ] ) ? $labels[ $status ] : $status;
	}

	private static function action_label( $action ) {
		$labels = array(
			'confirm'             => __( 'Confirm address', 'zipsip' ),
			'request_improvement' => __( 'Mark: improvement requested', 'zipsip' ),
			'record_correction'   => __( 'Record corrected address (customer confirmed)', 'zipsip' ),
			'reassess'            => __( 'Re-check', 'zipsip' ),
			'resolve'             => __( 'Resolve', 'zipsip' ),
			'cancel'              => __( 'Cancel review', 'zipsip' ),
		);
		return isset( $labels[ $action ] ) ? $labels[ $action ] : $action;
	}

	public static function render_meta_box( $post_or_order ) {
		$order = $post_or_order instanceof WC_Order ? $post_or_order : wc_get_order( $post_or_order instanceof WP_Post ? $post_or_order->ID : $post_or_order );
		if ( ! $order ) {
			return;
		}
		$res = ZipSip_Api_Client::request( 'GET', '/address-intelligence/orders/' . rawurlencode( (string) $order->get_id() ), null, array( 'timeout' => self::CALL_TIMEOUT ) );
		echo '<div class="zipsip-ai-admin" id="zipsip-ai-order-panel">';
		$flash = get_transient( 'zipsip_ai_flash_' . get_current_user_id() );
		if ( $flash ) {
			delete_transient( 'zipsip_ai_flash_' . get_current_user_id() );
			echo '<p class="zipsip-ai-admin__flash" role="status">' . esc_html( $flash ) . '</p>';
		}
		if ( 200 !== (int) $res['status'] ) {
			$code = ZipSip_Api_Client::error_code( $res );
			echo '<p>' . esc_html( 'entitlement_required' === $code ? __( 'Address Risk is not active for this store (licence or setting). Existing results are available in Zipsip.', 'zipsip' ) : __( 'Address quality is unavailable right now. The order is not affected.', 'zipsip' ) ) . '</p></div>';
			return;
		}
		$b = $res['body'];
		$a = isset( $b['assessment'] ) ? $b['assessment'] : null;
		if ( ! $a ) {
			echo '<p>' . esc_html__( 'This order address has not been assessed.', 'zipsip' ) . '</p>';
			if ( self::is_available() ) {
				self::admin_button( $order, 'assess', __( 'Check address now', 'zipsip' ) );
			}
			echo '</div>';
			return;
		}
		$score = null === $a['quality_score'] ? '—' : (string) (int) $a['quality_score'];
		echo '<p class="zipsip-ai-admin__score"><strong id="zipsip-ai-score">' . esc_html( $score ) . '</strong>/100 · <span id="zipsip-ai-status" class="zipsip-ai-admin__badge zipsip-ai-admin__badge--' . esc_attr( strtolower( $a['quality_status'] ) ) . '">' . esc_html( self::label( $a['quality_status'] ) ) . '</span></p>';
		echo '<p class="description">' . esc_html(
			sprintf(
				/* translators: 1: date, 2: rule version, 3: dataset version */
				__( 'Assessed %1$s · rules %2$s · postal reference %3$s', 'zipsip' ),
				wp_date( get_option( 'date_format' ) . ' ' . get_option( 'time_format' ), strtotime( $a['created_at'] ) ),
				$a['rule_version'],
				$a['reference_dataset_version'] ? $a['reference_dataset_version'] : __( 'unavailable', 'zipsip' )
			)
		) . '</p>';
		if ( ! empty( $a['reference_is_test_data'] ) ) {
			echo '<p class="description"><em>' . esc_html__( 'Test postal data (not official) was used for this result.', 'zipsip' ) . '</em></p>';
		}
		if ( ! empty( $b['stale'] ) ) {
			echo '<p class="description">' . esc_html__( 'Rules or postal data changed since this check. Use “Re-check” for a fresh result.', 'zipsip' ) . '</p>';
		}
		$recommended = array(
			'NONE'                => __( 'No action needed.', 'zipsip' ),
			'REVIEW'              => __( 'Review the address before shipping.', 'zipsip' ),
			'REQUEST_IMPROVEMENT' => __( 'Ask the customer for the missing details.', 'zipsip' ),
			'MANUAL_CHECK'        => __( 'Check the address manually.', 'zipsip' ),
		);
		echo '<p><strong>' . esc_html__( 'Recommended:', 'zipsip' ) . '</strong> ' . esc_html( isset( $recommended[ $a['recommended_action'] ] ) ? $recommended[ $a['recommended_action'] ] : $a['recommended_action'] ) . '</p>';
		$issues = array_filter(
			(array) $a['reasons'],
			static function ( $c ) {
				return in_array( $c['status'], array( 'INVALID', 'MISSING_INFORMATION', 'AMBIGUOUS', 'REFERENCE_UNAVAILABLE' ), true );
			}
		);
		if ( $issues ) {
			echo '<ul class="zipsip-ai-admin__reasons" id="zipsip-ai-reasons">';
			foreach ( $issues as $c ) {
				echo '<li data-code="' . esc_attr( $c['code'] ) . '">' . esc_html( $c['message'] ) . '</li>';
			}
			echo '</ul>';
		}
		$review = isset( $b['review'] ) ? $b['review'] : null;
		if ( $review ) {
			echo '<p><strong>' . esc_html__( 'Review:', 'zipsip' ) . '</strong> <span id="zipsip-ai-review-state">' . esc_html( str_replace( '_', ' ', $review['state'] ) ) . '</span></p>';
			if ( current_user_can( 'edit_shop_orders' ) ) {
				foreach ( (array) $review['allowed_actions'] as $act ) {
					self::admin_button( $order, $act, self::action_label( $act ), $review );
				}
			}
			if ( ! empty( $review['history'] ) ) {
				echo '<details class="zipsip-ai-admin__history" open><summary>' . esc_html__( 'Review history', 'zipsip' ) . '</summary><ol id="zipsip-ai-history">';
				foreach ( $review['history'] as $h ) {
					$line = sprintf( '%s — %s → %s', wp_date( 'Y-m-d H:i', strtotime( $h['created_at'] ) ), $h['action'], $h['to_state'] );
					if ( 'not_sent' === $h['notification_status'] ) {
						$line .= ' ' . __( '(recorded; no message was sent to the customer)', 'zipsip' );
					}
					echo '<li>' . esc_html( $line ) . '</li>';
				}
				echo '</ol></details>';
			}
		}
		echo '<p class="description">' . esc_html__( 'Advisory only: Zipsip never holds or changes this order. Delivery is not guaranteed by a high score.', 'zipsip' ) . '</p>';
		echo '</div>';
	}

	private static function admin_button( WC_Order $order, $action, $label, $review = null ) {
		$url = wp_nonce_url(
			add_query_arg(
				array(
					'action'   => self::ADMIN_ACTION,
					'order_id' => $order->get_id(),
					'do'       => $action,
					'review'   => $review ? $review['review_id'] : '',
					'version'  => $review ? (int) $review['version'] : 0,
				),
				admin_url( 'admin-post.php' )
			),
			self::ADMIN_ACTION . '|' . $order->get_id() . '|' . $action
		);
		$confirm = 'record_correction' === $action ? ' onclick="return confirm(' . esc_attr( wp_json_encode( __( 'Record the order\'s current shipping address as the customer-confirmed correction?', 'zipsip' ) ) ) . ');"' : '';
		echo '<a class="button zipsip-ai-admin__btn" data-action="' . esc_attr( $action ) . '" href="' . esc_url( $url ) . '"' . $confirm . '>' . esc_html( $label ) . '</a> '; // phpcs:ignore WordPress.Security.EscapeOutput.OutputNotEscaped -- $confirm is built from esc_attr().
	}

	/** Review actions from the order screen (capability + per-action nonce). Sent with the store credential. */
	public static function handle_admin_action() {
		$order_id = isset( $_GET['order_id'] ) ? absint( $_GET['order_id'] ) : 0; // phpcs:ignore WordPress.Security.NonceVerification.Recommended -- verified below.
		$action   = isset( $_GET['do'] ) ? sanitize_key( wp_unslash( $_GET['do'] ) ) : ''; // phpcs:ignore WordPress.Security.NonceVerification.Recommended
		check_admin_referer( self::ADMIN_ACTION . '|' . $order_id . '|' . $action );
		if ( ! current_user_can( 'edit_shop_orders' ) ) {
			wp_die( esc_html__( 'You are not allowed to do this.', 'zipsip' ), 403 );
		}
		$order = wc_get_order( $order_id );
		if ( ! $order ) {
			wp_die( esc_html__( 'Order not found.', 'zipsip' ), 404 );
		}
		$msg = __( 'Zipsip could not record this action. Please try again.', 'zipsip' );
		if ( 'assess' === $action ) {
			$msg = self::assess_order( $order ) ? __( 'Address checked.', 'zipsip' ) : $msg;
		} elseif ( in_array( $action, array( 'confirm', 'request_improvement', 'record_correction', 'reassess', 'resolve', 'cancel' ), true ) ) {
			$review = isset( $_GET['review'] ) ? sanitize_text_field( wp_unslash( $_GET['review'] ) ) : ''; // phpcs:ignore WordPress.Security.NonceVerification.Recommended
			$ver    = isset( $_GET['version'] ) ? absint( $_GET['version'] ) : 0; // phpcs:ignore WordPress.Security.NonceVerification.Recommended
			if ( preg_match( '/^[0-9a-f-]{36}$/', $review ) ) {
				$user = wp_get_current_user();
				$body = array( 'action' => $action, 'note' => sprintf( /* translators: %d: WordPress user id */ __( 'From WooCommerce order screen by user #%d', 'zipsip' ), (int) $user->ID ) );
				if ( 'record_correction' === $action ) {
					$a                         = self::order_address( $order );
					$body['corrected_address'] = self::from_wc( $a['fields'] );
					$body['customer_confirmed'] = true;
				}
				$headers = array( 'Idempotency-Key' => 'wp-' . substr( hash( 'sha256', $review . '|' . $action . '|' . $ver ), 0, 40 ) );
				if ( $ver > 0 ) {
					$headers['If-Match'] = 'W/"rv-' . $ver . '"';
				}
				$res = ZipSip_Api_Client::request( 'POST', '/address-intelligence/reviews/' . rawurlencode( $review ) . '/actions', $body, array( 'timeout' => self::CALL_TIMEOUT, 'headers' => $headers ) );
				if ( 200 === (int) $res['status'] ) {
					$msg = 'request_improvement' === $action
						? __( 'Recorded. Note: Zipsip does not message the customer; please contact them yourself.', 'zipsip' )
						: __( 'Review updated.', 'zipsip' );
				} elseif ( 412 === (int) $res['status'] ) {
					$msg = __( 'Someone else updated this review. The latest state is shown below.', 'zipsip' );
				}
			}
		}
		set_transient( 'zipsip_ai_flash_' . get_current_user_id(), $msg, 60 );
		wp_safe_redirect( $order->get_edit_order_url() );
		exit;
	}
}
