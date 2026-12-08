<?php
/**
 * Zipsip Checkout: a branded, mobile-first checkout that replaces the WooCommerce checkout page in place.
 *
 * How it works (docs/WOOCOMMERCE_CUSTOM_CHECKOUT.md):
 * - The checkout page keeps its URL. When the merchant has switched Zipsip Checkout on, the checkout block
 *   (pre_render_block) or the [woocommerce_checkout] shortcode (pre_do_shortcode_tag) renders our container instead
 *   of the native form. No page is created, no redirect is issued, and no theme, WordPress or WooCommerce file is
 *   touched. Switching it off (or deactivating the plugin) removes the filters, so the native checkout returns.
 * - The browser talks only to this WordPress site: the WooCommerce Store API for cart, shipping, coupons, totals,
 *   order creation and payment, plus the existing Zipsip REST routes for Address Fill and Address Risk. WooCommerce
 *   recalculates every amount server-side; nothing financial sent by the browser is trusted.
 * - Payments go through the merchant's own WooCommerce gateways (process_payment via the Store API). Gateways that
 *   redirect or open their own payment page (e.g. Razorpay) keep their flow; gateways that need their own card fields
 *   on the page are offered through the standard checkout instead.
 * - Fail-safe: the order-pay and order-received endpoints, an empty cart, an incompatible checkout page or
 *   ?zipsip_native=1 always get the native checkout, and the page links to it if anything goes wrong.
 *
 * @package Zipsip
 */

defined( 'ABSPATH' ) || exit;

final class ZipSip_Checkout {

	const OPTION     = 'zipsip_checkout';
	const NATIVE_ARG = 'zipsip_native';
	const PREVIEW    = 'zipsip_preview';

	/** True while this request renders Zipsip Checkout (other modules then keep their widgets out). */
	private static $rendering = false;

	/** Request-local memo: the gates are checked on every payment-gateway listing. */
	private static $blockers = null;

	public static function defaults() {
		return array(
			'enabled'          => false,
			'logo_url'         => '',
			'primary_color'    => '#1d4ed8',
			'address_fill'     => true,
			'address_risk'     => true,
			'otp'              => true,
			'cod'              => true,
			'prepaid'          => true,
			'updated_at'       => 0,
		);
	}

	public static function settings() {
		$v = get_option( self::OPTION, array() );
		return array_merge( self::defaults(), is_array( $v ) ? $v : array() );
	}

	public static function save_settings( array $changes ) {
		$s               = array_merge( self::settings(), $changes );
		$s['updated_at'] = time();
		update_option( self::OPTION, array_intersect_key( $s, self::defaults() ), false );
		self::$blockers = null;
	}

	public static function is_rendering() {
		return self::$rendering;
	}

	// ------------------------------------------------------------------------------------------------ gates

	/** The page WooCommerce uses as checkout, or null. */
	private static function checkout_page() {
		$id = function_exists( 'wc_get_page_id' ) ? (int) wc_get_page_id( 'checkout' ) : 0;
		$p  = $id > 0 ? get_post( $id ) : null;
		return $p && 'publish' === $p->post_status ? $p : null;
	}

	/** 'blocks' | 'classic' | '' (unknown: page builder or custom markup we must not touch). */
	public static function checkout_type() {
		$p = self::checkout_page();
		if ( ! $p ) {
			return '';
		}
		if ( function_exists( 'has_block' ) && has_block( 'woocommerce/checkout', $p ) ) {
			return 'blocks';
		}
		return has_shortcode( (string) $p->post_content, 'woocommerce_checkout' ) ? 'classic' : '';
	}

