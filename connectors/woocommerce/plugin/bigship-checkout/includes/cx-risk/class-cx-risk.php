<?php
/**
 * CX Risk (connector 0.4.0): order events to BigShip, risk-based COD policy at checkout, advisory by default.
 *
 * Rules (docs/CX_RISK.md):
 * - Runs only when the entitlement is operational, the merchant enabled the module, this build implements it, and
 *   BigShip answered recently. Address Fill and Address Intelligence are not required.
 * - Advisory by default: nothing at checkout changes. COD is hidden and refused only when BigShip's decision says
 *   cod_allowed = false, which happens only when the merchant explicitly enabled risk-based COD controls. Prepaid is
 *   never restricted.
 * - Enforcement is server-side and does not trust the browser: the payment-method list (Classic and Blocks) and the
 *   final order validation (Classic validation hook / Store API order hook) both ask BigShip server-to-server.
 * - Fail-open: any error, timeout, outage, disconnect or quota stop leaves normal checkout untouched.
 * - Order events (placed / cancelled) go to BigShip with an idempotent id and one retry; delivery and RTO are never
 *   sent from here (BigShip takes them from verified logistics sources).
 *
 * @package BigShipCheckout
 */

defined( 'ABSPATH' ) || exit;

final class BigShip_Checkout_Cx_Risk {

	const BACKOFF      = 'bigship_checkout_cx_backoff';
	const RETRY_HOOK   = 'bigship_checkout_cx_retry';
	const CALL_TIMEOUT = 3;
	const CACHE_TTL    = 60;

	/** Request-local memo so one request asks BigShip at most once per customer. */
	private static $memo = array();

	public static function settings() {
		$state = BigShip_Checkout_Store::state();
		$m     = isset( $state['config']['modules']['CX_RISK'] ) ? $state['config']['modules']['CX_RISK'] : array();
		if ( empty( $m['operational'] ) || empty( $m['enabled'] ) ) {
			return array();
		}
		return isset( $m['settings'] ) && is_array( $m['settings'] ) ? $m['settings'] : array( 'risk_based_cod_controls' => false );
	}

	public static function is_available() {
		return BigShip_Checkout_Store::is_connected() && BigShip_Checkout_Modules::is_active( 'CX_RISK' ) && array() !== self::settings();
	}

	public static function init() {
		// Events keep flowing while the module is licensed, so history stays complete. Everything else needs "available".
		if ( ! BigShip_Checkout_Store::is_connected() || ! in_array( 'CX_RISK', BigShip_Checkout_Modules::IMPLEMENTED, true ) ) {
			return;
		}
		add_action( self::RETRY_HOOK, array( __CLASS__, 'retry_event' ), 10, 3 );
		if ( ! self::is_available() ) {
			return;
		}
		add_action( 'woocommerce_checkout_update_order_review', array( __CLASS__, 'capture_posted_contact' ), 5, 1 );
		add_action( 'woocommerce_checkout_order_processed', array( __CLASS__, 'classic_order_processed' ), 40, 3 );
		add_action( 'woocommerce_store_api_checkout_order_processed', array( __CLASS__, 'order_placed' ), 40, 1 );
		add_action( 'woocommerce_order_status_cancelled', array( __CLASS__, 'order_cancelled' ), 10, 1 );
		$s = self::settings();
		// The same hooks run in advisory mode so every checkout gets an evaluation for the merchant; BigShip answers
		// cod_allowed = true unless the merchant explicitly enabled COD controls, so nothing changes at checkout.
		if ( ! get_transient( self::BACKOFF ) ) {
			add_filter( 'woocommerce_available_payment_gateways', array( __CLASS__, 'filter_gateways' ), 90, 1 );
			add_action( 'woocommerce_after_checkout_validation', array( __CLASS__, 'validate_classic' ), 10, 2 );
			add_action( 'woocommerce_store_api_checkout_update_order_from_request', array( __CLASS__, 'validate_blocks' ), 10, 2 );
		}
		if ( ! get_transient( self::BACKOFF ) && ( ! empty( $s['prepaid_incentive_on_medium_risk'] ) || ! empty( $s['prepaid_incentive_on_high_risk'] ) ) ) {
			add_filter( 'woocommerce_gateway_description', array( __CLASS__, 'incentive_description' ), 20, 2 );
		}
	}

	// ----------------------------------------------------------------------------------------------- BigShip call

