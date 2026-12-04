<?php
/**
 * Admin screen: WooCommerce → ZipSip (admin.php?page=zipsip).
 *
 * Every state-changing action is a POST to admin-post.php protected by a per-action nonce and the
 * manage_woocommerce capability. The OAuth callback (GET with code/state) is protected by the single-use state.
 * All output is escaped. Credentials are never rendered.
 *
 * @package ZipSip
 */

defined( 'ABSPATH' ) || exit;

final class ZipSip_Admin {

	const PAGE       = 'zipsip';
	const CAPABILITY = 'manage_woocommerce';
	const ACTIONS    = array( 'connect', 'sync', 'test', 'heartbeat', 'disconnect' );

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
		add_submenu_page( 'woocommerce', __( 'ZipSip', 'zipsip' ), __( 'ZipSip', 'zipsip' ), self::CAPABILITY, self::PAGE, array( __CLASS__, 'render' ) );
	}

	public static function action_links( $links ) {
		array_unshift( $links, '<a href="' . esc_url( self::page_url() ) . '">' . esc_html__( 'Settings', 'zipsip' ) . '</a>' );
		return $links;
	}

	public static function assets( $hook ) {
		if ( false === strpos( (string) $hook, self::PAGE ) ) {
			// Order screens (legacy and HPOS) get the Address Intelligence panel styles.
			if ( in_array( (string) $hook, array( 'post.php', 'woocommerce_page_wc-orders' ), true ) ) {
				wp_enqueue_style( 'zipsip-ai', plugins_url( 'assets/address-intelligence.css', ZIPSIP_FILE ), array(), ZIPSIP_VERSION );
			}
			return;
		}
		wp_enqueue_style( 'zipsip-admin', plugins_url( 'assets/admin.css', ZIPSIP_FILE ), array(), ZIPSIP_VERSION );
	}

	private static function page_url( array $args = array() ) {
		return add_query_arg( array_merge( array( 'page' => self::PAGE ), $args ), admin_url( 'admin.php' ) );
	}

	private static function guard( $action ) {
		if ( ! current_user_can( self::CAPABILITY ) ) {
			wp_die( esc_html__( 'You are not allowed to manage ZipSip.', 'zipsip' ), 403 );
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
		// One-click start from the ZipSip console (?zipsip_autoconnect=1). The merchant still approves in ZipSip.
		// phpcs:ignore WordPress.Security.NonceVerification.Recommended -- starts only the consent flow; nothing is changed without approval.
		if ( ! empty( $_GET['zipsip_autoconnect'] ) && ! ZipSip_Store::is_connected() && ZipSip_Requirements::all_ok() ) {
			// phpcs:ignore WordPress.Security.NonceVerification.Recommended
			$return = isset( $_GET['zipsip_return'] ) ? esc_url_raw( wp_unslash( $_GET['zipsip_return'] ) ) : '';
			$url    = ZipSip_Connect::start( $return );
			if ( is_wp_error( $url ) ) {
				self::done( 'error', $url->get_error_message() );
			}
			wp_redirect( $url ); // phpcs:ignore WordPress.Security.SafeRedirect.wp_redirect_wp_redirect -- validated ZipSip consent URL.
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
				? __( 'Store connected to ZipSip and the integration test passed. No checkout behaviour has been changed.', 'zipsip' )
				: __( 'Store connected to ZipSip, but the integration test reported issues. See the checklist below.', 'zipsip' )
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
		// External, validated ZipSip consent URL (see ZipSip_Connect::is_allowed_authorize_url).
		wp_redirect( $url ); // phpcs:ignore WordPress.Security.SafeRedirect.wp_redirect_wp_redirect
		exit;
	}

	public static function handle_sync() {
		self::guard( 'sync' );
		$r = ZipSip_Sync::sync();
		self::done( $r['ok'] ? 'success' : 'error', $r['ok']
			/* translators: 1: entitlements outcome, 2: configuration outcome. */
			? sprintf( __( 'Synchronised. Entitlements: %1$s. Configuration: %2$s.', 'zipsip' ), $r['entitlements'], $r['config'] )
			: __( 'Synchronisation failed. ZipSip may be unavailable; normal checkout is unaffected.', 'zipsip' ) );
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
		self::done( 'success', __( 'Disconnected. ZipSip credentials were revoked and removed from this site.', 'zipsip' ) );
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
			<h1><?php esc_html_e( 'ZipSip', 'zipsip' ); ?> <span class="bsc-version">v<?php echo esc_html( ZIPSIP_VERSION ); ?></span></h1>
			<?php if ( $notice ) : ?>
				<div class="notice notice-<?php echo esc_attr( in_array( $notice['type'], array( 'success', 'warning', 'error' ), true ) ? $notice['type'] : 'info' ); ?>"><p><?php echo esc_html( $notice['message'] ); ?></p></div>
			<?php endif; ?>
			<?php if ( $mock ) : ?>
				<div class="notice notice-warning"><p><strong><?php esc_html_e( 'Development mode:', 'zipsip' ); ?></strong> <?php esc_html_e( 'VaaS login and subscriptions are MOCKED by the local ZipSip service. Not real purchases.', 'zipsip' ); ?></p></div>
			<?php endif; ?>
			<div class="bsc-banner"><?php esc_html_e( 'Address Fill adds a phone-verification and saved-address widget, and Address Intelligence adds advisory address feedback and an order review panel, only while each is purchased, enabled in ZipSip and reachable. Neither blocks checkout, holds orders or changes COD and payment availability. If ZipSip is unavailable, your normal WooCommerce checkout works exactly as before.', 'zipsip' ); ?></div>

			<h2><?php esc_html_e( 'Setup', 'zipsip' ); ?></h2>
			<ol class="bsc-steps">
				<li class="<?php echo esc_attr( $all_ok ? 'done' : 'todo' ); ?>"><?php esc_html_e( 'Compatibility checks', 'zipsip' ); ?></li>
				<li class="<?php echo esc_attr( $connected ? 'done' : 'todo' ); ?>"><?php esc_html_e( 'Connect ZipSip account', 'zipsip' ); ?></li>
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
							self::button( 'connect', __( 'Connect ZipSip Account', 'zipsip' ), true );
						} else {
							self::button( 'sync', __( 'Sync now', 'zipsip' ) );
							self::button( 'test', __( 'Run integration test', 'zipsip' ) );
							self::button( 'heartbeat', __( 'Send heartbeat', 'zipsip' ) );
							self::button( 'disconnect', __( 'Disconnect', 'zipsip' ), false, __( 'Disconnect this store from ZipSip? Credentials will be revoked.', 'zipsip' ) );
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

			<h2><?php esc_html_e( 'Products', 'zipsip' ); ?></h2>
			<p class="bsc-muted"><?php esc_html_e( 'Purchases are made in VaaS. Status is computed by ZipSip; changing settings in WordPress cannot enable a product.', 'zipsip' ); ?></p>
			<div class="bsc-products" id="bsc-products">
				<?php foreach ( ZipSip_Modules::definitions() as $code => $def ) : ?>
					<?php $st = ZipSip_Modules::status( $code ); ?>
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
							echo $st['enabled'] ? self::badge( __( 'Enabled in ZipSip', 'zipsip' ), 'ok' ) : self::badge( __( 'Not enabled', 'zipsip' ), 'muted' );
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
