<?php
/**
 * Admin screen: WooCommerce → Zipsip (admin.php?page=zipsip).
 *
 * Every state-changing action is a POST to admin-post.php protected by a per-action nonce and the
 * manage_woocommerce capability. The OAuth callback (GET with code/state) is protected by the single-use state.
 * All output is escaped. Credentials are never rendered.
 *
 * @package Zipsip
 */

defined( 'ABSPATH' ) || exit;

final class ZipSip_Admin {

	const PAGE       = 'zipsip';
	const CAPABILITY = 'manage_woocommerce';
	const ACTIONS    = array( 'connect', 'sync', 'test', 'heartbeat', 'disconnect', 'checkout_save', 'checkout_restore' );

	public static function init() {
		add_action( 'admin_menu', array( __CLASS__, 'menu' ) );
		add_action( 'admin_init', array( __CLASS__, 'maybe_handle_callback' ), 20 );
		add_action( 'admin_enqueue_scripts', array( __CLASS__, 'assets' ) );
		foreach ( self::ACTIONS as $action ) {
			add_action( 'admin_post_zipsip_' . $action, array( __CLASS__, 'handle_' . $action ) );
		}
		add_filter( 'plugin_action_links_' . plugin_basename( ZIPSIP_FILE ), array( __CLASS__, 'action_links' ) );
	}

	public static function menu() {
		add_submenu_page( 'woocommerce', __( 'Zipsip', 'zipsip' ), __( 'Zipsip', 'zipsip' ), self::CAPABILITY, self::PAGE, array( __CLASS__, 'render' ) );
	}

	public static function action_links( $links ) {
		array_unshift( $links, '<a href="' . esc_url( self::page_url() ) . '">' . esc_html__( 'Settings', 'zipsip' ) . '</a>' );
		return $links;
	}

	public static function assets( $hook ) {
		if ( false === strpos( (string) $hook, self::PAGE ) ) {
			// Order screens (legacy and HPOS) get the Address Intelligence panel styles.
			if ( in_array( (string) $hook, array( 'post.php', 'woocommerce_page_wc-orders' ), true ) ) {
				wp_enqueue_style( 'zipsip-ai', plugins_url( 'assets/address-intelligence.css', ZIPSIP_FILE ), array(), ZipSip_Plugin::asset_version( 'assets/address-intelligence.css' ) );
			}
			return;
		}
		wp_enqueue_style( 'zipsip-admin', plugins_url( 'assets/admin.css', ZIPSIP_FILE ), array(), ZipSip_Plugin::asset_version( 'assets/admin.css' ) );
	}

	private static function page_url( array $args = array() ) {
		return add_query_arg( array_merge( array( 'page' => self::PAGE ), $args ), admin_url( 'admin.php' ) );
	}

	private static function guard( $action ) {
		if ( ! current_user_can( self::CAPABILITY ) ) {
			wp_die( esc_html__( 'You are not allowed to manage Zipsip.', 'zipsip' ), 403 );
		}
		check_admin_referer( 'zipsip_' . $action );
	}

	private static function done( $type, $message ) {
		ZipSip_Store::notice( $type, $message );
		wp_safe_redirect( self::page_url() );
		exit;
	}