	/**
	 * Why Zipsip Checkout cannot run on this site (empty when it can). Shown to the merchant as an actionable list.
	 *
	 * @return array<string, string> code => message
	 */
	public static function blockers() {
		if ( null !== self::$blockers ) {
			return self::$blockers;
		}
		$out = array();
		if ( ! ZipSip_Store::is_connected() ) {
			$out['not_connected'] = __( 'Connect this store to Zipsip first.', 'zipsip' );
		}
		if ( ! ZipSip_Requirements::all_ok() ) {
			$out['requirements'] = __( 'Resolve the compatibility checks on this page.', 'zipsip' );
		}
		if ( ! class_exists( '\Automattic\WooCommerce\StoreApi\StoreApi' ) ) {
			$out['store_api'] = __( 'This WooCommerce version does not provide the Store API. Update WooCommerce.', 'zipsip' );
		}
		if ( ! self::checkout_page() ) {
			$out['no_checkout_page'] = __( 'No published checkout page is set in WooCommerce → Settings → Advanced.', 'zipsip' );
		} elseif ( '' === self::checkout_type() ) {
			$out['unknown_checkout'] = __( 'The checkout page contains neither the Checkout block nor the [woocommerce_checkout] shortcode (for example a page-builder layout). The native checkout is kept.', 'zipsip' );
		}
		if ( ! self::payment_gateways( true ) ) {
			$out['no_gateways'] = __( 'No enabled WooCommerce payment method can be used by Zipsip Checkout.', 'zipsip' );
		}
		return self::$blockers = $out;
	}

	/** Enabled by the merchant AND every safety gate passes. */
	public static function is_active() {
		$s = self::settings();
		return ! empty( $s['enabled'] ) && ! self::blockers();
	}

	/** A shop manager opening the checkout with ?zipsip_preview=1 sees Zipsip Checkout even while it is switched off. */
	private static function is_preview() {
		// phpcs:ignore WordPress.Security.NonceVerification.Recommended -- read-only view switch, capability-checked.
		return ! empty( $_GET[ self::PREVIEW ] ) && current_user_can( 'manage_woocommerce' ) && ! self::blockers();
	}

	/** Decide, on the checkout page, whether this request gets Zipsip Checkout. */
	private static function should_replace() {
		if ( is_admin() || wp_doing_ajax() || ( defined( 'REST_REQUEST' ) && REST_REQUEST ) || is_feed() ) {
			return false;
		}
		if ( ! function_exists( 'is_checkout' ) || ! is_checkout() || is_wc_endpoint_url() ) {
			return false; // order-pay, order-received and other endpoints stay native (payment retry, confirmation)
		}
		// phpcs:ignore WordPress.Security.NonceVerification.Recommended -- read-only escape hatch to the native checkout.
		if ( ! empty( $_GET[ self::NATIVE_ARG ] ) ) {
			return false;
		}
		if ( ! function_exists( 'WC' ) || ! WC()->cart || WC()->cart->is_empty() ) {
			return false; // WooCommerce's own empty-cart message
		}
		return self::is_active() || self::is_preview();
	}

	// ------------------------------------------------------------------------------------------------ boot

	public static function init() {
		add_filter( 'woocommerce_available_payment_gateways', array( __CLASS__, 'filter_gateways' ), 95, 1 );
		if ( is_admin() ) {
			add_action( 'admin_notices', array( __CLASS__, 'admin_notice' ) );
			return;
		}
		// Late priority: core's _wp_add_block_level_preset_styles (priority 10) returns null on this filter, which would
		// discard an earlier short-circuit.
		add_filter( 'pre_render_block', array( __CLASS__, 'pre_render_block' ), 999, 2 );
		add_filter( 'pre_do_shortcode_tag', array( __CLASS__, 'pre_shortcode' ), 5, 2 );
	}

	/** Block checkout: render our container instead of the checkout block (its own scripts are then never loaded). */
	public static function pre_render_block( $pre, $block ) {
		if ( null !== $pre || ! is_array( $block ) || 'woocommerce/checkout' !== ( isset( $block['blockName'] ) ? $block['blockName'] : '' ) ) {
			return $pre;
		}
		return self::should_replace() ? self::render( 'blocks' ) : $pre;
	}

	/** Classic checkout: render our container instead of the [woocommerce_checkout] shortcode. */
	public static function pre_shortcode( $pre, $tag ) {
		if ( false !== $pre || 'woocommerce_checkout' !== $tag ) {
			return $pre;
		}
		return self::should_replace() ? self::render( 'classic' ) : $pre;
	}

	// ------------------------------------------------------------------------------------------------ payments

