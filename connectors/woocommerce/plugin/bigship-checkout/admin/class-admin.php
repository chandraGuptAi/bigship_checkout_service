<?php
/**
 * Admin screen: WooCommerce → BigShip Checkout (admin.php?page=bigship-checkout).
 *
 * Every state-changing action is a POST to admin-post.php protected by a per-action nonce and the
 * manage_woocommerce capability. The OAuth callback (GET with code/state) is protected by the single-use state.
 * All output is escaped. Credentials are never rendered.
 *
 * @package BigShipCheckout
 */

defined( 'ABSPATH' ) || exit;

final class BigShip_Checkout_Admin {

	const PAGE       = 'bigship-checkout';
	const CAPABILITY = 'manage_woocommerce';
	const ACTIONS    = array( 'connect', 'sync', 'test', 'heartbeat', 'disconnect' );

	public static function init() {
		add_action( 'admin_menu', array( __CLASS__, 'menu' ) );
		add_action( 'admin_init', array( __CLASS__, 'maybe_handle_callback' ), 20 );
		add_action( 'admin_enqueue_scripts', array( __CLASS__, 'assets' ) );
		foreach ( self::ACTIONS as $action ) {
			add_action( 'admin_post_bigship_checkout_' . $action, array( __CLASS__, 'handle_' . $action ) );
		}
		add_filter( 'plugin_action_links_' . plugin_basename( BIGSHIP_CHECKOUT_FILE ), array( __CLASS__, 'action_links' ) );
	}

	public static function menu() {
		add_submenu_page( 'woocommerce', __( 'BigShip Checkout', 'bigship-checkout' ), __( 'BigShip Checkout', 'bigship-checkout' ), self::CAPABILITY, self::PAGE, array( __CLASS__, 'render' ) );
	}

	public static function action_links( $links ) {
		array_unshift( $links, '<a href="' . esc_url( self::page_url() ) . '">' . esc_html__( 'Settings', 'bigship-checkout' ) . '</a>' );
		return $links;
	}

	public static function assets( $hook ) {
		if ( false === strpos( (string) $hook, self::PAGE ) ) {
			// Order screens (legacy and HPOS) get the Address Intelligence panel styles.
			if ( in_array( (string) $hook, array( 'post.php', 'woocommerce_page_wc-orders' ), true ) ) {
				wp_enqueue_style( 'bigship-ai', plugins_url( 'assets/address-intelligence.css', BIGSHIP_CHECKOUT_FILE ), array(), BIGSHIP_CHECKOUT_VERSION );
			}
			return;
		}
		wp_enqueue_style( 'bigship-checkout-admin', plugins_url( 'assets/admin.css', BIGSHIP_CHECKOUT_FILE ), array(), BIGSHIP_CHECKOUT_VERSION );
	}

	private static function page_url( array $args = array() ) {
		return add_query_arg( array_merge( array( 'page' => self::PAGE ), $args ), admin_url( 'admin.php' ) );
	}

	private static function guard( $action ) {
		if ( ! current_user_can( self::CAPABILITY ) ) {
			wp_die( esc_html__( 'You are not allowed to manage BigShip Checkout.', 'bigship-checkout' ), 403 );
		}
		check_admin_referer( 'bigship_checkout_' . $action );
	}