	// ---- OAuth callback -------------------------------------------------------------------------------------------
	public static function maybe_handle_callback() {
		// phpcs:ignore WordPress.Security.NonceVerification.Recommended -- page routing only; the callback validates state.
		if ( ! isset( $_GET['page'] ) || self::PAGE !== $_GET['page'] ) {
			return;
		}
		if ( ! current_user_can( self::CAPABILITY ) ) {
			return;
		}
		// One-click start from the Zipsip console (?zipsip_autoconnect=1). The merchant still approves in Zipsip.
		// phpcs:ignore WordPress.Security.NonceVerification.Recommended -- starts only the consent flow; nothing is changed without approval.
		if ( ! empty( $_GET['zipsip_autoconnect'] ) && ! ZipSip_Store::is_connected() && ZipSip_Requirements::all_ok() ) {
			// phpcs:ignore WordPress.Security.NonceVerification.Recommended
			$return = isset( $_GET['zipsip_return'] ) ? esc_url_raw( wp_unslash( $_GET['zipsip_return'] ) ) : '';
			$url    = ZipSip_Connect::start( $return );
			if ( is_wp_error( $url ) ) {
				self::done( 'error', $url->get_error_message() );
			}
			wp_redirect( $url ); // phpcs:ignore WordPress.Security.SafeRedirect.wp_redirect_wp_redirect -- validated Zipsip consent URL.
			exit;
		}
		$result = ZipSip_Connect::callback();
		if ( null === $result ) {
			return;
		}
		if ( is_wp_error( $result ) ) {
			self::done( 'error', $result->get_error_message() );
		}
		if ( ZipSip_Connect::$return_url ) {
			wp_redirect( ZipSip_Connect::$return_url ); // phpcs:ignore WordPress.Security.SafeRedirect.wp_redirect_wp_redirect -- host validated at start().
			exit;
		}
		$state     = ZipSip_Store::state();
		$activated = ! empty( $state['last_checklist']['activated'] );
		self::done(
			$activated ? 'success' : 'warning',
			$activated
				? __( 'Store connected to Zipsip and the integration test passed. No checkout behaviour has been changed.', 'zipsip' )
				: __( 'Store connected to Zipsip, but the integration test reported issues. See the checklist below.', 'zipsip' )
		);
	}

	// ---- actions ----------------------------------------------------------------------------------------------------
	public static function handle_connect() {
		self::guard( 'connect' );
		if ( ! ZipSip_Requirements::all_ok() ) {
			self::done( 'error', __( 'Resolve the compatibility issues before connecting.', 'zipsip' ) );
		}
		$url = ZipSip_Connect::start();
		if ( is_wp_error( $url ) ) {
			self::done( 'error', $url->get_error_message() );
		}
		// External, validated Zipsip consent URL (see ZipSip_Connect::is_allowed_authorize_url).
		wp_redirect( $url ); // phpcs:ignore WordPress.Security.SafeRedirect.wp_redirect_wp_redirect
		exit;
	}

	public static function handle_sync() {
		self::guard( 'sync' );
		$r = ZipSip_Sync::sync();
		self::done( $r['ok'] ? 'success' : 'error', $r['ok']
			/* translators: 1: entitlements outcome, 2: configuration outcome. */
			? sprintf( __( 'Synchronised. Entitlements: %1$s. Configuration: %2$s.', 'zipsip' ), $r['entitlements'], $r['config'] )
			: __( 'Synchronisation failed. Zipsip may be unavailable; normal checkout is unaffected.', 'zipsip' ) );
	}

	public static function handle_test() {
		self::guard( 'test' );
		$ok = ZipSip_Sync::run_activation_flow();
		self::done( $ok ? 'success' : 'warning', $ok ? __( 'Integration test passed. Connector is ACTIVE.', 'zipsip' ) : __( 'Integration test did not pass. See the checklist.', 'zipsip' ) );
	}

	public static function handle_heartbeat() {
		self::guard( 'heartbeat' );
		$r = ZipSip_Heartbeat::send();
		self::done( 200 === $r['status'] ? 'success' : 'error', 200 === $r['status'] ? __( 'Heartbeat sent.', 'zipsip' ) : __( 'Heartbeat failed.', 'zipsip' ) );
	}

	public static function handle_disconnect() {
		self::guard( 'disconnect' );
		ZipSip_Connect::disconnect();
		self::done( 'success', __( 'Disconnected. Zipsip credentials were revoked and removed from this site.', 'zipsip' ) );
	}