	private static function call( $method, $path, $body = null ) {
		$res = BigShip_Checkout_Api_Client::request( $method, $path, $body, array( 'timeout' => self::CALL_TIMEOUT ) );
		if ( 0 === $res['status'] || $res['status'] >= 500 ) {
			set_transient( self::BACKOFF, 1, 60 );
		}
		if ( 403 === $res['status'] && in_array( BigShip_Checkout_Api_Client::error_code( $res ), array( 'entitlement_required', 'feature_disabled' ), true ) ) {
			if ( ! wp_next_scheduled( 'bigship_checkout_resync' ) ) {
				wp_schedule_single_event( time() + 5, 'bigship_checkout_resync' );
			}
		}
		return $res;
	}

	private static function eval_ref() {
		$id = ( function_exists( 'WC' ) && WC()->session ) ? (string) WC()->session->get_customer_id() : '';
		return '' === $id ? '' : 'wc-' . substr( hash_hmac( 'sha256', 'cx|' . $id, wp_salt( 'auth' ) ), 0, 40 );
	}

	/** Decision for the current checkout customer, or null (unknown customer, BigShip unavailable, disabled). Never throws. */
	public static function decision( $phone = '', $email = '' ) {
		try {
			$phone = '' !== $phone ? $phone : ( WC()->customer ? (string) WC()->customer->get_billing_phone() : '' );
			$email = '' !== $email ? $email : ( WC()->customer ? (string) WC()->customer->get_billing_email() : '' );
			$ref   = self::eval_ref();
			if ( '' === $ref || ( '' === $phone && '' === $email ) || get_transient( self::BACKOFF ) ) {
				return null;
			}
			$state = BigShip_Checkout_Store::state();
			$rev   = isset( $state['config']['revision'] ) ? (string) $state['config']['revision'] : '0'; // a policy change drops cached decisions
			$key   = md5( $ref . '|' . $phone . '|' . $email . '|' . $rev );
			if ( isset( self::$memo[ $key ] ) ) {
				return self::$memo[ $key ];
			}
			$cached = get_transient( 'bigship_checkout_cx_' . $key );
			if ( is_array( $cached ) ) {
				return self::$memo[ $key ] = $cached;
			}
			$customer = array_filter( array( 'phone' => $phone, 'email' => $email ), 'strlen' );
			$res      = self::call(
				'POST',
				'/cx-risk/evaluate',
				array( 'eval_ref' => $ref, 'customer' => $customer, 'payment_method' => 'COD' )
			);
			if ( 200 !== (int) $res['status'] || empty( $res['body']['decision'] ) ) {
				return self::$memo[ $key ] = null; // fail-open
			}
			$d                  = $res['body']['decision'];
			$d['risk_level']    = isset( $res['body']['risk_level'] ) ? (string) $res['body']['risk_level'] : '';
			$d['assessment_id'] = isset( $res['body']['assessment_id'] ) ? (string) $res['body']['assessment_id'] : '';
			set_transient( 'bigship_checkout_cx_' . $key, $d, self::CACHE_TTL );
			if ( $d['assessment_id'] && function_exists( 'WC' ) && WC()->session ) {
				WC()->session->set( 'bigship_cx_assessment', $d['assessment_id'] );
			}
			return self::$memo[ $key ] = $d;
		} catch ( \Throwable $e ) {
			return null;
		}
	}

	/** Classic's order-review refresh posts the form but WooCommerce does not copy phone/e-mail to the customer before it lists gateways. */
	public static function capture_posted_contact( $post_data ) {
		parse_str( (string) $post_data, $f );
		if ( WC()->customer && is_array( $f ) ) {
			if ( ! empty( $f['billing_phone'] ) ) {
				WC()->customer->set_billing_phone( sanitize_text_field( $f['billing_phone'] ) );
			}
			if ( ! empty( $f['billing_email'] ) ) {
				WC()->customer->set_billing_email( sanitize_email( $f['billing_email'] ) );
			}
		}
	}

	private static function cod_restricted( $d ) {
		return is_array( $d ) && isset( $d['cod_allowed'] ) && false === $d['cod_allowed'];
	}

	private static function restriction_message() {
		return __( 'Cash on delivery is not available for this order. Please choose an online payment method.', 'bigship-checkout' );
	}

	// -------------------------------------------------------------------------------------------- enforcement

	/** Hides COD in the payment list (Classic fragments and Store API alike). Prepaid methods are never touched. */
	public static function filter_gateways( $gateways ) {
		if ( is_admin() && ! wp_doing_ajax() || ! is_array( $gateways ) || ! isset( $gateways['cod'] ) ) {
			return $gateways;
		}
		if ( self::cod_restricted( self::decision() ) ) {
			unset( $gateways['cod'] );
		}
		return $gateways;
	}

