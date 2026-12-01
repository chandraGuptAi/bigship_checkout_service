# Module Boundaries

The rules are in ARCHITECTURE §2 (ADR-001). In short, a module is called only through its `interfaces.py`, it owns its tables, and the only cross-module
foreign keys allowed point to `merchants` and `stores`.

## Dependency graph (allowed direction →)

```
             ┌──────────────┐
             │   merchant   │◄──────────────────────────────────────────────┐
             └──────▲───────┘                                               │
                    │                                                       │
             ┌──────┴───────┐     ┌──────────────┐     ┌────────────────┐   │
             │    store     │◄────┤ authentication│◄────┤plugin_management│──┘
             └──────▲───────┘     └──────▲───────┘     └────────────────┘
                    │                    │
     ┌──────────────┼───────────┐        │
┌────┴─────┐ ┌──────┴─────┐ ┌───┴────────┴─┐
│subscription│◄┤ entitlement│ │customer_identity│◄──┐
└──────────┘ └──────▲─────┘ └──────▲───────┘   │
                    │              │     ┌──────┴─┐
     ┌──────────────┼──────────────┼─────┤consent │
     │              │              │     └────────┘
┌────┴──────┐ ┌─────┴──────────┐ ┌─┴────────┐
│address_fill│─►│address_intelligence│ │ cx_risk │──► address_intelligence (score lookup, read-only)
└───────────┘ └────────────────┘ └────▲─────┘
                                       │ (events, via outbox)
                                ┌──────┴──────┐      ┌─────────┐
                                │ order_events │◄─────┤ webhooks │
                                └─────────────┘      └─────────┘
 analytics ──► reads its own projections (fed by events); audit ◄── every module writes audit records
```

There must be no cycles. `address_fill → address_intelligence` calls the **basic assistance** interface only (normalise and
validate). That interface is not entitlement-gated as ADDRESS_INTELLIGENCE, as decided in REQUIREMENTS C4.

## Module catalogue

| Module | Responsibility | Owns tables | Public interface (examples) | Must NOT |
|---|---|---|---|---|
| `merchant` | Local reference to BigShip merchants (ID, display name, KYC snapshot, status). Resolves a merchant principal from the identity adapter. | `merchants` | `get_or_sync(bigship_merchant_ref)`, `get(merchant_id)` | Store passwords or KYC documents, or create BigShip accounts |
| `store` | Stores under a merchant: domain, environment, connection status, store-level module config | `stores`, `module_configurations` | `get_for_principal()`, `get_config()`, `config_version()` | Issue credentials (authentication does) |
| `plugin_management` | Releases, download tokens and tracking, installations, lifecycle state machine, heartbeats, update checks | `plugin_releases`, `plugin_downloads`, `plugin_installations`, `plugin_heartbeats` | `transition(installation, event)`, `latest_compatible_release()` | Decide entitlements |
| `authentication` | Connect flow (initiate/authorize/token), store credentials, refresh rotation, revocation, merchant-token verification | `store_credentials` (+ Redis auth codes) | `authenticate_store(token)`, `authenticate_merchant(token)`, `revoke_store()` | Read customer data |
| `customer_identity` | Phone identities (encrypted plus blind index), OTP challenges, trusted sessions | `customers`, `customer_identities`, `trusted_sessions` | `start_otp()`, `verify_otp()`, `resolve_session()` | Return addresses |
| `consent` | Purpose-specific customer consents and store address grants, with revocation | `customer_consents` (+ grants) | `has_grant(customer, store, purpose)`, `grant()`, `revoke()` | Decide product entitlements |
| `subscription` | Mirror of VaaS subscriptions (source of truth stays in VaaS), with sync and reconciliation | `subscriptions`, `products` | `apply_vaas_event()`, `get_active()` | Take payments |
| `entitlement` | Computes and caches what a store may use right now, including quotas and usage metering | `entitlements`, `usage_records` | `require(store, product, feature)`, `record_usage()` | Trust the connector's claims |
| `address_fill` | Vault CRUD, eligible retrieval, confirmation, suggestions orchestration | `customer_addresses` | `list_eligible()`, `confirm()` | Score merchants' orders (Address Intelligence does) |
| `address_intelligence` | Deterministic parse, normalise and validate; scoring with reasons; review workflow; provider adapters | `address_assessments`, `address_reviews` | `assist(address)` (basic), `score(address)`, `create_review()` | Invent PINs, localities or evidence |
| `cx_risk` | Feature store, versioned rule engine, policies, decisions, overrides | `customer_order_features`, `risk_assessments`, `risk_policies`, `policy_decisions` | `evaluate()`, `checkout_decision()`, `verify_decision_token()` | Use protected attributes, or expose reasons to shoppers |
| `order_events` | Ingest, dedupe and order connector/ERP events; fan out to projections | `order_events` | `ingest(event)` | Compute risk inline on the request path |
| `webhooks` | Signature verification and replay protection for inbound VaaS, ERP and WooCommerce webhooks | `webhook_events` | `verify_and_record()` | Contain business logic beyond hand-off |
| `analytics` | Read-only usage and outcome aggregates for dashboards | projections only | `overview()`, `usage()` | Return fabricated numbers |
| `audit` | Append-only security and business audit trail | `audit_logs` | `record(AuditEntry)` | Store PII in metadata |