	private static function done( $type, $message ) {
		BigShip_Checkout_Store::notice( $type, $message );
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
		// One-click start from the BigShip console (?bigship_autoconnect=1). The merchant still approves in BigShip.
		// phpcs:ignore WordPress.Security.NonceVerification.Recommended -- starts only the consent flow; nothing is changed without approval.
		if ( ! empty( $_GET['bigship_autoconnect'] ) && ! BigShip_Checkout_Store::is_connected() && BigShip_Checkout_Requirements::all_ok() ) {
			// phpcs:ignore WordPress.Security.NonceVerification.Recommended
			$return = isset( $_GET['bigship_return'] ) ? esc_url_raw( wp_unslash( $_GET['bigship_return'] ) ) : '';
			$url    = BigShip_Checkout_Connect::start( $return );
			if ( is_wp_error( $url ) ) {
				self::done( 'error', $url->get_error_message() );
			}
			wp_redirect( $url ); // phpcs:ignore WordPress.Security.SafeRedirect.wp_redirect_wp_redirect -- validated BigShip consent URL.
			exit;
		}
		$result = BigShip_Checkout_Connect::callback();
		if ( null === $result ) {
			return;
		}
		if ( is_wp_error( $result ) ) {
			self::done( 'error', $result->get_error_message() );
		}
		if ( BigShip_Checkout_Connect::$return_url ) {
			wp_redirect( BigShip_Checkout_Connect::$return_url ); // phpcs:ignore WordPress.Security.SafeRedirect.wp_redirect_wp_redirect -- host validated at start().
			exit;
		}
		$state     = BigShip_Checkout_Store::state();
		$activated = ! empty( $state['last_checklist']['activated'] );
		self::done(
			$activated ? 'success' : 'warning',
			$activated
				? __( 'Store connected to BigShip and the integration test passed. No checkout behaviour has been changed.', 'bigship-checkout' )
				: __( 'Store connected to BigShip, but the integration test reported issues. See the checklist below.', 'bigship-checkout' )
		);
	}

	// ---- actions ----------------------------------------------------------------------------------------------------
	public static function handle_connect() {
		self::guard( 'connect' );
		if ( ! BigShip_Checkout_Requirements::all_ok() ) {
			self::done( 'error', __( 'Resolve the compatibility issues before connecting.', 'bigship-checkout' ) );
		}
		$url = BigShip_Checkout_Connect::start();
		if ( is_wp_error( $url ) ) {
			self::done( 'error', $url->get_error_message() );
		}
		// External, validated BigShip consent URL (see BigShip_Checkout_Connect::is_allowed_authorize_url).
		wp_redirect( $url ); // phpcs:ignore WordPress.Security.SafeRedirect.wp_redirect_wp_redirect
		exit;
	}

	public static function handle_sync() {
		self::guard( 'sync' );
		$r = BigShip_Checkout_Sync::sync();
		self::done( $r['ok'] ? 'success' : 'error', $r['ok']
			/* translators: 1: entitlements outcome, 2: configuration outcome. */
			? sprintf( __( 'Synchronised. Entitlements: %1$s. Configuration: %2$s.', 'bigship-checkout' ), $r['entitlements'], $r['config'] )
			: __( 'Synchronisation failed. BigShip may be unavailable; normal checkout is unaffected.', 'bigship-checkout' ) );
	}

	public static function handle_test() {
		self::guard( 'test' );
		$ok = BigShip_Checkout_Sync::run_activation_flow();
		self::done( $ok ? 'success' : 'warning', $ok ? __( 'Integration test passed. Connector is ACTIVE.', 'bigship-checkout' ) : __( 'Integration test did not pass. See the checklist.', 'bigship-checkout' ) );
	}

	public static function handle_heartbeat() {
		self::guard( 'heartbeat' );
		$r = BigShip_Checkout_Heartbeat::send();
		self::done( 200 === $r['status'] ? 'success' : 'error', 200 === $r['status'] ? __( 'Heartbeat sent.', 'bigship-checkout' ) : __( 'Heartbeat failed.', 'bigship-checkout' ) );
	}

	public static function handle_disconnect() {
		self::guard( 'disconnect' );
		BigShip_Checkout_Connect::disconnect();
		self::done( 'success', __( 'Disconnected. BigShip credentials were revoked and removed from this site.', 'bigship-checkout' ) );
	}

