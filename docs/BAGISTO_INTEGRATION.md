# Bagisto Integration

Status: implemented on 2026-12-18. Unit-tested only; the Postgres integration suite has not been run against these changes yet.

The service now supports two store platforms. **WooCommerce** uses the WordPress plugin in `connectors/woocommerce`.
**Bagisto** (Laravel) uses the Bagisto plugin `Bigship\Zipsip`, which lives in the Bagisto store's repository under
`packages/Bigship/Zipsip`. Both connectors call the same v1 API. Existing WordPress connectors keep working: every new
field is optional and defaults to WooCommerce.

## What changed in the service

| Area | Change |
|---|---|
| `stores.platform` | Accepts `woocommerce` and `bagisto` (migration `0013`). It is set from the installation's platform when the merchant approves the store. A disconnected store may move from one platform to the other; a connected one gets `409 platform_mismatch` |
| `plugin_installations` | New columns `platform` (default `woocommerce`) and `platform_version` (the Bagisto version) |
| `POST /plugins/installations` | Optional `platform` field. WooCommerce still requires `wp_version`; Bagisto requires `platform_version` instead. Missing fields give `422` with issue `wp_version_required` / `platform_version_required` |
| `POST /plugins/heartbeat` | Optional `platform_version` |
| `POST /plugins/activation` | The required checklist depends on the platform. WooCommerce: `wordpress_compatible`, `woocommerce_active`. Bagisto: `bagisto_compatible`. Both platforms: `php_compatible`, `credentials_valid`, `entitlements_synced`, `configuration_synced`, `heartbeat_sent`, `checkout_unaffected` |
| `POST /connect/initiate` | The redirect URI must be the callback of the installation's platform on the same site. WooCommerce: `<site>/wp-admin/admin.php?page=zipsip`. Bagisto: `<site>/<admin prefix>/zipsip/callback`, with no query. The admin prefix is a single `[A-Za-z0-9_-]` segment because it is configurable in Bagisto |
| Approval redirect | `code`/`state` are appended with `?` or `&` as needed. Previously `&` was assumed, because the WordPress callback already had a query |
| Releases and versions | `min_supported_connector_version` and update offers are computed **per platform**. A WordPress release never makes a Bagisto connector `upgrade_required`, and a WordPress ZIP is never offered to a Bagisto installation |
| Consent screen | `GET /connect/authorize` returns `installation.platform` and `installation.platform_version`. The mock VaaS page shows the platform |

## State codes

The service uses WooCommerce's Indian state codes. Bagisto differs for `OD`/`OR`, `TS`/`TG` and `UK`/`UT`, and it has
no `LA` (Ladakh) or `DH`. The service already accepts Bagisto's codes on input, because `or`, `tg` and `ut` are
aliases in `app/shared/address/normalize.py`. The Bagisto plugin converts the codes in addresses it receives
(`Bigship\Zipsip\Support\States`).

## Connector flow (Bagisto)

This is the same flow as WordPress (see WOOCOMMERCE_INTEGRATION §3):

1. Register the installation: `POST /plugins/installations` with `platform: "bagisto"`.
2. Start the connection: `POST /connect/initiate` with PKCE S256 and `redirect_uri=<APP_URL>/<admin>/zipsip/callback`.
3. The merchant approves the store on the consent screen.
4. Exchange the code: `POST /connect/token`.
5. Sync, send a heartbeat and report the checklist: `/stores/{id}/entitlements`, `/stores/{id}/config`,
   `/plugins/heartbeat` and `/plugins/activation`.
6. At checkout, call the Address Fill API with the store token and the customer session: OTP, addresses, `select`,
   `confirm` and save.

## Not done yet

- The Postgres integration tests for the Bagisto path (register → connect → token → activation) have not been written.
  `tests/integration/phase2.py` has the harness to build on.
- Nothing has been tested end to end against a running Bagisto store yet.
- There is no release pipeline for the Bagisto connector, because it ships in the store's own repository.
  `plugin_releases` has no `bagisto` rows, so Bagisto installations get no update offers and no minimum version.
- Address Intelligence and CX Risk are not wired into the Bagisto checkout yet. The API supports them; only the plugin
  side is missing.
