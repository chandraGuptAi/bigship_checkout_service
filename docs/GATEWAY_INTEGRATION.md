# API Gateway Integration (Kong): proposal

**No Kong configuration has been changed.** This document describes the routes and settings to apply later, through the
BigShip platform team's normal change process.

## 1. Upstream

| Setting | Proposed value | Notes |
|---|---|---|
| Upstream name | `bigship-checkout-service` | |
| Targets | `bsc-api:8000` (one per replica) | Kong active health check on `GET /health/ready` (interval 10 s, 2 failures = unhealthy) |
| `connect_timeout` | 2000 ms | |
| `read_timeout` | 5000 ms for checkout routes, 30000 ms for merchant routes | Checkout calls must fail fast so the connector falls back |
| `write_timeout` | 5000 ms | |
| `retries` | **0** for POST routes, 2 for GET routes | Non-idempotent writes must not be retried by the gateway |

The service honours `BSC_ROOT_PATH`. If Kong strips a prefix such as `/checkout`, set `BSC_ROOT_PATH=/checkout` so the OpenAPI
`servers` URL and generated links are correct.

## 2. Routes

| Kong route | Paths | Methods | Exposure | Gateway plugins |
|---|---|---|---|---|
| `bsc-connector` | `/checkout/api/v1/plugins`, `/connect`, `/customers`, `/address-fill`, `/address-intelligence/(verify\|score\|normalize\|suggest)`, `/cx-risk/(evaluate\|checkout-decision\|decisions)`, `/events` | GET, POST, PATCH, DELETE | Public internet (WooCommerce servers) | `rate-limiting` (coarse, per IP), `request-size-limiting` (256 KB), `correlation-id` (`X-Request-ID`, echo downstream) |
| `bsc-merchant` | `/checkout/api/v1/merchants`, `/stores`, `/plugins/releases`, `/plugins/download-token`, `/address-intelligence/reviews`, `/cx-risk/policies`, `/cx-risk/override`, `/analytics`, `/connect/requests`, `/connect/authorize` | all | VaaS origins only (CORS allow-list) | `cors`, `rate-limiting`, `correlation-id` |
| `bsc-download` | `/checkout/api/v1/plugins/download` | GET | Public | `rate-limiting` |
| `bsc-webhooks` | `/checkout/api/v1/webhooks` | POST | Partner IP allow-list where possible | `ip-restriction` (VaaS and ERP egress IPs), `request-size-limiting` |
| `bsc-health` | `/checkout/health/live` | GET | Optional | — |
| *(not routed)* | `/metrics`, `/health/ready`, `/internal/*` | — | Internal network only | Scraped directly by Prometheus |

## 3. Authentication boundaries

The service **authenticates every request itself**, and the gateway is an extra layer.

| Route group | Gateway check (optional, coarse) | Service check (authoritative) |
|---|---|---|
| Connector | None, or JWT signature check with the service's JWKS (Phase 2, EdDSA) | JWT validation, revocation deny-list, store status, entitlement |
| Merchant | None (Sanctum tokens are opaque) | Identity adapter verification |
| Webhooks | IP allow-list | HMAC signature + timestamp + replay cache |

### Trusted identity propagation (optional)

If BigShip later wants Kong to authenticate merchants and forward identity:

1. Kong adds `X-BSC-Gateway-Auth: <shared secret>` (from a Kong vault reference) and identity headers
   (`X-Authenticated-Merchant`).
2. The service accepts those identity headers **only if** `BSC_TRUSTED_GATEWAY_ENABLED=true` *and* the secret matches in
   constant time. Otherwise the middleware strips them before any handler runs (implemented in Phase 1, `core/middleware.py`).
3. Better long-term option: Kong forwards a short-lived signed JWT (Kong `jwt-signer` or an OIDC plugin), and the service
   verifies it against Kong's JWKS. This replaces the shared secret.

## 4. Tracing and correlation

- Kong `correlation-id` plugin: header `X-Request-ID`, generator `uuid#counter`, `echo_downstream: true`. The service
  accepts any well-formed value and generates one otherwise.
- W3C `traceparent` passes through unchanged. The service logs `trace_id` from it. OpenTelemetry export is Phase 6.

## 5. Rate limiting split

Kong limits per IP to stop volumetric abuse. The service enforces the semantic limits (per phone, per store, per
challenge, per installation) in Redis, because Kong cannot see those keys.

## 6. Contract export

`python scripts/export_openapi.py` writes `docs/openapi.json` for Kong's developer portal or decK import. Routes are tagged
`connector`, `merchant`, `webhooks` and `platform` so they can be split mechanically.

## 7. Phase 2 updates (still a proposal; no Kong change made)

- The `bsc-connector` route must also carry `GET /plugins/update-check`, `POST /plugins/activation|deactivation|heartbeat`
  and `GET /stores/{id}/config|entitlements`. These are store-JWT routes called by WordPress *servers*, not browsers. Do
  not enable CORS on them.
- `GET /connect/authorize` (consent data) and `POST /connect/authorize` (decision) belong to `bsc-merchant` (VaaS origins only).
- `X-BigShip-Site` must pass through unchanged. It carries the clone-protection binding.
- `/dev/mock-vaas/*` must **never** be routed. It does not exist outside local and test anyway.
- Suggested coarse limits at the gateway (the service enforces finer ones): `/plugins/installations` and
  `/connect/initiate` 30/min per IP; `/plugins/download/*` 30/min per IP; connector routes 600/min per consumer IP.
- Upstream read timeout for connector routes: 5 s. The plugin's own timeouts are 4–8 s and it falls back to normal checkout.