	/** Gateways whose process_payment works without their own fields on the page (redirect / offline / hosted). */
	private static function gateway_supported( $gw ) {
		$supported = in_array( $gw->id, array( 'cod', 'bacs', 'cheque' ), true ) || ! $gw->has_fields();
		return (bool) apply_filters( 'zipsip_checkout_gateway_supported', $supported, $gw );
	}

	/**
	 * Enabled WooCommerce gateways described for the checkout (never secrets: id, title, plain description, kind).
	 *
	 * @param bool $supported_only Only gateways Zipsip Checkout can drive.
	 */
	public static function payment_gateways( $supported_only = false ) {
		if ( ! function_exists( 'WC' ) || ! WC()->payment_gateways() ) {
			return array();
		}
		$out = array();
		foreach ( WC()->payment_gateways()->payment_gateways() as $gw ) {
			if ( 'yes' !== $gw->enabled ) {
				continue;
			}
			$ok = self::gateway_supported( $gw );
			if ( $supported_only && ! $ok ) {
				continue;
			}
			$out[ $gw->id ] = array(
				'id'          => (string) $gw->id,
				'title'       => wp_strip_all_tags( (string) $gw->get_title() ),
				'description' => wp_strip_all_tags( (string) $gw->get_description() ),
				'kind'        => 'cod' === $gw->id ? 'cod' : 'prepaid',
				'supported'   => $ok,
			);
		}
		return $out;
	}

	/**
	 * Merchant's COD / prepaid switches. Applied server-side (Store API, classic and order-pay alike) only while Zipsip
	 * Checkout is active, so a tampered request cannot use a method the merchant turned off.
	 */
	public static function filter_gateways( $gateways ) {
		if ( ! is_array( $gateways ) || ( is_admin() && ! wp_doing_ajax() ) || ! self::is_active() ) {
			return $gateways;
		}
		$s = self::settings();
		foreach ( $gateways as $id => $gw ) {
			$cod = 'cod' === $id;
			if ( ( $cod && empty( $s['cod'] ) ) || ( ! $cod && empty( $s['prepaid'] ) ) ) {
				unset( $gateways[ $id ] );
			}
		}
		return $gateways;
	}

	// ------------------------------------------------------------------------------------------------ features

	/** What the checkout may offer: a local switch can only narrow what Zipsip reports operational, never widen it. */
	public static function features() {
		$s  = self::settings();
		$af = ! empty( $s['address_fill'] ) ? ZipSip_Address_Fill::client_config() : null;
		$ai = ! empty( $s['address_risk'] ) ? ZipSip_Address_Intelligence::client_config() : null;
		if ( $af && empty( $s['otp'] ) ) {
			$af = null; // Address Fill identifies the customer by OTP; without OTP there is nothing to offer
		}
		return array(
			'address_fill' => $af,
			'address_risk' => $ai,
		);
	}

	// ------------------------------------------------------------------------------------------------ render

	private static function logo_url() {
		$s = self::settings();
		if ( '' !== (string) $s['logo_url'] ) {
			return (string) $s['logo_url'];
		}
		$id = (int) get_theme_mod( 'custom_logo' );
		$u  = $id ? wp_get_attachment_image_url( $id, 'medium' ) : '';
		return $u ? (string) $u : '';
	}

	/** Country and state lists from WooCommerce, limited to where the store sells / ships. */
	private static function geography() {
		$c         = WC()->countries;
		$ship      = (array) $c->get_shipping_countries();
		$sell      = (array) $c->get_allowed_countries();
		$states    = array();
		foreach ( array_unique( array_merge( array_keys( $ship ), array_keys( $sell ) ) ) as $code ) {
			$st = $c->get_states( $code );
			if ( is_array( $st ) && $st ) {
				$states[ $code ] = array_map( 'html_entity_decode', $st );
			}
		}
		$base = $c->get_base_country();
		return array(
			'shipping'  => array_map( 'html_entity_decode', $ship ),
			'billing'   => array_map( 'html_entity_decode', $sell ),
			'states'    => $states,
			'default'   => isset( $ship[ $base ] ) ? $base : (string) key( $ship ),
		);
	}