	public static function handle_checkout_save() {
		self::guard( 'checkout_save' );
		// phpcs:disable WordPress.Security.NonceVerification.Missing -- verified in guard().
		$flag  = static function ( $k ) {
			return ! empty( $_POST[ $k ] );
		};
		$color = isset( $_POST['zsc_primary_color'] ) ? sanitize_hex_color( wp_unslash( $_POST['zsc_primary_color'] ) ) : '';
		$logo  = isset( $_POST['zsc_logo_url'] ) ? esc_url_raw( trim( wp_unslash( $_POST['zsc_logo_url'] ) ), array( 'https', 'http' ) ) : '';
		// phpcs:enable
		if ( '' !== $logo && 'https' !== wp_parse_url( $logo, PHP_URL_SCHEME ) && ! ZipSip_Api_Client::allow_http() ) {
			self::done( 'error', __( 'The logo address must start with https://.', 'zipsip' ) );
		}
		$changes = array(
			'logo_url'      => $logo,
			'primary_color' => $color ? $color : '#1d4ed8',
			'address_fill'  => $flag( 'zsc_address_fill' ),
			'address_risk'  => $flag( 'zsc_address_risk' ),
			'otp'           => $flag( 'zsc_otp' ),
			'cod'           => $flag( 'zsc_cod' ),
			'prepaid'       => $flag( 'zsc_prepaid' ),
		);
		if ( ! $changes['cod'] && ! $changes['prepaid'] ) {
			self::done( 'error', __( 'Keep at least one of Cash on Delivery or prepaid payments available.', 'zipsip' ) );
		}
		$enable = $flag( 'zsc_enabled' );
		ZipSip_Checkout::save_settings( $changes );
		if ( $enable && ZipSip_Checkout::blockers() ) {
			ZipSip_Checkout::save_settings( array( 'enabled' => false ) );
			self::done( 'error', __( 'Settings saved, but Zipsip Checkout was not enabled:', 'zipsip' ) . ' ' . implode( ' ', ZipSip_Checkout::blockers() ) );
		}
		ZipSip_Checkout::save_settings( array( 'enabled' => $enable ) );
		self::done(
			'success',
			$enable
				? __( 'Zipsip Checkout is live: customers now get it on your checkout page.', 'zipsip' )
				: __( 'Settings saved. Customers still get the standard WooCommerce checkout.', 'zipsip' )
		);
	}

	public static function handle_checkout_restore() {
		self::guard( 'checkout_restore' );
		ZipSip_Checkout::save_settings( array( 'enabled' => false ) );
		self::done( 'success', __( 'Standard WooCommerce checkout restored. Your Zipsip Checkout settings are kept for later.', 'zipsip' ) );
	}

	// ---- rendering --------------------------------------------------------------------------------------------------
	private static function button( $action, $label, $primary = false, $confirm = '' ) {
		echo '<form method="post" action="' . esc_url( admin_url( 'admin-post.php' ) ) . '" class="bsc-inline"' . ( $confirm ? ' onsubmit="return confirm(\'' . esc_js( $confirm ) . '\');"' : '' ) . '>';
		echo '<input type="hidden" name="action" value="' . esc_attr( 'zipsip_' . $action ) . '">';
		wp_nonce_field( 'zipsip_' . $action );
		submit_button( $label, $primary ? 'primary' : 'secondary', 'submit', false, array( 'id' => 'bsc-' . $action ) );
		echo '</form>';
	}

	private static function badge( $text, $kind ) {
		return '<span class="bsc-badge bsc-' . esc_attr( $kind ) . '">' . esc_html( $text ) . '</span>';
	}

	private static function when( $ts ) {
		/* translators: %s: human readable time difference. */
		return $ts ? sprintf( __( '%s ago', 'zipsip' ), human_time_diff( (int) $ts ) ) : '—';
	}