	// ---- rendering --------------------------------------------------------------------------------------------------
	private static function button( $action, $label, $primary = false, $confirm = '' ) {
		echo '<form method="post" action="' . esc_url( admin_url( 'admin-post.php' ) ) . '" class="bsc-inline"' . ( $confirm ? ' onsubmit="return confirm(\'' . esc_js( $confirm ) . '\');"' : '' ) . '>';
		echo '<input type="hidden" name="action" value="' . esc_attr( 'bigship_checkout_' . $action ) . '">';
		wp_nonce_field( 'bigship_checkout_' . $action );
		submit_button( $label, $primary ? 'primary' : 'secondary', 'submit', false, array( 'id' => 'bsc-' . $action ) );
		echo '</form>';
	}

	private static function badge( $text, $kind ) {
		return '<span class="bsc-badge bsc-' . esc_attr( $kind ) . '">' . esc_html( $text ) . '</span>';
	}

	private static function when( $ts ) {
		/* translators: %s: human readable time difference. */
		return $ts ? sprintf( __( '%s ago', 'bigship-checkout' ), human_time_diff( (int) $ts ) ) : '—';
	}

	public static function render() {
		if ( ! current_user_can( self::CAPABILITY ) ) {
			return;
		}
		$state     = BigShip_Checkout_Store::state();
		$connected = BigShip_Checkout_Store::is_connected();
		$checks    = BigShip_Checkout_Requirements::checks();
		$all_ok    = BigShip_Checkout_Requirements::all_ok();
		$inst      = BigShip_Checkout_Store::installation();
		$status    = isset( $state['installation_status'] ) ? (string) $state['installation_status'] : ( $connected ? 'AUTHORIZED' : 'NOT CONNECTED' );
		$checklist = isset( $state['last_checklist'] ) ? $state['last_checklist'] : null;
		$mock      = ! empty( $state['entitlements']['subscription_source_is_mock'] );
		$notice    = BigShip_Checkout_Store::pop_notice();
		?>
		<div class="wrap bsc">
			<h1><?php esc_html_e( 'BigShip Checkout', 'bigship-checkout' ); ?> <span class="bsc-version">v<?php echo esc_html( BIGSHIP_CHECKOUT_VERSION ); ?></span></h1>
			<?php if ( $notice ) : ?>
				<div class="notice notice-<?php echo esc_attr( in_array( $notice['type'], array( 'success', 'warning', 'error' ), true ) ? $notice['type'] : 'info' ); ?>"><p><?php echo esc_html( $notice['message'] ); ?></p></div>
			<?php endif; ?>
			<?php if ( $mock ) : ?>
				<div class="notice notice-warning"><p><strong><?php esc_html_e( 'Development mode:', 'bigship-checkout' ); ?></strong> <?php esc_html_e( 'VaaS login and subscriptions are MOCKED by the local BigShip service. Not real purchases.', 'bigship-checkout' ); ?></p></div>
			<?php endif; ?>
			<div class="bsc-banner"><?php esc_html_e( 'Address Fill adds a phone-verification and saved-address widget, and Address Intelligence adds advisory address feedback and an order review panel, only while each is purchased, enabled in BigShip and reachable. Neither blocks checkout, holds orders or changes COD and payment availability. If BigShip is unavailable, your normal WooCommerce checkout works exactly as before.', 'bigship-checkout' ); ?></div>

			<h2><?php esc_html_e( 'Setup', 'bigship-checkout' ); ?></h2>
			<ol class="bsc-steps">
				<li class="<?php echo esc_attr( $all_ok ? 'done' : 'todo' ); ?>"><?php esc_html_e( 'Compatibility checks', 'bigship-checkout' ); ?></li>
				<li class="<?php echo esc_attr( $connected ? 'done' : 'todo' ); ?>"><?php esc_html_e( 'Connect BigShip account', 'bigship-checkout' ); ?></li>
				<li class="<?php echo esc_attr( ! empty( $state['last_sync_at'] ) && $connected ? 'done' : 'todo' ); ?>"><?php esc_html_e( 'Sync entitlements & configuration', 'bigship-checkout' ); ?></li>
				<li class="<?php echo esc_attr( 'ACTIVE' === $status ? 'done' : 'todo' ); ?>"><?php esc_html_e( 'Integration test & activation', 'bigship-checkout' ); ?></li>
			</ol>

			<div class="bsc-grid">
				<div class="bsc-card">
					<h3><?php esc_html_e( 'Connection', 'bigship-checkout' ); ?></h3>
					<table class="widefat striped bsc-kv" id="bsc-connection">
						<tr><th><?php esc_html_e( 'Status', 'bigship-checkout' ); ?></th><td id="bsc-status"><?php echo $connected ? self::badge( __( 'Connected', 'bigship-checkout' ), 'ok' ) : self::badge( __( 'Not connected', 'bigship-checkout' ), 'muted' ); // phpcs:ignore WordPress.Security.EscapeOutput.OutputNotEscaped -- badge() escapes. ?></td></tr>
						<tr><th><?php esc_html_e( 'Installation state', 'bigship-checkout' ); ?></th><td id="bsc-installation-state"><?php echo esc_html( $status ); ?></td></tr>
						<tr><th><?php esc_html_e( 'Health', 'bigship-checkout' ); ?></th><td><?php echo esc_html( isset( $state['health'] ) ? $state['health'] : '—' ); ?></td></tr>
						<tr><th><?php esc_html_e( 'Environment', 'bigship-checkout' ); ?></th><td><?php echo esc_html( BigShip_Checkout_Installation::environment() ); ?></td></tr>
						<tr><th><?php esc_html_e( 'Installation ID', 'bigship-checkout' ); ?></th><td><code><?php echo esc_html( isset( $inst['uid'] ) ? substr( $inst['uid'], 0, 8 ) . '…' : '—' ); ?></code></td></tr>
						<tr><th><?php esc_html_e( 'Store URL', 'bigship-checkout' ); ?></th><td><?php echo esc_html( BigShip_Checkout_Api_Client::site_identity() ); ?></td></tr>
						<tr><th><?php esc_html_e( 'Configuration revision', 'bigship-checkout' ); ?></th><td><?php echo esc_html( isset( $state['config']['revision'] ) ? (string) $state['config']['revision'] : '—' ); ?></td></tr>
						<tr><th><?php esc_html_e( 'Last sync', 'bigship-checkout' ); ?></th><td><?php echo esc_html( self::when( isset( $state['last_sync_at'] ) ? $state['last_sync_at'] : 0 ) ); ?></td></tr>
						<tr><th><?php esc_html_e( 'Last heartbeat', 'bigship-checkout' ); ?></th><td><?php echo esc_html( self::when( isset( $state['last_heartbeat_at'] ) ? $state['last_heartbeat_at'] : 0 ) ); ?></td></tr>
					</table>
					<p class="bsc-actions">
						<?php
						if ( ! $connected ) {
							self::button( 'connect', __( 'Connect BigShip Account', 'bigship-checkout' ), true );
						} else {
							self::button( 'sync', __( 'Sync now', 'bigship-checkout' ) );
							self::button( 'test', __( 'Run integration test', 'bigship-checkout' ) );
							self::button( 'heartbeat', __( 'Send heartbeat', 'bigship-checkout' ) );
							self::button( 'disconnect', __( 'Disconnect', 'bigship-checkout' ), false, __( 'Disconnect this store from BigShip? Credentials will be revoked.', 'bigship-checkout' ) );
						}
						?>
					</p>
				</div>
				<div class="bsc-card">
					<h3><?php esc_html_e( 'Compatibility', 'bigship-checkout' ); ?></h3>
					<table class="widefat striped bsc-kv" id="bsc-compat">
						<?php foreach ( $checks as $key => $c ) : ?>
							<tr data-check="<?php echo esc_attr( $key ); ?>"><th><?php echo esc_html( $c['label'] ); ?></th><td><?php echo $c['ok'] ? self::badge( __( 'OK', 'bigship-checkout' ), 'ok' ) : self::badge( __( 'Action needed', 'bigship-checkout' ), 'bad' ); // phpcs:ignore WordPress.Security.EscapeOutput.OutputNotEscaped ?> <span class="bsc-muted"><?php echo esc_html( $c['detail'] ); ?></span></td></tr>
						<?php endforeach; ?>
					</table>
					<?php if ( $checklist ) : ?>
						<h4><?php esc_html_e( 'Last integration test', 'bigship-checkout' ); ?> — <?php echo $checklist['activated'] ? self::badge( __( 'Passed', 'bigship-checkout' ), 'ok' ) : self::badge( __( 'Not passed', 'bigship-checkout' ), 'bad' ); // phpcs:ignore WordPress.Security.EscapeOutput.OutputNotEscaped ?></h4>
						<ul class="bsc-checklist" id="bsc-checklist">
							<?php foreach ( array_merge( (array) $checklist['client'], (array) $checklist['server'] ) as $name => $ok ) : ?>
								<li class="<?php echo esc_attr( $ok ? 'ok' : 'bad' ); ?>"><?php echo esc_html( ( $ok ? '✓ ' : '✗ ' ) . str_replace( '_', ' ', (string) $name ) ); ?></li>
							<?php endforeach; ?>
						</ul>
					<?php endif; ?>
				</div>
			</div>

			<h2><?php esc_html_e( 'Products', 'bigship-checkout' ); ?></h2>
			<p class="bsc-muted"><?php esc_html_e( 'Purchases are made in VaaS. Status is computed by BigShip; changing settings in WordPress cannot enable a product.', 'bigship-checkout' ); ?></p>
			<div class="bsc-products" id="bsc-products">
				<?php foreach ( BigShip_Checkout_Modules::definitions() as $code => $def ) : ?>
					<?php $st = BigShip_Checkout_Modules::status( $code ); ?>
					<div class="bsc-card bsc-product" data-product="<?php echo esc_attr( $code ); ?>">
						<h3><?php echo esc_html( $def['name'] ); ?></h3>
						<p><?php echo esc_html( $def['description'] ); ?></p>
						<p class="bsc-badges">
							<?php
							// phpcs:disable WordPress.Security.EscapeOutput.OutputNotEscaped -- badge() escapes.
							echo $st['purchased'] ? self::badge( __( 'Purchased', 'bigship-checkout' ), 'ok' ) : self::badge( __( 'Not purchased', 'bigship-checkout' ), 'muted' );
							if ( $st['purchased'] ) {
								echo $st['licensed'] ? self::badge( __( 'Licence valid', 'bigship-checkout' ), 'ok' ) : self::badge( __( 'Licence inactive', 'bigship-checkout' ), 'bad' );
							}
							echo $st['enabled'] ? self::badge( __( 'Enabled in BigShip', 'bigship-checkout' ), 'ok' ) : self::badge( __( 'Not enabled', 'bigship-checkout' ), 'muted' );
							echo $st['implementation_ready'] ? self::badge( __( 'Available', 'bigship-checkout' ), 'ok' ) : self::badge( __( 'Implementation pending', 'bigship-checkout' ), 'pending' );
							echo $st['active'] ? self::badge( __( 'Active on checkout', 'bigship-checkout' ), 'ok' ) : self::badge( __( 'Not active on checkout', 'bigship-checkout' ), 'muted' );
							// phpcs:enable
							?>
						</p>
						<p class="bsc-muted"><?php echo esc_html( sprintf( /* translators: %s: reason code */ __( 'Server status: %s', 'bigship-checkout' ), $st['reason'] ) ); ?></p>
					</div>
				<?php endforeach; ?>
			</div>
		</div>
		<?php
	}
}