	/** Field requirements WooCommerce will enforce, so the form asks for the same things. */
	private static function field_rules() {
		$f = WC()->countries->get_address_fields( WC()->countries->get_base_country(), 'billing_' );
		$r = static function ( $k ) use ( $f ) {
			return ! empty( $f[ $k ]['required'] );
		};
		return array(
			'last_name' => $r( 'billing_last_name' ),
			'phone'     => true, // delivery partners need a phone number; Zipsip Checkout always asks for one
			'company'   => false,
		);
	}

	private static function render( $type ) {
		self::$rendering = true;
		$s       = self::settings();
		$preview = ! self::is_active();
		$base    = plugins_url( 'assets/', ZIPSIP_FILE );
		wp_enqueue_style( 'zipsip-checkout', $base . 'checkout.css', array(), ZipSip_Plugin::asset_version( 'assets/checkout.css' ) );
		wp_enqueue_script( 'zipsip-checkout', $base . 'checkout.js', array(), ZipSip_Plugin::asset_version( 'assets/checkout.js' ), true );
		$terms = function_exists( 'wc_terms_and_conditions_checkbox_enabled' ) && wc_terms_and_conditions_checkbox_enabled();
		$cfg   = array(
			'storeApi'    => esc_url_raw( rest_url( 'wc/store/v1/' ) ),
			'nonce'       => wp_create_nonce( 'wc_store_api' ),
			'type'        => $type,
			'preview'     => $preview,
			'store'       => wp_specialchars_decode( get_bloginfo( 'name' ), ENT_QUOTES ),
			'logo'        => esc_url_raw( self::logo_url() ),
			'color'       => preg_match( '/^#[0-9a-f]{6}$/i', (string) $s['primary_color'] ) ? (string) $s['primary_color'] : '#1d4ed8',
			'gateways'    => self::payment_gateways(),
			'geo'         => self::geography(),
			'rules'       => self::field_rules(),
			'features'    => self::features(),
			'loggedIn'    => is_user_logged_in(),
			'terms'       => $terms ? array( 'url' => esc_url_raw( (string) get_permalink( wc_terms_and_conditions_page_id() ) ) ) : null,
			'urls'        => array(
				'cart'   => esc_url_raw( wc_get_cart_url() ),
				'shop'   => esc_url_raw( wc_get_page_permalink( 'shop' ) ),
				'native' => esc_url_raw( add_query_arg( self::NATIVE_ARG, '1', wc_get_checkout_url() ) ),
				'login'  => esc_url_raw( wc_get_page_permalink( 'myaccount' ) ),
			),
			'i18n'        => self::strings(),
		);
		if ( $cfg['features']['address_fill'] ) {
			$cfg['features']['address_fill']['i18n'] = ZipSip_Address_Fill::strings();
		}
		wp_add_inline_script( 'zipsip-checkout', 'window.ZipSipCheckout = ' . wp_json_encode( $cfg ) . ';', 'before' );

		$native = esc_url( $cfg['urls']['native'] );
		$html   = '<div id="zipsip-checkout" class="zsc" style="--zsc-primary:' . esc_attr( $cfg['color'] ) . '" data-type="' . esc_attr( $type ) . '">';
		if ( $preview ) {
			$html .= '<div class="zsc-preview-banner" role="status">' . esc_html__( 'Preview: only you see Zipsip Checkout. Customers still get the standard checkout until you enable it.', 'zipsip' ) . '</div>';
		}
		$html .= '<div class="zsc-boot" aria-busy="true"><div class="zsc-spinner" aria-hidden="true"></div><p>' . esc_html__( 'Loading secure checkout…', 'zipsip' ) . '</p>'
			. '<p class="zsc-boot-fallback" hidden>' . esc_html__( 'Checkout is taking longer than usual.', 'zipsip' ) . ' <a href="' . $native . '">' . esc_html__( 'Use the standard checkout', 'zipsip' ) . '</a></p></div>';
		$html .= '<noscript><p class="zsc-noscript">' . esc_html__( 'JavaScript is needed for this checkout.', 'zipsip' ) . ' <a href="' . $native . '">' . esc_html__( 'Use the standard checkout', 'zipsip' ) . '</a></p></noscript>';
		$html .= '</div>';
		return $html;
	}