	/** One switch: disabled (with the reason) when the feature is not available on this store. */
	private static function feature_toggle( $name, $label, $checked, $available, $why ) {
		echo '<label class="bsc-toggle' . ( $available ? '' : ' bsc-disabled' ) . '"><input type="checkbox" name="' . esc_attr( $name ) . '" value="1"' . checked( $checked && $available, true, false ) . disabled( ! $available, true, false ) . '> ' . esc_html( $label ) . '</label>';
		if ( ! $available ) {
			// A disabled box is not posted: keep the stored choice so it applies once the feature becomes available.
			echo '<input type="hidden" name="' . esc_attr( $name ) . '" value="' . ( $checked ? '1' : '' ) . '">';
			echo ' <span class="bsc-muted">' . esc_html( $why ) . '</span>';
		}
		echo '<br>';
	}

	private static function render_checkout( $connected ) {
		$s        = ZipSip_Checkout::settings();
		$blockers = ZipSip_Checkout::blockers();
		$active   = ZipSip_Checkout::is_active();
		$type     = ZipSip_Checkout::checkout_type();
		$gateways = ZipSip_Checkout::payment_gateways();
		$af_ok    = ZipSip_Modules::is_active( 'ADDRESS_FILL' ) && array() !== ZipSip_Address_Fill::settings();
		$ai_ok    = ZipSip_Address_Intelligence::is_available();
		$has_cod  = isset( $gateways['cod'] );
		$has_pre  = (bool) array_filter(
			$gateways,
			static function ( $g ) {
				return 'prepaid' === $g['kind'] && $g['supported'];
			}
		);
		$preview  = function_exists( 'wc_get_checkout_url' ) ? add_query_arg( ZipSip_Checkout::PREVIEW, '1', wc_get_checkout_url() ) : '';
		$not_on   = __( 'Not available: not purchased, not enabled in Zipsip, or Zipsip unreachable.', 'zipsip' );
		?>
		<h2 id="zsc-settings"><?php esc_html_e( 'Zipsip Checkout', 'zipsip' ); ?></h2>
		<p class="bsc-muted"><?php esc_html_e( 'A branded, mobile-first checkout on your existing checkout page. WooCommerce still calculates prices, shipping, taxes and coupons, creates the order and runs your payment methods. Nothing changes for customers until you enable it.', 'zipsip' ); ?></p>
		<div class="bsc-grid">
			<div class="bsc-card">
				<h3><?php esc_html_e( 'Status', 'zipsip' ); ?></h3>
				<table class="widefat striped bsc-kv" id="zsc-status">
					<tr><th><?php esc_html_e( 'Checkout shown to customers', 'zipsip' ); ?></th><td id="zsc-live">
						<?php
						// phpcs:ignore WordPress.Security.EscapeOutput.OutputNotEscaped -- badge() escapes.
						echo $active ? self::badge( __( 'Zipsip Checkout', 'zipsip' ), 'ok' ) : ( ! empty( $s['enabled'] ) ? self::badge( __( 'Standard (Zipsip Checkout blocked)', 'zipsip' ), 'bad' ) : self::badge( __( 'Standard WooCommerce', 'zipsip' ), 'muted' ) );
						?>
					</td></tr>
					<tr><th><?php esc_html_e( 'Store connection', 'zipsip' ); ?></th><td><?php echo $connected ? self::badge( __( 'Connected', 'zipsip' ), 'ok' ) : self::badge( __( 'Not connected', 'zipsip' ), 'bad' ); // phpcs:ignore WordPress.Security.EscapeOutput.OutputNotEscaped ?></td></tr>
					<tr><th><?php esc_html_e( 'Checkout page type', 'zipsip' ); ?></th><td id="zsc-type"><?php echo esc_html( 'blocks' === $type ? __( 'Checkout block', 'zipsip' ) : ( 'classic' === $type ? __( 'Classic (shortcode)', 'zipsip' ) : __( 'Not detected', 'zipsip' ) ) ); ?></td></tr>
					<tr><th><?php esc_html_e( 'Payment methods', 'zipsip' ); ?></th><td>
						<?php
						foreach ( $gateways as $g ) {
							// phpcs:ignore WordPress.Security.EscapeOutput.OutputNotEscaped -- badge() escapes.
							echo esc_html( $g['title'] ) . ' ' . ( $g['supported'] ? self::badge( __( 'Supported', 'zipsip' ), 'ok' ) : self::badge( __( 'Standard checkout only', 'zipsip' ), 'pending' ) ) . '<br>';
						}
						if ( ! $gateways ) {
							esc_html_e( 'None enabled in WooCommerce → Settings → Payments.', 'zipsip' );
						}
						?>
					</td></tr>
				</table>
				<?php if ( $blockers ) : ?>
					<ul class="bsc-checklist" id="zsc-blockers">
						<?php foreach ( $blockers as $code => $msg ) : ?>
							<li class="bad" data-blocker="<?php echo esc_attr( $code ); ?>"><?php echo esc_html( '✗ ' . $msg ); ?></li>
						<?php endforeach; ?>
					</ul>
				<?php endif; ?>
				<p class="bsc-actions">
					<?php if ( ! $blockers && $preview ) : ?>
						<a class="button" id="zsc-preview" target="_blank" rel="noopener" href="<?php echo esc_url( $preview ); ?>"><?php esc_html_e( 'Preview checkout', 'zipsip' ); ?></a>
					<?php endif; ?>
					<?php
					if ( ! empty( $s['enabled'] ) ) {
						self::button( 'checkout_restore', __( 'Restore default WooCommerce checkout', 'zipsip' ), false, __( 'Switch customers back to the standard WooCommerce checkout?', 'zipsip' ) );
					}
					?>
				</p>
				<p class="bsc-muted"><?php esc_html_e( 'Preview needs at least one product in your cart. Order-pay and order-received pages always use WooCommerce, and customers can always reach the standard checkout through the link at the bottom of Zipsip Checkout.', 'zipsip' ); ?></p>
			</div>
			<div class="bsc-card">
				<h3><?php esc_html_e( 'Settings', 'zipsip' ); ?></h3>
				<form method="post" action="<?php echo esc_url( admin_url( 'admin-post.php' ) ); ?>" id="zsc-form">
					<input type="hidden" name="action" value="zipsip_checkout_save">
					<?php wp_nonce_field( 'zipsip_checkout_save' ); ?>
					<p><label class="bsc-toggle"><input type="checkbox" name="zsc_enabled" id="zsc-enabled" value="1" <?php checked( ! empty( $s['enabled'] ) ); ?> <?php disabled( (bool) $blockers && empty( $s['enabled'] ) ); ?>> <strong><?php esc_html_e( 'Enable Zipsip Checkout for customers', 'zipsip' ); ?></strong></label></p>
					<h4><?php esc_html_e( 'Branding', 'zipsip' ); ?></h4>
					<p><label for="zsc-logo"><?php esc_html_e( 'Logo URL (leave empty to use your site logo)', 'zipsip' ); ?></label><br>
						<input type="url" class="regular-text" id="zsc-logo" name="zsc_logo_url" value="<?php echo esc_attr( $s['logo_url'] ); ?>" placeholder="https://"></p>
					<p><label for="zsc-color"><?php esc_html_e( 'Primary colour', 'zipsip' ); ?></label><br>
						<input type="color" id="zsc-color" name="zsc_primary_color" value="<?php echo esc_attr( $s['primary_color'] ); ?>"></p>
					<h4><?php esc_html_e( 'Features', 'zipsip' ); ?></h4>
					<p>
						<?php
						self::feature_toggle( 'zsc_address_fill', __( 'Address Autofill (saved addresses)', 'zipsip' ), ! empty( $s['address_fill'] ), $af_ok, $not_on );
						self::feature_toggle( 'zsc_otp', __( 'Mobile OTP verification (optional for the customer; needed for saved addresses)', 'zipsip' ), ! empty( $s['otp'] ), $af_ok, __( 'Part of Address Fill.', 'zipsip' ) . ' ' . $not_on );
						self::feature_toggle( 'zsc_address_risk', __( 'Address Intelligence (quality check and correction suggestions)', 'zipsip' ), ! empty( $s['address_risk'] ), $ai_ok, $not_on );
						?>
					</p>
					<h4><?php esc_html_e( 'Payments', 'zipsip' ); ?></h4>
					<p>
						<?php
						self::feature_toggle( 'zsc_cod', __( 'Cash on Delivery', 'zipsip' ), ! empty( $s['cod'] ), $has_cod, __( 'Enable Cash on delivery in WooCommerce → Settings → Payments.', 'zipsip' ) );
						self::feature_toggle( 'zsc_prepaid', __( 'Prepaid payments (UPI, cards, net banking through your WooCommerce payment methods)', 'zipsip' ), ! empty( $s['prepaid'] ), $has_pre, __( 'Enable an online payment method in WooCommerce → Settings → Payments.', 'zipsip' ) );
						?>
						<span class="bsc-muted"><?php esc_html_e( 'Applied while Zipsip Checkout is enabled. CX Risk COD rules (if purchased) still apply on top.', 'zipsip' ); ?></span>
					</p>
					<?php submit_button( __( 'Save checkout settings', 'zipsip' ), 'primary', 'submit', false, array( 'id' => 'zsc-save' ) ); ?>
				</form>
			</div>
		</div>
		<?php
	}