	/** Final Classic check: a tampered or stale form cannot place a COD order the policy refuses. */
	public static function validate_classic( $data, $errors ) {
		if ( ! is_array( $data ) || 'cod' !== ( isset( $data['payment_method'] ) ? $data['payment_method'] : '' ) ) {
			return;
		}
		$phone = isset( $data['billing_phone'] ) ? (string) $data['billing_phone'] : '';
		$email = isset( $data['billing_email'] ) ? (string) $data['billing_email'] : '';
		if ( self::cod_restricted( self::decision( $phone, $email ) ) ) {
			$errors->add( 'bigship_cod_restricted', self::restriction_message() );
		}
	}

	/** Final Blocks check (Store API), before the order is saved. */
	public static function validate_blocks( $order, $request ) {
		if ( ! $order instanceof WC_Order || 'cod' !== $order->get_payment_method() ) {
			return;
		}
		if ( self::cod_restricted( self::decision( (string) $order->get_billing_phone(), (string) $order->get_billing_email() ) ) ) {
			throw new \Automattic\WooCommerce\StoreApi\Exceptions\RouteException( 'bigship_cod_restricted', esc_html( self::restriction_message() ), 400 );
		}
	}

	// --------------------------------------------------------------------------------------- prepaid incentive

	/** Classic only: Blocks renders payment methods client-side before the phone is known, so no message is injected there (the COD policy itself is enforced on both). */
	private static function incentive_text() {
		$s = self::settings();
		$d = self::decision();
		if ( ! is_array( $d ) || empty( $d['prepaid_incentive'] ) || empty( $s ) ) {
			return '';
		}
		return (string) $d['prepaid_incentive'];
	}

	/** Appends the merchant's message to the description of every online (non-COD) payment method. Never changes a price. */
	public static function incentive_description( $description, $gateway_id = '' ) {
		if ( 'cod' === $gateway_id || is_admin() ) {
			return $description;
		}
		$t = self::incentive_text();
		return '' === $t ? $description : trim( (string) $description . ' ' . esc_html( $t ) );
	}

	// ---------------------------------------------------------------------------------------------- order events

	public static function classic_order_processed( $order_id, $posted = null, $order = null ) {
		$order = $order instanceof WC_Order ? $order : wc_get_order( $order_id );
		self::order_placed( $order );
	}

	public static function order_placed( $order ) {
		if ( $order instanceof WC_Order ) {
			self::send( $order, 'order_placed', 1 );
		}
	}

	public static function order_cancelled( $order_id ) {
		$order = wc_get_order( $order_id );
		if ( $order ) {
			self::send( $order, 'order_cancelled', 1 );
		}
	}

	/** Idempotent id per order and event type, so a retry can never double count. */
	private static function send( WC_Order $order, $type, $attempt ) {
		try {
			$body = array(
				'event_id'    => 'wc-' . $order->get_id() . '-' . ( 'order_placed' === $type ? 'placed' : 'cancelled' ),
				'event_type'  => $type,
				'order_ref'   => (string) $order->get_id(),
				'occurred_at' => gmdate( 'c' ),
			);
			if ( 'order_placed' === $type ) {
				$body['payment_method'] = 'cod' === $order->get_payment_method() ? 'COD' : 'PREPAID';
				$body['amount']         = number_format( (float) $order->get_total(), 2, '.', '' );
				$body['customer']       = array_filter( array( 'phone' => (string) $order->get_billing_phone(), 'email' => (string) $order->get_billing_email() ), 'strlen' );
				$aid                    = ( function_exists( 'WC' ) && WC()->session ) ? (string) WC()->session->get( 'bigship_cx_assessment' ) : '';
				if ( preg_match( '/^[0-9a-f-]{36}$/', $aid ) ) {
					$body['assessment_id'] = $aid;
				}
			}
			$res = BigShip_Checkout_Api_Client::request( 'POST', '/cx-risk/orders/events', $body, array( 'timeout' => self::CALL_TIMEOUT ) );
			if ( $res['status'] >= 200 && $res['status'] < 300 ) {
				return;
			}
			if ( ( 0 === $res['status'] || $res['status'] >= 500 ) && $attempt < 2 ) {
				wp_schedule_single_event( time() + 300, self::RETRY_HOOK, array( $order->get_id(), $type, $attempt + 1 ) );
			}
		} catch ( \Throwable $e ) {
			return; // never affects the order
		}
	}

	public static function retry_event( $order_id, $type, $attempt ) {
		$order = wc_get_order( (int) $order_id );
		if ( $order && in_array( $type, array( 'order_placed', 'order_cancelled' ), true ) ) {
			self::send( $order, $type, (int) $attempt );
		}
	}
}