## Integrations (ports → adapters)

| Port (owned by) | Adapter package | Mock behaviour |
|---|---|---|
| `IdentityProvider` (merchant) | `integrations/bigship_vaas` | Fixed demo merchants, keyed by a test token |
| `SubscriptionSource` (subscription) | `integrations/bigship_vaas` | In-memory subscriptions controllable from tests |
| `ShipmentEventSource` (order_events) | `integrations/bigship_erp` | Synthetic events, **flagged `source=mock`** and refused in production |
| `OtpSender` (customer_identity) | `integrations/otp_provider` | Records the delivery request without the code. In local env the code goes to a dev-only inbox |
| `AddressProvider` (address_intelligence) | `integrations/address_provider` | Returns `unavailable`. It never fabricates evidence |
| `StoreProbe` (store/plugin) | `integrations/woocommerce` | Reachability check with SSRF guard |
| `KeyProvider` (core) | `core/encryption.py` | `LocalKeyProvider` (env keys), refused in production |

## Phase 1 status

Only `core`, `shared`, `audit` (model + repository + service) and the health/metrics routes are implemented. Each module package
exists with a docstring describing its contract. The packages contain no routers or placeholder endpoints.

## Phase 2 status (2026-11-26)

Implemented: `merchant`, `store`, `configuration` (new module, split from `store`), `plugin_management`,
`authentication`, `subscription`, `entitlement`, `webhooks`, `audit`. Not implemented: `customer_identity`,
`consent`, `address_fill`, `address_intelligence`, `cx_risk`, `order_events`, `analytics`.

Cross-module calls currently made through service classes (debt, see ARCHITECTURE §11):

| Caller | Callee | Why |
|---|---|---|
| authentication | store, plugin_management, entitlement, audit | the connect flow creates and binds the store and installation, assigns products |
| configuration | entitlement, store | configuration document shows licence and operational state |
| entitlement | store, plugin_management, subscription, configuration | effective access needs all facts |
| plugin_management (router) | entitlement, store, subscription, audit | activation server checks; download-token licence check |
| webhooks | merchant, subscription, store, audit | VaaS event → subscription → config bump |

The extra table `entitlements` (store assignment) is owned by `entitlement`, and `module_configurations` is owned by `configuration`.

## Phase 3 status (2026-11-30)

Implemented: `customer_identity`, `consent` and `address_fill`, plus usage metering inside `entitlement`.

Public interfaces:
- `customer_identity/interfaces.py`: `CustomerSession`, `OtpSender`, `SessionRevoker`
- `configuration/interfaces.py`: `address_fill_settings`
- `consent/interfaces.py`
- `address_fill/interfaces.py`: the `AddressProvider` port

New adapters:
- `integrations/otp_provider`: development mock plus dev inbox.
- `integrations/address_provider`: unavailable by default. It also contains the `Address_Subscription_api` adapter, which is disabled.

New cross-module calls:

| Caller | Callee | Why |
|---|---|---|
| authentication | customer_identity (`SessionService.revoke_all_for_store`) | store disconnect ends every customer session |
| customer_identity, address_fill | entitlement (`require_product`, `UsageMeter`) | entitlement gate and metering |
| customer_identity, address_fill | configuration (`address_fill_settings`) | merchant feature toggles |
| address_fill | consent (`ConsentService`), customer_identity (DTO, phone normaliser) | grants decide eligibility; consent routes live in address_fill because revocation erases addresses |
| workers.customer_data | customer_identity, address_fill, consent models | re-wrap and retention (named `system_context`) |

Phase 4 additions:

| Caller | Callee | Why |
|---|---|---|
| address_intelligence | entitlement (`require_product`, `ensure_product`, `UsageMeter`) | `ADDRESS_INTELLIGENCE` gate (operational for new assessments, licensed for reads and review actions) and metering |
| address_intelligence | configuration (`address_intelligence_settings`) | merchant switches (`checkout_assistance`, `order_review`, `flag_low_quality_addresses`) |
| address_intelligence | store (`StoreService`), audit (`AuditService`), core encryption | ownership checks, review audit events, encrypted snapshots and notes |
| address_intelligence | address_fill (`ProviderAddress`, `ProviderResult` DTOs only) | the provider port is shared; **no** Address Fill business logic is called, and Address Fill never calls Address Intelligence |
| workers.customer_data | address_intelligence models | KEK re-wrap of `address_snapshot_enc` and `note_enc` |
| scripts.customer_data_maintenance | address_intelligence (`purge_expired_snapshots`) | snapshot retention |

Not implemented: `cx_risk`, `order_events`. `analytics` exists only as the Address Intelligence analytics endpoints
(`address_intelligence/analytics.py`); the cross-product analytics module is Phase 6.
