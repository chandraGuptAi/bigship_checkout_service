<?php
/**
 * Build settings: where this copy of Zipsip connects, so sellers never edit wp-config.php.
 *
 * scripts/build_plugin_zip.py packages this file as is for the production build and rewrites it for a test build
 * (--api-base, --connect-hosts). ZIPSIP_API_BASE / ZIPSIP_CONNECT_HOSTS in wp-config.php, or the zipsip_api_base
 * filter, still override these values (local development).
 *
 * @package Zipsip
 */

defined( 'ABSPATH' ) || exit;

define( 'ZIPSIP_DEFAULT_API_BASE', 'https://voiceai.bigship.direct:8200/api/checkout/v1' );
// Extra hosts the merchant's browser may be sent to for approval (the Zipsip console), comma-separated. The API host
// is always allowed.
define( 'ZIPSIP_DEFAULT_CONNECT_HOSTS', 'zipsip.bigship.direct' );
