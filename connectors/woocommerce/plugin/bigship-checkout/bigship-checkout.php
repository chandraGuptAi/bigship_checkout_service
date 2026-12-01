<?php
/**
 * Plugin Name:       BigShip Checkout
 * Plugin URI:        https://bigship.in/
 * Description:       Connects this WooCommerce store to BigShip Checkout. Address Fill (phone verification, consented saved addresses, autofill) and Address Intelligence (advisory address quality feedback and merchant review) and CX Risk (explainable order risk with merchant-configured COD and prepaid policies, advisory by default) for Classic Checkout and Checkout Blocks. Normal checkout always continues if BigShip is unavailable.
 * Version:           0.4.0
 * Requires at least: 6.2
 * Requires PHP:      7.4
 * Requires Plugins:  woocommerce
 * Author:            BigShip
 * License:           Proprietary
 * Text Domain:       bigship-checkout
 * WC requires at least: 8.0
 * WC tested up to:   9.5
 *
 * @package BigShipCheckout
 */

defined( 'ABSPATH' ) || exit;

define( 'BIGSHIP_CHECKOUT_VERSION', '0.4.0' );
define( 'BIGSHIP_CHECKOUT_FILE', __FILE__ );
define( 'BIGSHIP_CHECKOUT_DIR', plugin_dir_path( __FILE__ ) );
define( 'BIGSHIP_CHECKOUT_MIN_PHP', '7.4' );
define( 'BIGSHIP_CHECKOUT_MIN_WP', '6.2' );
define( 'BIGSHIP_CHECKOUT_MIN_WC', '8.0' );
define( 'BIGSHIP_CHECKOUT_API_CONTRACT', 'v1' );

require_once BIGSHIP_CHECKOUT_DIR . 'includes/core/class-requirements.php';
require_once BIGSHIP_CHECKOUT_DIR . 'includes/core/class-store.php';
require_once BIGSHIP_CHECKOUT_DIR . 'includes/api/class-api-client.php';
require_once BIGSHIP_CHECKOUT_DIR . 'includes/installation/class-installation.php';
require_once BIGSHIP_CHECKOUT_DIR . 'includes/authentication/class-connect.php';
require_once BIGSHIP_CHECKOUT_DIR . 'includes/configuration/class-sync.php';
require_once BIGSHIP_CHECKOUT_DIR . 'includes/heartbeat/class-heartbeat.php';
require_once BIGSHIP_CHECKOUT_DIR . 'includes/modules/class-modules.php';
require_once BIGSHIP_CHECKOUT_DIR . 'includes/address-fill/class-address-fill.php';
require_once BIGSHIP_CHECKOUT_DIR . 'includes/address-intelligence/class-address-intelligence.php';
require_once BIGSHIP_CHECKOUT_DIR . 'includes/cx-risk/class-cx-risk.php';
require_once BIGSHIP_CHECKOUT_DIR . 'includes/core/class-plugin.php';

if ( is_admin() ) {
	require_once BIGSHIP_CHECKOUT_DIR . 'admin/class-admin.php';
}

// Declare HPOS and Checkout Blocks compatibility. Order data is touched only through WC_Order APIs (HPOS-safe).
add_action(
	'before_woocommerce_init',
	static function () {
		if ( class_exists( '\Automattic\WooCommerce\Utilities\FeaturesUtil' ) ) {
			\Automattic\WooCommerce\Utilities\FeaturesUtil::declare_compatibility( 'custom_order_tables', BIGSHIP_CHECKOUT_FILE, true );
			\Automattic\WooCommerce\Utilities\FeaturesUtil::declare_compatibility( 'cart_checkout_blocks', BIGSHIP_CHECKOUT_FILE, true );
		}
	}
);

register_activation_hook( __FILE__, array( 'BigShip_Checkout_Plugin', 'activate' ) );
register_deactivation_hook( __FILE__, array( 'BigShip_Checkout_Plugin', 'deactivate' ) );

add_action( 'plugins_loaded', array( 'BigShip_Checkout_Plugin', 'boot' ) );