	public static function render() {
		if ( ! current_user_can( self::CAPABILITY ) ) {
			return;
		}
		$state     = ZipSip_Store::state();
		$connected = ZipSip_Store::is_connected();
		$checks    = ZipSip_Requirements::checks();
		$all_ok    = ZipSip_Requirements::all_ok();
		$inst      = ZipSip_Store::installation();
		$status    = isset( $state['installation_status'] ) ? (string) $state['installation_status'] : ( $connected ? 'AUTHORIZED' : 'NOT CONNECTED' );
		$checklist = isset( $state['last_checklist'] ) ? $state['last_checklist'] : null;
		$mock      = ! empty( $state['entitlements']['subscription_source_is_mock'] );
		$notice    = ZipSip_Store::pop_notice();
		?>
		<div class="wrap bsc">
			<h1><?php esc_html_e( 'Zipsip', 'zipsip' ); ?> <span class="bsc-version">v<?php echo esc_html( ZIPSIP_VERSION ); ?></span></h1>
			<?php if ( $notice ) : ?>
				<div class="notice notice-<?php echo esc_attr( in_array( $notice['type'], array( 'success', 'warning', 'error' ), true ) ? $notice['type'] : 'info' ); ?>"><p><?php echo esc_html( $notice['message'] ); ?></p></div>
			<?php endif; ?>
			<?php if ( $mock ) : ?>
				<div class="notice notice-warning"><p><strong><?php esc_html_e( 'Development mode:', 'zipsip' ); ?></strong> <?php esc_html_e( 'VaaS login and subscriptions are MOCKED by the local Zipsip service. Not real purchases.', 'zipsip' ); ?></p></div>
			<?php endif; ?>
			<div class="bsc-banner"><?php esc_html_e( 'Address Fill adds a phone-verification and saved-address widget, and Address Risk adds advisory address feedback and an order review panel, only while each is purchased, enabled in Zipsip and reachable. Neither blocks checkout, holds orders or changes COD and payment availability. If Zipsip is unavailable, your normal WooCommerce checkout works exactly as before.', 'zipsip' ); ?></div>

			<h2><?php esc_html_e( 'Setup', 'zipsip' ); ?></h2>
			<ol class="bsc-steps">
				<li class="<?php echo esc_attr( $all_ok ? 'done' : 'todo' ); ?>"><?php esc_html_e( 'Compatibility checks', 'zipsip' ); ?></li>
				<li class="<?php echo esc_attr( $connected ? 'done' : 'todo' ); ?>"><?php esc_html_e( 'Connect Zipsip account', 'zipsip' ); ?></li>
				<li class="<?php echo esc_attr( ! empty( $state['last_sync_at'] ) && $connected ? 'done' : 'todo' ); ?>"><?php esc_html_e( 'Sync entitlements & configuration', 'zipsip' ); ?></li>
				<li class="<?php echo esc_attr( 'ACTIVE' === $status ? 'done' : 'todo' ); ?>"><?php esc_html_e( 'Integration test & activation', 'zipsip' ); ?></li>
			</ol>

			<div class="bsc-grid">
				<div class="bsc-card">
					<h3><?php esc_html_e( 'Connection', 'zipsip' ); ?></h3>
					<table class="widefat striped bsc-kv" id="bsc-connection">
						<tr><th><?php esc_html_e( 'Status', 'zipsip' ); ?></th><td id="bsc-status"><?php echo $connected ? self::badge( __( 'Connected', 'zipsip' ), 'ok' ) : self::badge( __( 'Not connected', 'zipsip' ), 'muted' ); // phpcs:ignore WordPress.Security.EscapeOutput.OutputNotEscaped -- badge() escapes. ?></td></tr>
						<tr><th><?php esc_html_e( 'Installation state', 'zipsip' ); ?></th><td id="bsc-installation-state"><?php echo esc_html( $status ); ?></td></tr>
						<tr><th><?php esc_html_e( 'Health', 'zipsip' ); ?></th><td><?php echo esc_html( isset( $state['health'] ) ? $state['health'] : '—' ); ?></td></tr>
						<tr><th><?php esc_html_e( 'Environment', 'zipsip' ); ?></th><td><?php echo esc_html( ZipSip_Installation::environment() ); ?></td></tr>
						<tr><th><?php esc_html_e( 'Installation ID', 'zipsip' ); ?></th><td><code><?php echo esc_html( isset( $inst['uid'] ) ? substr( $inst['uid'], 0, 8 ) . '…' : '—' ); ?></code></td></tr>
						<tr><th><?php esc_html_e( 'Store URL', 'zipsip' ); ?></th><td><?php echo esc_html( ZipSip_Api_Client::site_identity() ); ?></td></tr>
						<tr><th><?php esc_html_e( 'Configuration revision', 'zipsip' ); ?></th><td><?php echo esc_html( isset( $state['config']['revision'] ) ? (string) $state['config']['revision'] : '—' ); ?></td></tr>
						<tr><th><?php esc_html_e( 'Last sync', 'zipsip' ); ?></th><td><?php echo esc_html( self::when( isset( $state['last_sync_at'] ) ? $state['last_sync_at'] : 0 ) ); ?></td></tr>
						<tr><th><?php esc_html_e( 'Last heartbeat', 'zipsip' ); ?></th><td><?php echo esc_html( self::when( isset( $state['last_heartbeat_at'] ) ? $state['last_heartbeat_at'] : 0 ) ); ?></td></tr>
					</table>
					<p class="bsc-actions">
						<?php
						if ( ! $connected ) {
							self::button( 'connect', __( 'Connect Zipsip Account', 'zipsip' ), true );
						} else {
							self::button( 'sync', __( 'Sync now', 'zipsip' ) );
							self::button( 'test', __( 'Run integration test', 'zipsip' ) );
							self::button( 'heartbeat', __( 'Send heartbeat', 'zipsip' ) );
							self::button( 'disconnect', __( 'Disconnect', 'zipsip' ), false, __( 'Disconnect this store from Zipsip? Credentials will be revoked.', 'zipsip' ) );
						}
						?>
					</p>
				</div>
				<div class="bsc-card">
					<h3><?php esc_html_e( 'Compatibility', 'zipsip' ); ?></h3>
					<table class="widefat striped bsc-kv" id="bsc-compat">
						<?php foreach ( $checks as $key => $c ) : ?>
							<tr data-check="<?php echo esc_attr( $key ); ?>"><th><?php echo esc_html( $c['label'] ); ?></th><td><?php echo $c['ok'] ? self::badge( __( 'OK', 'zipsip' ), 'ok' ) : self::badge( __( 'Action needed', 'zipsip' ), 'bad' ); // phpcs:ignore WordPress.Security.EscapeOutput.OutputNotEscaped ?> <span class="bsc-muted"><?php echo esc_html( $c['detail'] ); ?></span></td></tr>
						<?php endforeach; ?>
					</table>
					<?php if ( $checklist ) : ?>
						<h4><?php esc_html_e( 'Last integration test', 'zipsip' ); ?> — <?php echo $checklist['activated'] ? self::badge( __( 'Passed', 'zipsip' ), 'ok' ) : self::badge( __( 'Not passed', 'zipsip' ), 'bad' ); // phpcs:ignore WordPress.Security.EscapeOutput.OutputNotEscaped ?></h4>
						<ul class="bsc-checklist" id="bsc-checklist">
							<?php foreach ( array_merge( (array) $checklist['client'], (array) $checklist['server'] ) as $name => $ok ) : ?>
								<li class="<?php echo esc_attr( $ok ? 'ok' : 'bad' ); ?>"><?php echo esc_html( ( $ok ? '✓ ' : '✗ ' ) . str_replace( '_', ' ', (string) $name ) ); ?></li>
							<?php endforeach; ?>
						</ul>
					<?php endif; ?>
				</div>
			</div>

			<?php self::render_checkout( $connected ); ?>

			<h2><?php esc_html_e( 'Products', 'zipsip' ); ?></h2>
			<p class="bsc-muted"><?php esc_html_e( 'Purchases are made in VaaS. Status is computed by Zipsip; changing settings in WordPress cannot enable a product.', 'zipsip' ); ?></p>
			<div class="bsc-products" id="bsc-products">
				<?php foreach ( ZipSip_Modules::definitions() as $code => $def ) : ?>
					<?php $st = ZipSip_Modules::status( $code ); ?>
					<?php
					// Only Address Fill and Address Risk are offered; other modules are listed only for stores that already have them.
					if ( 'CX_RISK' === $code && ! $st['purchased'] ) {
						continue;
					}
					?>
					<div class="bsc-card bsc-product" data-product="<?php echo esc_attr( $code ); ?>">
						<h3><?php echo esc_html( $def['name'] ); ?></h3>
						<p><?php echo esc_html( $def['description'] ); ?></p>
						<p class="bsc-badges">
							<?php
							// phpcs:disable WordPress.Security.EscapeOutput.OutputNotEscaped -- badge() escapes.
							echo $st['purchased'] ? self::badge( __( 'Purchased', 'zipsip' ), 'ok' ) : self::badge( __( 'Not purchased', 'zipsip' ), 'muted' );
							if ( $st['purchased'] ) {
								echo $st['licensed'] ? self::badge( __( 'Licence valid', 'zipsip' ), 'ok' ) : self::badge( __( 'Licence inactive', 'zipsip' ), 'bad' );
							}
							echo $st['enabled'] ? self::badge( __( 'Enabled in Zipsip', 'zipsip' ), 'ok' ) : self::badge( __( 'Not enabled', 'zipsip' ), 'muted' );
							echo $st['implementation_ready'] ? self::badge( __( 'Available', 'zipsip' ), 'ok' ) : self::badge( __( 'Implementation pending', 'zipsip' ), 'pending' );
							echo $st['active'] ? self::badge( __( 'Active on checkout', 'zipsip' ), 'ok' ) : self::badge( __( 'Not active on checkout', 'zipsip' ), 'muted' );
							// phpcs:enable
							?>
						</p>
						<p class="bsc-muted"><?php echo esc_html( sprintf( /* translators: %s: reason code */ __( 'Server status: %s', 'zipsip' ), $st['reason'] ) ); ?></p>
					</div>
				<?php endforeach; ?>
			</div>
		</div>
		<?php
	}
}