	private static function strings() {
		return array(
			'secure'         => __( 'Secure checkout', 'zipsip' ),
			'fastCheckout'   => __( 'Fast Checkout', 'zipsip' ),
			'fastPromo'      => __( 'Verify your mobile once and your address fills in one tap.', 'zipsip' ),
			'storeAt'        => __( 'Shopping at', 'zipsip' ),
			'contact'        => __( 'Contact', 'zipsip' ),
			'fullName'       => __( 'Full name', 'zipsip' ),
			'mobile'         => __( 'Mobile number', 'zipsip' ),
			'email'          => __( 'Email address', 'zipsip' ),
			'shipping'       => __( 'Delivery address', 'zipsip' ),
			'country'        => __( 'Country', 'zipsip' ),
			'pincode'        => __( 'PIN code', 'zipsip' ),
			'postcode'       => __( 'Postcode', 'zipsip' ),
			'house'          => __( 'Flat, house no., building', 'zipsip' ),
			'street'         => __( 'Area, street, sector', 'zipsip' ),
			'landmark'       => __( 'Landmark (optional)', 'zipsip' ),
			'landmarkPrefix' => __( 'Landmark:', 'zipsip' ),
			'city'           => __( 'City', 'zipsip' ),
			'state'          => __( 'State', 'zipsip' ),
			'select'         => __( 'Select…', 'zipsip' ),
			'billingSame'    => __( 'Billing address is the same as delivery address', 'zipsip' ),
			'billing'        => __( 'Billing address', 'zipsip' ),
			'delivery'       => __( 'Delivery method', 'zipsip' ),
			'enterAddress'   => __( 'Enter your delivery address to see delivery options.', 'zipsip' ),
			'noRates'        => __( 'Sorry, we do not deliver to this address yet. Check the PIN code or try another address.', 'zipsip' ),
			'free'           => __( 'Free', 'zipsip' ),
			'payment'        => __( 'Payment', 'zipsip' ),
			'noPayment'      => __( 'No payment method is available for this order.', 'zipsip' ),
			'morePayment'    => __( 'More payment options are available on the standard checkout.', 'zipsip' ),
			'useNative'      => __( 'Use the standard checkout', 'zipsip' ),
			'summary'        => __( 'Order summary', 'zipsip' ),
			'showSummary'    => __( 'Show order summary', 'zipsip' ),
			'hideSummary'    => __( 'Hide order summary', 'zipsip' ),
			'qty'            => __( 'Quantity', 'zipsip' ),
			'remove'         => __( 'Remove', 'zipsip' ),
			'coupon'         => __( 'Coupon code', 'zipsip' ),
			'apply'          => __( 'Apply', 'zipsip' ),
			'subtotal'       => __( 'Subtotal', 'zipsip' ),
			'discount'       => __( 'Discount', 'zipsip' ),
			'shippingCost'   => __( 'Shipping', 'zipsip' ),
			'tax'            => __( 'Tax', 'zipsip' ),
			'fees'           => __( 'Fees', 'zipsip' ),
			'total'          => __( 'Total', 'zipsip' ),
			'note'           => __( 'Order note (optional)', 'zipsip' ),
			'terms'          => __( 'I have read and agree to the terms and conditions', 'zipsip' ),
			'termsRequired'  => __( 'Please accept the terms and conditions.', 'zipsip' ),
			'place'          => __( 'Place order', 'zipsip' ),
			'pay'            => __( 'Pay', 'zipsip' ),
			'placing'        => __( 'Placing your order…', 'zipsip' ),
			'required'       => __( 'This field is required.', 'zipsip' ),
			'invalidName'    => __( 'Enter your first and last name.', 'zipsip' ),
			'invalidPhone'   => __( 'Enter a valid 10-digit mobile number.', 'zipsip' ),
			'invalidEmail'   => __( 'Enter a valid email address.', 'zipsip' ),
			'invalidPin'     => __( 'Enter a valid 6-digit PIN code.', 'zipsip' ),
			'fixErrors'      => __( 'Please check the highlighted fields.', 'zipsip' ),
			'loadFailed'     => __( 'We could not load your cart. Please refresh the page.', 'zipsip' ),
			'genericError'   => __( 'Something went wrong. Please try again.', 'zipsip' ),
			'uncertain'      => __( 'We could not confirm whether your order went through. Please do not pay again yet: check your email or your account for an order confirmation first.', 'zipsip' ),
			'orderPlacedMaybe' => __( 'Your cart is now empty, which usually means the order was placed. Check your email for the confirmation.', 'zipsip' ),
			'paymentFailed'  => __( 'Payment was not completed. You can choose a payment method and try again.', 'zipsip' ),
			'redirecting'    => __( 'Redirecting to complete your payment…', 'zipsip' ),
			'cartUpdated'    => __( 'Your cart was updated. Please review the order summary.', 'zipsip' ),
			'loginPrompt'    => __( 'Have an account?', 'zipsip' ),
			'login'          => __( 'Log in', 'zipsip' ),
			'addressCheck'   => __( 'Address check', 'zipsip' ),
			'didYouMean'     => __( 'Did you mean:', 'zipsip' ),
			'useSuggestion'  => __( 'Use suggestion', 'zipsip' ),
			'keepMine'       => __( 'Keep my address', 'zipsip' ),
			'addressGood'    => __( 'Address looks complete.', 'zipsip' ),
			'verifyOtp'      => __( 'Verify mobile to use saved addresses', 'zipsip' ),
			'verified'       => __( 'Mobile verified', 'zipsip' ),
			/* translators: %s: mobile number */
			'afCodeSent'     => __( 'Enter the code sent to %s', 'zipsip' ),
			/* translators: %s: digit position */
			'afDigit'        => __( 'Digit %s', 'zipsip' ),
			/* translators: %s: seconds */
			'afResendIn'     => __( 'Resend code in %ss', 'zipsip' ),
			'afChecking'     => __( 'Checking your number…', 'zipsip' ),
			/* translators: %s: seconds */
			'afSendIn'       => __( 'Sending a new code in %ss…', 'zipsip' ),
			'afVerifying'    => __( 'Verifying…', 'zipsip' ),
			/* translators: %s: mobile number */
			'afVerifiedAs'   => __( '%s verified', 'zipsip' ),
			'afSavedCount'   => __( 'Deliver to', 'zipsip' ),
			'afChoose'       => __( 'Choose a saved address', 'zipsip' ),
			'afNew'          => __( 'Add a new address', 'zipsip' ),
			'afNewSub'       => __( 'Fill in the form below', 'zipsip' ),
			'afNoSaved'      => __( 'No saved address yet. Fill in the form below and we will save it for your next order.', 'zipsip' ),
			'variation'      => __( 'Option', 'zipsip' ),
			'backToCart'     => __( 'Back to cart', 'zipsip' ),
		);
	}

