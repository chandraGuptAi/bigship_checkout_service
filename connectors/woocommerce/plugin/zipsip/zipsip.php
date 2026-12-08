<?php
/**
 * Plugin Name:       Zipsip
 * Plugin URI:        https://bigship.in/
 * Description:       Connects your WooCommerce store to Zipsip, enabling Address Fill through phone-based verification, retrieval of previously saved customer addresses and automatic checkout autofill. Also includes Address Risk, which uses AI to assess address quality, identify potential issues and provide actionable insights for merchant review, and an optional Zipsip-branded checkout that the merchant can switch on in place of the standard WooCommerce checkout.
 * Version:           0.6.0
 * Requires at least: 6.2
 * Requires PHP:      7.4
 * Requires Plugins:  woocommerce
 * Author:            Zipsip
 * License:           Proprietary
 * Text Domain:       zipsip
 * WC requires at least: 8.0
 * WC tested up to:   9.5
 *
 * @package Zipsip
 */

defined( 'ABSPATH' ) || exit;

define( 'ZIPSIP_VERSION', '0.6.0' );
define( 'ZIPSIP_FILE', __FILE__ );
define( 'ZIPSIP_DIR', plugin_dir_path( __FILE__ ) );
define( 'ZIPSIP_MIN_PHP', '7.4' );
define( 'ZIPSIP_MIN_WP', '6.2' );
define( 'ZIPSIP_MIN_WC', '8.0' );
define( 'ZIPSIP_API_CONTRACT', 'v1' );
require_once ZIPSIP_DIR . 'includes/core/build-config.php';  // built-in API address and console host(s)
require_once ZIPSIP_DIR . 'includes/core/class-requirements.php';
require_once ZIPSIP_DIR . 'includes/core/class-store.php';
require_once ZIPSIP_DIR . 'includes/api/class-api-client.php';
require_once ZIPSIP_DIR . 'includes/installation/class-installation.php';
require_once ZIPSIP_DIR . 'includes/authentication/class-connect.php';
require_once ZIPSIP_DIR . 'includes/configuration/class-sync.php';
require_once ZIPSIP_DIR . 'includes/heartbeat/class-heartbeat.php';
require_once ZIPSIP_DIR . 'includes/modules/class-modules.php';
require_once ZIPSIP_DIR . 'includes/address-fill/class-address-fill.php';
require_once ZIPSIP_DIR . 'includes/address-intelligence/class-address-intelligence.php';
require_once ZIPSIP_DIR . 'includes/cx-risk/class-cx-risk.php';
require_once ZIPSIP_DIR . 'includes/checkout/class-checkout.php';
require_once ZIPSIP_DIR . 'includes/core/class-plugin.php';

if ( is_admin() ) {
	require_once ZIPSIP_DIR . 'admin/class-admin.php';
}

// Declare HPOS and Checkout Blocks compatibility. Order data is touched only through WC_Order APIs (HPOS-safe).
add_action(
	'before_woocommerce_init',
	static function () {
		if ( class_exists( '\Automattic\WooCommerce\Utilities\FeaturesUtil' ) ) {
			\Automattic\WooCommerce\Utilities\FeaturesUtil::declare_compatibility( 'custom_order_tables', ZIPSIP_FILE, true );
			\Automattic\WooCommerce\Utilities\FeaturesUtil::declare_compatibility( 'cart_checkout_blocks', ZIPSIP_FILE, true );
		}
	}
);

register_activation_hook( __FILE__, array( 'ZipSip_Plugin', 'activate' ) );
register_deactivation_hook( __FILE__, array( 'ZipSip_Plugin', 'deactivate' ) );

add_action( 'plugins_loaded', array( 'ZipSip_Plugin', 'boot' ) );
