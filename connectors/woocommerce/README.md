# WooCommerce connector — integration contract pack

| Folder | Contents |
|---|---|
| `plugin/bigship-checkout/` | **Phase 2 connector v0.1.0** (PHP): connect, credentials, entitlements, configuration, heartbeat, activation, disconnect. **No checkout hooks yet.** |
| `local/` | Separate Compose project: WordPress + WooCommerce on `http://localhost:18180` for real integration tests |

See `docs/WOOCOMMERCE_INTEGRATION.md` §8 for the implementation map and `docs/PHASE_2_REPORT.md` for results.

| Topic | Where |
|---|---|
| Connector architecture, lifecycle, connect flow, Classic, Blocks, HPOS, update mechanism, security | `docs/WOOCOMMERCE_INTEGRATION.md` |
| Endpoint list, auth schemes, error codes | `docs/API_CONTRACTS.md` |
| Machine-readable contract | `docs/openapi.json` (run `python scripts/export_openapi.py`; it grows as each phase lands) |

## Sample requests and responses (contract targets, Phase 2+)

### Register installation
```http
POST /api/v1/plugins/installations
Content-Type: application/json

{"installation_uid":"6f1c2b0e-8d4a-4c55-9a3e-2b7f0c1d9e11","site_url":"https://shop.example.in",
 "plugin_version":"1.0.0","wp_version":"6.6.2","wc_version":"9.3.3","php_version":"8.2.12",
 "checkout_mode":"blocks","hpos_enabled":true}
```
```json
{"installation_uid":"6f1c2b0e-8d4a-4c55-9a3e-2b7f0c1d9e11","status":"REGISTERED","min_supported_version":"1.0.0"}
```

### Exchange code
```http
POST /api/v1/connect/token
{"grant_type":"authorization_code","code":"…","code_verifier":"…","installation_uid":"6f1c…","redirect_uri":"https://shop.example.in/wp-admin/admin.php?page=bigship-checkout"}
```
```json
{"access_token":"eyJ…","token_type":"Bearer","expires_in":900,"refresh_token":"bscr_…","store_id":"0193…",
 "environment":"sandbox","scope":"connector checkout","webhook_secret":"…"}
```

### Checkout decision (shopper-safe)
```http
POST /api/v1/cx-risk/checkout-decision
Authorization: Bearer eyJ…
{"cart_hash":"c0ffee…","order_total":"2499.00","currency":"INR","payment_methods_available":["cod","razorpay"],"customer_ref":{"phone":"+919800000000"}}
```
```json
{"allowed_methods":["cod","razorpay"],"actions":{"recommend_prepaid_incentive":true,"require_additional_verification":false},
 "decision_token":"eyJ…","expires_at":"2026-11-26T10:15:00Z","fallback":false}
```

### Fallback (any feature endpoint)
```json
{"error":{"code":"dependency_unavailable","message":"Temporarily unavailable.","request_id":"…","fallback":true}}
```

## Local integration testing (original plan; now implemented, see README → Local WooCommerce connector)

1. `docker compose up -d` in the service root. The API is at `http://localhost:18100`.
2. Run WordPress + WooCommerce locally (for example `wp-env` or a Docker `wordpress` image) on `https://shop.localtest.me` with a
   local TLS proxy. The connector refuses non-HTTPS site URLs except when `BIGSHIP_DEV_ALLOW_HTTP` is set.
3. Set `BSC_ENVIRONMENT=local`. The mock identity provider accepts the token `dev-merchant-token` (Phase 2).
4. Test matrix: {Classic, Blocks} × {HPOS on, HPOS off} × {BigShip up, BigShip down (stop the API container)}.
   "Down" must still complete a normal order.

Mock-backed runs are **not** production verification and must be reported as such.