	// ------------------------------------------------------------------------------------------------ admin

	/** Enabled but not running: tell the merchant why, everywhere in wp-admin, until it is fixed or switched off. */
	public static function admin_notice() {
		if ( ! current_user_can( 'manage_woocommerce' ) ) {
			return;
		}
		$s = self::settings();
		if ( empty( $s['enabled'] ) ) {
			return;
		}
		$b = self::blockers();
		if ( ! $b ) {
			return;
		}
		$url = add_query_arg( array( 'page' => 'zipsip' ), admin_url( 'admin.php' ) ) . '#zsc-settings';
		echo '<div class="notice notice-warning"><p><strong>' . esc_html__( 'Zipsip Checkout is enabled, but customers are getting the standard WooCommerce checkout:', 'zipsip' ) . '</strong> '
			. esc_html( implode( ' ', $b ) ) . ' <a href="' . esc_url( $url ) . '">' . esc_html__( 'Open Zipsip settings', 'zipsip' ) . '</a></p></div>';
	}

	/** Plugin deactivation restores the native checkout; reactivation never re-enables it on its own. */
	public static function on_deactivate() {
		$s = self::settings();
		if ( ! empty( $s['enabled'] ) ) {
			self::save_settings( array( 'enabled' => false ) );
		}
	}
}
